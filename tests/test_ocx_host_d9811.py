"""D9.8.11 record_intent partial-write fail-closed tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    QuietHoldError,
    RateLimitExceededError,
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
        self._boot = "boot-d9811-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9811RecordIntentPartialWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parent: Optional[FakeHostParent] = None
        provision_first_install(
            self.root / "state" / "rate_ledger",
            self.protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=0.0,
            registry_key=self.registry_key,
        )
        self.budget = PersistentCallBudget(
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

    def tearDown(self) -> None:
        if self.parent is not None:
            try:
                self.parent.kill_host(operator_approved=True)
            except Exception:
                pass
            try:
                self.parent.host_shutdown_confirmed = True
                self.parent.pending_request_id = None
                self.parent.pending_tr = None
                if self.parent.state == "TR_PENDING":
                    self.parent.state = "BLOCKED"
                self.parent.close()
            except Exception:
                pass
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        delete_test_registry_key(self.registry_key)
        self._tmp.cleanup()

    def _parent(self) -> FakeHostParent:
        self.parent = FakeHostParent(
            budget=self.budget,
            allowed_stock_codes=["005930"],
            work_dir=self.work,
            timeout_sec=2.0,
            python_exe=PYTHON,
        )
        return self.parent

    def _ready_parent(self) -> FakeHostParent:
        parent = self._parent()
        parent.start_host()
        parent.prepare_mock_session()
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        return parent

    def _journal(self) -> str:
        if not self.budget.journal_path.exists():
            return ""
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _intent_lines(self, request_id: str) -> int:
        count = 0
        for raw in self._journal().splitlines():
            if request_id in raw and "TR_INTENT" in raw:
                count += 1
        return count

    def _assert_partial_fail_closed(self, parent: FakeHostParent, request_id: str, cause_token: str) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())
        self.assertEqual(parent.pending_request_id, request_id)
        self.assertIn(cause_token, parent.last_error)
        journal_before_retry = self._journal()
        intent_count = self._intent_lines(request_id)
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id=request_id + "-retry",
                    stock_code="005930",
                    base_date="20261218",
                )
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(self._journal(), journal_before_retry)
        self.assertEqual(self._intent_lines(request_id), intent_count)
        self.assertNotIn(request_id + "-retry", self._journal())
        opt_sends = [
            call
            for call in send_mock.call_args_list
            if call.args and isinstance(call.args[1], dict) and call.args[1].get("command") == "OPT10081_REQUEST"
        ]
        self.assertEqual(opt_sends, [])

    def test_d9811_01_budget_prereject_before_record_intent(self) -> None:
        self.budget.max_attempts_per_stock = 0
        parent = self._ready_parent()
        before = self._journal()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(RateLimitExceededError):
                parent.request_opt10081(
                    request_id="req-d9811-pre",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)
        self.assertNotIn("TR_INTENT", self._journal())
        self.assertNotIn("req-d9811-pre", self._journal())

    def test_d9811_02_journal_append_oserror_blocks(self) -> None:
        parent = self._ready_parent()
        with patch(
            "tools.daily_collector.call_budget._fsync_append_line",
            side_effect=OSError("journal append failed"),
        ):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9811-append",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self._assert_partial_fail_closed(parent, "req-d9811-append", "OSError")

    def test_d9811_03_journal_fsync_error_blocks(self) -> None:
        parent = self._ready_parent()

        def _append_then_fsync_fail(path: Path, line: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                raise OSError("journal fsync failed")

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_append_then_fsync_fail):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9811-fsync",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self.assertIn("TR_INTENT", self._journal())
        self.assertIn("req-d9811-fsync", self._journal())
        self._assert_partial_fail_closed(parent, "req-d9811-fsync", "OSError")

    def test_d9811_04_backup_fail_after_tr_intent_append_blocks(self) -> None:
        parent = self._ready_parent()
        real_mirror = self.budget._mirror_backup

        def _mirror() -> None:
            journal = self._journal()
            if "TR_INTENT" in journal and "req-d9811-backup" in journal:
                raise OSError("backup update failed after TR_INTENT")
            return real_mirror()

        with patch.object(self.budget, "_mirror_backup", side_effect=_mirror):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9811-backup",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self.assertIn("TR_INTENT", self._journal())
        self.assertIn("req-d9811-backup", self._journal())
        self.assertNotIn("TR_RESULT", self._journal())
        self._assert_partial_fail_closed(parent, "req-d9811-backup", "OSError")

    def test_d9811_05_header_fail_after_tr_intent_append_blocks(self) -> None:
        parent = self._ready_parent()
        real_header = self.budget._write_header_file

        def _header(text: str) -> None:
            journal = self._journal()
            if "TR_INTENT" in journal and "req-d9811-header" in journal:
                raise OSError("header update failed after TR_INTENT")
            return real_header(text)

        with patch.object(self.budget, "_write_header_file", side_effect=_header):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9811-header",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self.assertIn("TR_INTENT", self._journal())
        self.assertIn("req-d9811-header", self._journal())
        self.assertNotIn("TR_RESULT", self._journal())
        self._assert_partial_fail_closed(parent, "req-d9811-header", "OSError")

    def test_d9811_06_record_intent_raises_but_tr_intent_remains(self) -> None:
        parent = self._ready_parent()
        real_record = self.budget.record_intent

        def _record_then_raise(**kwargs: Any) -> Any:
            real_record(**kwargs)
            raise OSError("record_intent failed after journal write")

        with patch.object(self.budget, "record_intent", side_effect=_record_then_raise):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9811-remain",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9811-remain"), 1)
        self._assert_partial_fail_closed(parent, "req-d9811-remain", "OSError")

    def test_d9811_07_quiet_hold_prereject_creates_no_tr_intent(self) -> None:
        parent = self._ready_parent()
        before = self._journal()
        with patch.object(self.budget, "record_intent", side_effect=QuietHoldError("QUIET_HOLD")):
            with self.assertRaises(QuietHoldError):
                parent.request_opt10081(
                    request_id="req-d9811-quiet",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)
        self.assertNotIn("TR_INTENT", self._journal())

    def test_d9811_08_normal_reservation_and_tr_result(self) -> None:
        parent = self._ready_parent()
        reply = parent.request_opt10081(
            request_id="req-d9811-ok",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(reply["command"], "TR_RESPONSE")
        self.assertEqual(reply["payload"]["result"], "OK")
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertIn("TR_RESULT", journal)
        self.assertLess(journal.find("TR_INTENT"), journal.find("TR_RESULT"))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)
        self.assertIsNone(parent.pending_tr)
        self.assertFalse(parent.manual_recovery_required)


if __name__ == "__main__":
    unittest.main()
