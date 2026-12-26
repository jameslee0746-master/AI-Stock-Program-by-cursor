"""D9.8.17 journal TR_RESULT structure and strict sequence validation.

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
    LedgerCorruptError,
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
        self._boot = "boot-d9817-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9817JournalStructureTests(unittest.TestCase):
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

    def _parent(self, budget: Optional[PersistentCallBudget] = None) -> FakeHostParent:
        parent = FakeHostParent(
            budget=budget or self.budget,
            allowed_stock_codes=["005930"],
            work_dir=self.work,
            timeout_sec=2.0,
            python_exe=PYTHON,
        )
        self.parents.append(parent)
        return parent

    def _ready_parent(self) -> FakeHostParent:
        parent = self._parent()
        parent.start_host()
        parent.prepare_mock_session()
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        return parent

    def _journal(self) -> str:
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _records(self) -> List[Dict[str, Any]]:
        return [json.loads(line) for line in self._journal().splitlines() if line.strip()]

    def _write_records(self, records: List[Dict[str, Any]]) -> None:
        lines = []
        for rec in records:
            payload = dict(rec)
            payload["line_sha256"] = _line_hash(payload)
            lines.append(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        self.budget.journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _record_intent(self, request_id: str) -> None:
        self.budget.record_intent(
            request_id=request_id,
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )

    def _complete_result(self, request_id: str) -> Dict[str, Any]:
        return self.budget.record_result(
            request_id=request_id,
            fetch_status="OK",
            comm_rq_return=0,
        )

    def _append_raw_record(self, payload: Dict[str, Any]) -> None:
        rec = dict(payload)
        rec["line_sha256"] = _line_hash(rec)
        line = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self.budget.journal_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")

    def _minimal_result(self, request_id: str = "req-open") -> Dict[str, Any]:
        return {
            "record_type": "TR_RESULT",
            "request_id": request_id,
            "seq": 2,
        }

    def _assert_load_corrupt(self) -> None:
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def _assert_parent_blocked_without_attach(self, budget: Optional[PersistentCallBudget] = None) -> FakeHostParent:
        parent = self._parent(budget=budget)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with patch("tools.ocx_host.parent.connect_pipe") as connect_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.start_host()
                with self.assertRaises(IpcBlockedError):
                    parent.connect_existing(r"\\.\pipe\unused-d9817", b"0123456789abcdef")
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(connect_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertIn("LedgerCorruptError", parent.last_error)
        return parent

    def test_d9817_01_normal_record_result_is_accepted(self) -> None:
        self._record_intent("req-d9817-ok")
        recorded = self._complete_result("req-d9817-ok")
        self.assertEqual(recorded["record_type"], "TR_RESULT")
        reopened = self._open_budget()
        self.assertEqual(reopened.missing_result_request_ids(), [])
        reopened.assert_no_unresolved_intents()

    def test_d9817_02_missing_request_id_rejected(self) -> None:
        self._record_intent("req-open")
        rec = dict(self._complete_fields("req-open"))
        rec.pop("request_id")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def _complete_fields(self, request_id: str) -> Dict[str, Any]:
        return {
            "record_type": "TR_RESULT",
            "request_id": request_id,
            "comm_rq_return": 0,
            "fetch_status": "OK",
            "fail_reason": "",
            "repeat_cnt": 0,
            "prev_next_received": "0",
            "msg_category": "",
            "result_recorded_at_ts": self.clock.wall(),
            "result_monotonic_ms": self.clock.mono_ms(),
            "result_recorded_at_utc": "2026-12-24T00:00:00+00:00",
            "counts_toward_budget": "N",
        }

    def test_d9817_03_missing_fetch_status_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open")
        rec.pop("fetch_status")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_04_missing_result_recorded_at_ts_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open")
        rec.pop("result_recorded_at_ts")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_05_missing_result_monotonic_ms_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open")
        rec.pop("result_monotonic_ms")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_06_missing_repeat_cnt_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open")
        rec.pop("repeat_cnt")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_07_missing_required_string_fields_rejected(self) -> None:
        for field in ("prev_next_received", "result_recorded_at_utc", "counts_toward_budget"):
            with self.subTest(field=field):
                self.tearDown()
                self.setUp()
                self._record_intent("req-open")
                rec = self._complete_fields("req-open")
                rec.pop(field)
                rec["seq"] = 2
                self._append_raw_record(rec)
                self._assert_load_corrupt()

    def test_d9817_08_wrong_result_field_types_rejected(self) -> None:
        cases = {
            "repeat_cnt": True,
            "result_monotonic_ms": "100",
            "result_recorded_at_ts": True,
            "fetch_status": 1,
            "comm_rq_return": "0",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                self.tearDown()
                self.setUp()
                self._record_intent("req-open")
                rec = self._complete_fields("req-open")
                rec[field] = value
                rec["seq"] = 2
                self._append_raw_record(rec)
                self._assert_load_corrupt()

    def test_d9817_09_minimal_tr_result_rejected(self) -> None:
        self._record_intent("req-open")
        self._append_raw_record(self._minimal_result())
        self._assert_load_corrupt()

    def test_d9817_10_checksum_valid_incomplete_result_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._minimal_result()
        rec["line_sha256"] = _line_hash(rec)
        self.assertEqual(rec["line_sha256"], _line_hash(rec))
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_11_incomplete_result_does_not_resolve_intent(self) -> None:
        self._record_intent("req-open")
        self._append_raw_record(self._minimal_result())
        with self.assertRaises(LedgerCorruptError):
            self.budget.assert_no_unresolved_intents()
        self.assertIn("req-open", self._journal())
        self.assertNotIn('"fetch_status"', self._journal())

    def test_d9817_12_restart_parent_blocked_on_incomplete_result(self) -> None:
        self._record_intent("req-open")
        live_budget = self.budget
        self._append_raw_record(self._minimal_result())
        self._assert_load_corrupt()
        parent = self._assert_parent_blocked_without_attach(budget=live_budget)
        self.assertTrue(parent.manual_recovery_required)

    def test_d9817_13_incomplete_result_forbids_new_intent(self) -> None:
        parent = self._ready_parent()
        self._record_intent("req-open")
        before = self._journal()
        self._append_raw_record(self._minimal_result())
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9817-new",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("req-d9817-new", self._journal())
        self.assertIn("req-open", before)

    def test_d9817_14_incomplete_result_popen_and_connect_zero(self) -> None:
        self._record_intent("req-open")
        live_budget = self.budget
        self._append_raw_record(self._minimal_result())
        self._assert_parent_blocked_without_attach(budget=live_budget)

    def test_d9817_15_seq_one_exact_int_accepted(self) -> None:
        self._record_intent("req-d9817-seq1")
        rec = self._records()[0]
        self.assertIs(type(rec["seq"]), int)
        self.assertEqual(rec["seq"], 1)
        self._open_budget()

    def _rewrite_first_seq(self, value: Any) -> None:
        self._record_intent("req-d9817-seq")
        records = self._records()
        records[0]["seq"] = value
        self._write_records(records)

    def test_d9817_16_seq_true_rejected(self) -> None:
        self._rewrite_first_seq(True)
        self._assert_load_corrupt()

    def test_d9817_17_seq_float_rejected(self) -> None:
        self._rewrite_first_seq(1.0)
        self._assert_load_corrupt()

    def test_d9817_18_seq_string_rejected(self) -> None:
        self._rewrite_first_seq("1")
        self._assert_load_corrupt()

    def test_d9817_19_seq_zero_rejected(self) -> None:
        self._rewrite_first_seq(0)
        self._assert_load_corrupt()

    def test_d9817_20_seq_negative_rejected(self) -> None:
        self._rewrite_first_seq(-1)
        self._assert_load_corrupt()

    def test_d9817_21_first_budget_load_checks_seq_type(self) -> None:
        self._rewrite_first_seq(True)
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_d9817_22_restart_journal_check_rejects_bad_seq(self) -> None:
        live_budget = self.budget
        self._rewrite_first_seq(1.0)
        parent = self._assert_parent_blocked_without_attach(budget=live_budget)
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9817_23_normal_tr_intent_accepted(self) -> None:
        self._record_intent("req-d9817-intent")
        rec = self._records()[0]
        self.assertEqual(rec["record_type"], "TR_INTENT")
        self.assertEqual(rec["counts_toward_budget"], "Y")
        reopened = self._open_budget()
        self.assertEqual(reopened.missing_result_request_ids(), ["req-d9817-intent"])

    def test_d9817_24_collector_style_result_accepted(self) -> None:
        self._record_intent("req-d9817-timeout")
        self.budget.record_result(
            request_id="req-d9817-timeout",
            fetch_status="TIMEOUT",
            comm_rq_return=0,
            fail_reason="TR_TIMEOUT",
            msg_category="",
        )
        reopened = self._open_budget()
        reopened.assert_no_unresolved_intents()

    def test_d9817_25_clean_parent_restart_allowed(self) -> None:
        parent = self._parent()
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        parent.shutdown()
        self.assertEqual(parent.state, "STOPPED")
        pid2 = parent.start_host()
        self.assertGreater(pid2, 0)

    def test_d9817_26_unresolved_intent_still_blocked(self) -> None:
        self._record_intent("req-d9817-open")
        parent = self._parent(budget=self._open_budget())
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d9817_27_completed_tr_allows_next_request(self) -> None:
        parent = self._ready_parent()
        first = parent.request_opt10081(
            request_id="req-d9817-ok-1",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(first["payload"]["result"], "OK")
        second = parent.request_opt10081(
            request_id="req-d9817-ok-2",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(second["payload"]["result"], "OK")

    def test_d9817_28_tr_intent_missing_field_rejected(self) -> None:
        self._record_intent("req-d9817-intent-missing")
        records = self._records()
        records[0].pop("stock_code")
        self._write_records(records)
        self._assert_load_corrupt()

    def test_d9817_29_tr_result_before_intent_rejected(self) -> None:
        rec = self._complete_fields("req-early")
        rec["seq"] = 1
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9817_30_duplicate_tr_result_rejected(self) -> None:
        self._record_intent("req-dup-result")
        self._complete_result("req-dup-result")
        rec = self._complete_fields("req-dup-result")
        rec["seq"] = 3
        self._append_raw_record(rec)
        self._assert_load_corrupt()


if __name__ == "__main__":
    unittest.main()
