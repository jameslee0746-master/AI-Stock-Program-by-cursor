"""D9.8.9 reserved TR send and allow_tr_response removal tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import inspect
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError, make_rq_name
from tools.ocx_host.protocol import ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable
PARENT_SRC = (ROOT / "tools" / "ocx_host" / "parent.py").read_text(encoding="utf-8")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d989-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D989ReservedTrSendTests(unittest.TestCase):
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

    def _payload(self, request_id: str, **overrides: Any) -> Dict[str, Any]:
        payload = {
            "stock_code": "005930",
            "base_date": "20261218",
            "adjust_flag": "1",
            "rq_name": make_rq_name(request_id),
            "screen_no": "7101",
            "tr_code": "opt10081",
            "prev_next": 0,
            "reservation_id": request_id,
        }
        payload.update(overrides)
        return payload

    def _arm_reservation(self, parent: FakeHostParent, request_id: str) -> Dict[str, Any]:
        reserved = self.budget.record_intent(
            request_id=request_id,
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
            prev_next=0,
        )
        parent._reserved_intent = reserved
        parent._reservation_sent = False
        parent.pending_request_id = request_id
        parent.state = "TR_PENDING"
        return self._payload(request_id)

    def _assert_no_tr_records(self, request_id: str) -> None:
        journal = self._journal()
        self.assertNotIn(request_id, journal)
        self.assertNotIn("TR_INTENT", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d989_01_general_rpc_rejects_opt10081(self) -> None:
        parent = self._ready_parent()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(ProtocolError):
                parent._rpc("OPT10081_REQUEST", request_id="req-d989-rpc", payload=self._payload("req-d989-rpc"))
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self._assert_no_tr_records("req-d989-rpc")

    def test_d989_02_allow_tr_response_path_removed(self) -> None:
        parent = self._ready_parent()
        self.assertNotIn("allow_tr_response", PARENT_SRC)
        params = inspect.signature(FakeHostParent._rpc).parameters
        self.assertNotIn("allow_tr_response", params)
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(TypeError):
                parent._rpc(
                    "OPT10081_REQUEST",
                    request_id="req-d989-flag",
                    payload=self._payload("req-d989-flag"),
                    allow_tr_response=True,  # type: ignore[call-arg]
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d989_03_internal_send_without_budget_refused(self) -> None:
        parent = self._ready_parent()
        before_state = parent.state
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(ProtocolError):
                parent._send_reserved_opt10081(
                    request_id="req-d989-nobudget",
                    payload=self._payload("req-d989-nobudget"),
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, before_state)
        self._assert_no_tr_records("req-d989-nobudget")

    def test_d989_04_missing_tr_intent_does_not_send(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        parent.pending_request_id = "req-d989-nointent"
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent._send_reserved_opt10081(
                    request_id="req-d989-nointent",
                    payload=self._payload("req-d989-nointent"),
                )
        self.assertEqual(send_mock.call_count, 0)
        self._assert_no_tr_records("req-d989-nointent")

    def _expect_mismatch(self, request_id: str, **overrides: Any) -> None:
        parent = self._ready_parent()
        payload = self._arm_reservation(parent, request_id)
        payload.update(overrides)
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent._send_reserved_opt10081(request_id=request_id, payload=payload)
        self.assertEqual(send_mock.call_count, 0)
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d989_05_request_id_mismatch_refused(self) -> None:
        parent = self._ready_parent()
        payload = self._arm_reservation(parent, "req-d989-rid")
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent._send_reserved_opt10081(request_id="req-d989-other", payload=payload)
        self.assertEqual(send_mock.call_count, 0)

    def test_d989_06_stock_code_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-stock", stock_code="000660")

    def test_d989_07_base_date_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-date", base_date="20261217")

    def test_d989_08_adjust_flag_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-adj", adjust_flag="0")

    def test_d989_09_screen_no_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-scr", screen_no="7102")

    def test_d989_10_tr_code_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-tr", tr_code="opt10080")

    def test_d989_11_prev_next_mismatch_refused(self) -> None:
        self._expect_mismatch("req-d989-pn", prev_next=2)

    def test_d989_12_used_reservation_cannot_resend(self) -> None:
        parent = self._ready_parent()
        parent.request_opt10081(request_id="req-d989-once", stock_code="005930", base_date="20261218")
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent._send_reserved_opt10081(
                    request_id="req-d989-once",
                    payload=self._payload("req-d989-once"),
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d989_13_normal_request_sends_after_tr_intent_fsync(self) -> None:
        parent = self._ready_parent()
        seen = {"intent_before_send": False}
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: Dict[str, Any]) -> None:
            if message.get("command") == "OPT10081_REQUEST":
                journal = self._journal()
                seen["intent_before_send"] = "TR_INTENT" in journal and "req-d989-ok" in journal
                self.assertNotIn("TR_RESULT", journal)
            return real_send(conn, message)

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            reply = parent.request_opt10081(
                request_id="req-d989-ok",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertTrue(seen["intent_before_send"])
        self.assertEqual(reply["command"], "TR_RESPONSE")
        journal = self._journal()
        self.assertLess(journal.find("TR_INTENT"), journal.find("TR_RESULT"))

    def test_d989_14_normal_response_records_tr_result_via_accept(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_accept_tr_response", wraps=parent._accept_tr_response) as accept_mock:
            reply = parent.request_opt10081(
                request_id="req-d989-accept",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(accept_mock.call_count, 1)
        self.assertEqual(reply["payload"]["result"], "OK")
        journal = self._journal()
        self.assertIn("TR_RESULT", journal)
        self.assertIn('"fetch_status":"OK"', journal.replace(" ", ""))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)

    def test_d989_15_response_error_blocks(self) -> None:
        parent = self._parent()
        parent.start_host(tamper="rq_name")
        parent.prepare_mock_session()
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d989-bad",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertIsNotNone(parent.pending_request_id)

    def test_d989_16_failed_request_is_not_retried(self) -> None:
        parent = self._parent()
        parent.start_host(tamper="rq_name")
        parent.prepare_mock_session()
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d989-fail",
                stock_code="005930",
                base_date="20261218",
            )
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                parent.request_opt10081(
                    request_id="req-d989-fail-retry",
                    stock_code="005930",
                    base_date="20261218",
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("req-d989-fail-retry", self._journal())

    def test_d989_17_mock_confirmed_without_intent_direct_send_refused(self) -> None:
        parent = self._ready_parent()
        before_state = parent.state
        before_journal = self._journal()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(ProtocolError):
                parent._send_reserved_opt10081(
                    request_id="req-d989-direct",
                    payload=self._payload("req-d989-direct"),
                )
            with self.assertRaises(ProtocolError):
                parent._rpc(
                    "OPT10081_REQUEST",
                    request_id="req-d989-direct-rpc",
                    payload=self._payload("req-d989-direct-rpc"),
                )
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, before_state)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertEqual(self._journal(), before_journal)
        self._assert_no_tr_records("req-d989-direct")
        self.assertNotIn("req-d989-direct-rpc", self._journal())


if __name__ == "__main__":
    unittest.main()
