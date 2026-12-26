"""D9.8.10 post-TR_INTENT exception fail-closed tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    BudgetPoisonedError,
    PersistentCallBudget,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError
from tools.ocx_host.protocol import ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9810-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class BoomIntent:
    def __getattr__(self, name: str) -> Any:
        raise RuntimeError("IntentRecord access failed: " + name)


class D9810PostIntentExceptionTests(unittest.TestCase):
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

    def _audit(self, parent: FakeHostParent) -> str:
        if not parent.audit_log_path.exists():
            return ""
        return parent.audit_log_path.read_text(encoding="utf-8")

    def _assert_fail_closed(
        self,
        parent: FakeHostParent,
        request_id: str,
        *,
        expect_pending_tr: bool,
        cause_token: str,
    ) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())
        self.assertEqual(parent.pending_request_id, request_id)
        if expect_pending_tr:
            self.assertIsNotNone(parent.pending_tr)
            self.assertEqual(parent.pending_tr.get("request_id"), request_id)
        self.assertIn(cause_token, parent.last_error)
        audit = self._audit(parent)
        self.assertTrue(cause_token in parent.last_error or cause_token in audit)
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertIn(request_id, journal)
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
        self.assertNotIn(request_id + "-retry", self._journal())

    def test_d9810_01_journal_oserror_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_journal_records", side_effect=OSError("journal read failed")):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-os",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-os",
            expect_pending_tr=False,
            cause_token="OSError",
        )

    def test_d9810_02_journal_jsondecodeerror_blocks(self) -> None:
        parent = self._ready_parent()
        real_record = self.budget.record_intent

        def _corrupt(**kwargs: Any) -> Any:
            reserved = real_record(**kwargs)
            path = self.budget.journal_path
            path.write_text(path.read_text(encoding="utf-8") + "{not-json\n", encoding="utf-8")
            return reserved

        with patch.object(self.budget, "record_intent", side_effect=_corrupt):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-json",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-json",
            expect_pending_tr=False,
            cause_token="JSONDecodeError",
        )

    def test_d9810_03_missing_result_ids_exception_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(
            self.budget,
            "missing_result_request_ids",
            side_effect=RuntimeError("missing_result_request_ids failed"),
        ):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-missing",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-missing",
            expect_pending_tr=False,
            cause_token="RuntimeError",
        )

    def test_d9810_04_intent_record_access_exception_blocks(self) -> None:
        parent = self._ready_parent()
        real_record = self.budget.record_intent

        def _boom_intent(**kwargs: Any) -> Any:
            real_record(**kwargs)
            return BoomIntent()

        with patch.object(self.budget, "record_intent", side_effect=_boom_intent):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-intent",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-intent",
            expect_pending_tr=False,
            cause_token="RuntimeError",
        )

    def test_d9810_05_payload_compare_valueerror_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(
            parent,
            "_reservation_matches_payload",
            side_effect=ValueError("payload compare failed"),
        ):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-value",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-value",
            expect_pending_tr=False,
            cause_token="ValueError",
        )

    def test_d9810_06_damaged_tr_intent_blocks(self) -> None:
        parent = self._ready_parent()
        real_record = self.budget.record_intent

        def _damage(**kwargs: Any) -> Any:
            reserved = real_record(**kwargs)
            path = self.budget.journal_path
            lines = []
            for raw in path.read_text(encoding="utf-8").splitlines():
                rec = json.loads(raw)
                if rec.get("record_type") == "TR_INTENT" and rec.get("request_id") == kwargs["request_id"]:
                    rec.pop("stock_code", None)
                lines.append(json.dumps(rec, ensure_ascii=False))
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return reserved

        with patch.object(self.budget, "record_intent", side_effect=_damage):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-damaged",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-damaged",
            expect_pending_tr=False,
            cause_token="ProtocolError",
        )

    def test_d9810_07_pre_intent_validation_keeps_existing_policy(self) -> None:
        parent = self._ready_parent()
        before = self._journal()
        with self.assertRaises(ProtocolError):
            parent.request_opt10081(
                request_id="req-d9810-badstock",
                stock_code="000660",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)

    def test_d9810_08_record_result_oserror_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(self.budget, "record_result", side_effect=OSError("record_result failed")):
            with self.assertRaises(IpcBlockedError) as raised:
                parent.request_opt10081(
                    request_id="req-d9810-rros",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertIn("OSError", str(raised.exception))
        self._assert_fail_closed(
            parent,
            "req-d9810-rros",
            expect_pending_tr=True,
            cause_token="OSError",
        )
        self.assertNotIn("TR_RESULT", self._journal())

    def test_d9810_09_record_result_poisoned_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(
            self.budget,
            "record_result",
            side_effect=BudgetPoisonedError("HEADER_WRITE_FAILED"),
        ):
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d9810-poison",
                    stock_code="005930",
                    base_date="20261218",
                )
        self._assert_fail_closed(
            parent,
            "req-d9810-poison",
            expect_pending_tr=True,
            cause_token="BudgetPoisonedError",
        )
        self.assertNotIn("TR_RESULT", self._journal())

    def test_d9810_10_backup_fail_after_tr_result_append_blocks(self) -> None:
        parent = self._ready_parent()
        real_mirror = self.budget._mirror_backup

        def _mirror() -> None:
            journal = self._journal()
            if "TR_RESULT" in journal:
                raise OSError("backup update failed")
            return real_mirror()

        with patch.object(self.budget, "_mirror_backup", side_effect=_mirror):
            with self.assertRaises(IpcBlockedError):
                reply = parent.request_opt10081(
                    request_id="req-d9810-backup",
                    stock_code="005930",
                    base_date="20261218",
                )
                self.fail("record_result backup failure returned success: " + str(reply))
        self._assert_fail_closed(
            parent,
            "req-d9810-backup",
            expect_pending_tr=True,
            cause_token="OSError",
        )
        self.assertIn("TR_RESULT", self._journal())
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d9810_11_header_fail_after_tr_result_append_blocks(self) -> None:
        parent = self._ready_parent()
        real_header = self.budget._write_header_file

        def _header(text: str) -> None:
            journal = self._journal()
            if "TR_RESULT" in journal:
                raise OSError("header update failed")
            return real_header(text)

        with patch.object(self.budget, "_write_header_file", side_effect=_header):
            with self.assertRaises(IpcBlockedError):
                reply = parent.request_opt10081(
                    request_id="req-d9810-header",
                    stock_code="005930",
                    base_date="20261218",
                )
                self.fail("record_result header failure returned success: " + str(reply))
        self._assert_fail_closed(
            parent,
            "req-d9810-header",
            expect_pending_tr=True,
            cause_token="OSError",
        )
        self.assertIn("TR_RESULT", self._journal())
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d9810_12_normal_tr_path_records_result_and_clears_pending(self) -> None:
        parent = self._ready_parent()
        seen = {"intent_before_send": False}
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: Dict[str, Any]) -> None:
            if message.get("command") == "OPT10081_REQUEST":
                journal = self._journal()
                seen["intent_before_send"] = "TR_INTENT" in journal and "req-d9810-ok" in journal
                self.assertNotIn("TR_RESULT", journal)
            return real_send(conn, message)

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            with patch.object(parent, "_accept_tr_response", wraps=parent._accept_tr_response) as accept_mock:
                reply = parent.request_opt10081(
                    request_id="req-d9810-ok",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertTrue(seen["intent_before_send"])
        self.assertEqual(accept_mock.call_count, 1)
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

    def test_d9810_13_keyboardinterrupt_is_not_swallowed(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_journal_records", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                parent.request_opt10081(
                    request_id="req-d9810-kb",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(parent.pending_request_id, "req-d9810-kb")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIn("TR_INTENT", self._journal())


if __name__ == "__main__":
    unittest.main()
