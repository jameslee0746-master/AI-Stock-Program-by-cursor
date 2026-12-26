"""D9.8.16 persistent unresolved TR_INTENT restart and reservation guards.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    _line_hash,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9816-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9816UnresolvedIntentRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parents: List[FakeHostParent] = []
        provision_first_install(
            self.root / "state" / "rate_ledger",
            self.protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=0.0,
            registry_key=self.registry_key,
        )
        self.budget = self._open_budget()

    def tearDown(self) -> None:
        for parent in self.parents:
            try:
                parent.kill_host(operator_approved=True)
            except Exception:
                pass
            try:
                parent.host_shutdown_confirmed = True
                parent.pending_request_id = None
                parent.pending_tr = None
                parent._reserved_intent = None
                parent._reservation_sent = False
                if parent.state in ("TR_PENDING", "TR_INTENT_WRITING"):
                    parent.state = "BLOCKED"
                parent.close()
            except Exception:
                pass
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        delete_test_registry_key(self.registry_key)
        self._tmp.cleanup()

    def _open_budget(self) -> PersistentCallBudget:
        return PersistentCallBudget(
            self.root / "state" / "rate_ledger",
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=0.0,
            min_interval_sec=0.0,
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
        )

    def _parent(
        self,
        budget: Optional[PersistentCallBudget] = None,
        work_dir: Optional[Path] = None,
        stocks: Optional[List[str]] = None,
    ) -> FakeHostParent:
        parent = FakeHostParent(
            budget=budget or self.budget,
            allowed_stock_codes=stocks or ["005930", "000660"],
            work_dir=work_dir or self.work,
            timeout_sec=2.0,
            python_exe=PYTHON,
        )
        self.parents.append(parent)
        return parent

    def _ready_parent(
        self,
        budget: Optional[PersistentCallBudget] = None,
        work_dir: Optional[Path] = None,
        stocks: Optional[List[str]] = None,
    ) -> FakeHostParent:
        parent = self._parent(budget=budget, work_dir=work_dir, stocks=stocks)
        parent.start_host()
        parent.prepare_mock_session()
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        return parent

    def _journal(self, budget: Optional[PersistentCallBudget] = None) -> str:
        path = (budget or self.budget).journal_path
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def _record_open_intent(self, request_id: str, stock_code: str = "005930") -> None:
        self.budget.record_intent(
            request_id=request_id,
            stock_code=stock_code,
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )

    def _append_record(self, payload: Dict[str, Any]) -> None:
        rec = dict(payload)
        rec["seq"] = self.budget.last_seq + 1
        rec["line_sha256"] = _line_hash(rec)
        line = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self.budget.journal_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")

    def _snapshot(self, parent: FakeHostParent) -> dict:
        return {
            "proc": parent.proc,
            "conn": parent.conn,
            "pipe_address": parent.pipe_address,
            "host_pid": parent.host_pid,
        }

    def _assert_refs_unchanged(self, parent: FakeHostParent, before: dict) -> None:
        self.assertIs(parent.proc, before["proc"])
        self.assertIs(parent.conn, before["conn"])
        self.assertEqual(parent.pipe_address, before["pipe_address"])
        self.assertEqual(parent.host_pid, before["host_pid"])

    def _assert_blocked_manual(self, parent: FakeHostParent) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        audit = parent.audit_log_path.read_text(encoding="utf-8")
        self.assertIn("UNRESOLVED_TR_INTENT", audit)
        self.assertIn("PARENT_BLOCKED", audit)

    def _abandon_parent_a_with_open_intent(self, request_id: str) -> str:
        parent_a = self._ready_parent()
        self._record_open_intent(request_id)
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertIn(request_id, journal)
        self.assertNotIn("TR_RESULT", journal)
        parent_a.kill_host(operator_approved=True)
        parent_a.host_shutdown_confirmed = True
        parent_a.close()
        return journal

    def test_d9816_01_restart_start_host_blocked_on_unresolved_intent(self) -> None:
        journal_before = self._abandon_parent_a_with_open_intent("req-d9816-restart")
        budget_b = self._open_budget()
        self.assertEqual(budget_b.missing_result_request_ids(), ["req-d9816-restart"])
        parent_b = self._parent(budget=budget_b)
        self.assertEqual(parent_b.state, "DISCONNECTED")
        self.assertIsNone(parent_b.pending_request_id)
        self.assertIsNone(parent_b.pending_tr)
        before = self._snapshot(parent_b)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent_b.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self._assert_blocked_manual(parent_b)
        self._assert_refs_unchanged(parent_b, before)
        self.assertEqual(self._journal(budget_b), journal_before)
        self.assertNotIn("TR_RESULT", self._journal(budget_b))

    def test_d9816_02_stale_memory_still_reloads_journal(self) -> None:
        budget_b = self._open_budget()
        self.assertEqual(budget_b.missing_result_request_ids(), [])
        self._record_open_intent("req-d9816-stale")
        parent_b = self._parent(budget=budget_b)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent_b.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self._assert_blocked_manual(parent_b)

    def test_d9816_03_connect_existing_blocked_and_refs_kept(self) -> None:
        self._record_open_intent("req-d9816-connect")
        budget_b = self._open_budget()
        parent_b = self._parent(budget=budget_b)
        parent_b.pipe_address = r"\\.\pipe\kept-d9816"
        parent_b.host_pid = 4242
        before = self._snapshot(parent_b)
        with patch("tools.ocx_host.parent.connect_pipe") as connect_mock:
            with self.assertRaises(IpcBlockedError):
                parent_b.connect_existing(parent_b.pipe_address, b"0123456789abcdef")
        self.assertEqual(connect_mock.call_count, 0)
        self._assert_blocked_manual(parent_b)
        self._assert_refs_unchanged(parent_b, before)
        self.assertEqual(parent_b.pipe_address, r"\\.\pipe\kept-d9816")
        self.assertEqual(parent_b.host_pid, 4242)

    def test_d9816_04_same_stock_new_tr_refused(self) -> None:
        parent = self._ready_parent()
        self._record_open_intent("req-d9816-same", "005930")
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9816-same-new",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self._assert_blocked_manual(parent)
        self.assertEqual(self._journal(), before)
        self.assertNotIn("req-d9816-same-new", self._journal())

    def test_d9816_05_other_stock_new_tr_refused(self) -> None:
        parent = self._ready_parent()
        self._record_open_intent("req-d9816-other", "005930")
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9816-other-new",
                        stock_code="000660",
                        base_date="20261218",
                    )
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self._assert_blocked_manual(parent)
        self.assertEqual(self._journal(), before)
        self.assertNotIn("req-d9816-other-new", self._journal())

    def test_d9816_06_journal_oserror_blocks(self) -> None:
        parent = self._parent()
        real_read = Path.read_text

        def _boom(path_obj: Path, *args: Any, **kwargs: Any) -> str:
            if Path(path_obj) == self.budget.journal_path:
                raise OSError("journal read failed")
            return real_read(path_obj, *args, **kwargs)

        with patch.object(Path, "read_text", _boom):
            with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self._assert_blocked_manual(parent)
        self.assertIn("OSError", parent.last_error)

    def test_d9816_07_journal_jsondecode_blocks(self) -> None:
        self.budget.journal_path.write_text(
            self._journal() + "{not-json\n",
            encoding="utf-8",
        )
        parent = self._parent()
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self._assert_blocked_manual(parent)
        self.assertTrue(
            "JSONDecodeError" in parent.last_error or "LedgerCorruptError" in parent.last_error
        )

    def test_d9816_08_journal_sequence_or_checksum_blocks(self) -> None:
        self._record_open_intent("req-d9816-seq")
        lines = self._journal().splitlines()
        rec = json.loads(lines[-1])
        rec["seq"] = 99
        rec["line_sha256"] = _line_hash(rec)
        lines[-1] = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.budget.journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        parent = self._parent()
        with self.assertRaises(IpcBlockedError):
            parent.start_host()
        self._assert_blocked_manual(parent)
        self.assertIn("sequence mismatch", parent.last_error)

    def test_d9816_09_checksum_mismatch_blocks(self) -> None:
        self._record_open_intent("req-d9816-hash")
        text = self._journal().replace("005930", "999999")
        self.budget.journal_path.write_text(text, encoding="utf-8")
        parent = self._parent()
        with self.assertRaises(IpcBlockedError):
            parent.start_host()
        self._assert_blocked_manual(parent)
        self.assertIn("checksum mismatch", parent.last_error)

    def test_d9816_10_intent_result_mismatch_blocks(self) -> None:
        self.budget.record_result(
            request_id="req-d9816-orphan-result",
            fetch_status="FETCH_FAILED",
            fail_reason="orphan",
        )
        parent = self._parent()
        with self.assertRaises(IpcBlockedError):
            parent.start_host()
        self._assert_blocked_manual(parent)
        self.assertIn("TR_RESULT without matching TR_INTENT", parent.last_error)

    def test_d9816_11_duplicate_intent_blocks(self) -> None:
        self._record_open_intent("req-d9816-dup")
        self._append_record(
            {
                "record_type": "TR_INTENT",
                "request_id": "req-d9816-dup",
                "parent_request_id": "",
                "call_class": "INITIAL",
                "stock_code": "005930",
                "base_date": "20261218",
                "adjust_flag": "1",
                "prev_next": 0,
                "attempt_no": 2,
                "screen_no": "7101",
                "tr_code": "opt10081",
                "started_at_ts": self.clock.wall(),
                "started_monotonic_ms": self.clock.mono_ms(),
                "boot_id": self.clock.boot_id(),
                "request_started_at_utc": "2026-12-24T00:00:00+00:00",
                "counts_toward_budget": "Y",
            }
        )
        parent = self._parent()
        with self.assertRaises(IpcBlockedError):
            parent.start_host()
        self._assert_blocked_manual(parent)
        self.assertIn("duplicate TR_INTENT", parent.last_error)

    def test_d9816_12_two_parents_cannot_start_new_tr(self) -> None:
        work_b = Path(self._tmp.name) / "host_work_b"
        work_b.mkdir(parents=True, exist_ok=True)
        budget_a = self.budget
        budget_b = self._open_budget()
        parent_a = self._ready_parent(budget=budget_a, work_dir=self.work)
        parent_b = self._ready_parent(budget=budget_b, work_dir=work_b)
        self._record_open_intent("req-d9816-shared")
        before = self._journal()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                parent_a.request_opt10081(
                    request_id="req-d9816-a-new",
                    stock_code="005930",
                    base_date="20261218",
                )
            with self.assertRaises(IpcBlockedError):
                parent_b.request_opt10081(
                    request_id="req-d9816-b-new",
                    stock_code="000660",
                    base_date="20261218",
                )
        self.assertEqual(send_mock.call_count, 0)
        self._assert_blocked_manual(parent_a)
        self._assert_blocked_manual(parent_b)
        self.assertEqual(self._journal(), before)
        self.assertNotIn("req-d9816-a-new", self._journal())
        self.assertNotIn("req-d9816-b-new", self._journal())

    def test_d9816_13_race_between_check_and_reserve(self) -> None:
        parent = self._ready_parent()
        other = self._open_budget()
        real_record = self.budget.record_intent

        def _race(**kwargs: Any) -> Any:
            other.record_intent(
                request_id="req-d9816-racer",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7102",
                tr_code="opt10081",
                call_class="INITIAL",
            )
            return real_record(**kwargs)

        with patch.object(self.budget, "record_intent", side_effect=_race):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9816-race-new",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        journal = self._journal()
        self.assertIn("req-d9816-racer", journal)
        self.assertNotIn("req-d9816-race-new", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d9816_14_clean_journal_allows_start(self) -> None:
        parent = self._parent()
        self.assertEqual(parent.state, "DISCONNECTED")
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d9816_15_completed_tr_allows_next_tr(self) -> None:
        parent = self._ready_parent()
        first = parent.request_opt10081(
            request_id="req-d9816-ok-1",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(first["payload"]["result"], "OK")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        second = parent.request_opt10081(
            request_id="req-d9816-ok-2",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(second["payload"]["result"], "OK")
        journal = self._journal()
        self.assertEqual(journal.count("TR_INTENT"), 2)
        self.assertEqual(journal.count("TR_RESULT"), 2)


if __name__ == "__main__":
    unittest.main()
