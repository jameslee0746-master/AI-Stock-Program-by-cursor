"""D9.8.8 send_raw removal, BLOCKED raw refusal, and TR Budget path tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError
from tools.ocx_host.protocol import PROTOCOL_VERSION, ProtocolError

try:
    from tests.ocx_host_protocol_helper import send_protocol_probe
except ImportError:
    from ocx_host_protocol_helper import send_protocol_probe

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable
PARENT_SRC = (ROOT / "tools" / "ocx_host" / "parent.py").read_text(encoding="utf-8")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d988-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D988RawSendAndBudgetTests(unittest.TestCase):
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

    def _parent(self, timeout_sec: float = 2.0) -> FakeHostParent:
        self.parent = FakeHostParent(
            budget=self.budget,
            allowed_stock_codes=["005930"],
            work_dir=self.work,
            timeout_sec=timeout_sec,
            python_exe=PYTHON,
        )
        return self.parent

    def _connected(self) -> FakeHostParent:
        parent = self._parent()
        parent.start_host()
        self.assertEqual(parent.state, "CONNECTED")
        return parent

    def _ready_parent(self) -> FakeHostParent:
        parent = self._connected()
        parent.prepare_mock_session()
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        return parent

    def _envelope(self, parent: FakeHostParent, command: str, payload: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
        parent.sequence += 1
        message = {
            "protocol_version": PROTOCOL_VERSION,
            "command": command,
            "command_id": "cmd-" + uuid.uuid4().hex[:16],
            "request_id": "req-" + uuid.uuid4().hex[:12],
            "session_id": parent.session_id,
            "sequence": parent.sequence,
            "nonce": parent.nonce,
            "payload": payload,
        }
        message.update(overrides)
        return message

    def _journal(self) -> str:
        if not self.budget.journal_path.exists():
            return ""
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _block_with_poll_error(self) -> FakeHostParent:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=OSError("poll oserror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(parent.state, "BLOCKED")
        return parent

    def _assert_no_operational_raw(self, parent: FakeHostParent) -> None:
        self.assertFalse(hasattr(FakeHostParent, "send_raw"))
        self.assertFalse(hasattr(parent, "send_raw"))
        self.assertNotIn("def send_raw", PARENT_SRC)
        self.assertNotIn("ocx_host_protocol_helper", PARENT_SRC)

    def _assert_blocked_commands_refused(self, parent: FakeHostParent) -> None:
        self._assert_no_operational_raw(parent)
        with self.assertRaises(IpcBlockedError):
            parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.mock_connect()
        with self.assertRaises(IpcBlockedError):
            parent.set_input("종목코드", "005930")
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d988-blocked-tr",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("req-d988-blocked-tr", self._journal())

    def test_d988_01_blocked_host_status_raw_refused(self) -> None:
        parent = self._block_with_poll_error()
        self._assert_no_operational_raw(parent)
        with self.assertRaises(IpcBlockedError):
            parent.host_status()
        self.assertEqual(parent.state, "BLOCKED")

    def test_d988_02_blocked_mock_connect_raw_refused(self) -> None:
        parent = self._block_with_poll_error()
        self._assert_no_operational_raw(parent)
        with self.assertRaises(IpcBlockedError):
            parent.mock_connect()
        self.assertEqual(parent.state, "BLOCKED")

    def test_d988_03_blocked_set_input_raw_refused(self) -> None:
        parent = self._block_with_poll_error()
        self._assert_no_operational_raw(parent)
        with self.assertRaises(IpcBlockedError):
            parent.set_input("종목코드", "005930")
        self.assertEqual(parent.state, "BLOCKED")

    def test_d988_04_blocked_opt10081_raw_refused(self) -> None:
        parent = self._block_with_poll_error()
        self._assert_no_operational_raw(parent)
        before = self._journal()
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d988-raw-tr",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(self._journal(), before)
        self.assertNotIn("req-d988-raw-tr", self._journal())

    def test_d988_05_mock_server_check_failure_refuses_raw(self) -> None:
        parent = self._connected()
        parent.mock_connect()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Dict[str, Any]:
            reply = dict(real_recv(conn, timeout_sec))
            payload = dict(reply.get("payload") or {})
            payload["server_gubun"] = "0"
            reply["payload"] = payload
            return reply

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(IpcBlockedError):
                parent.mock_server_check()
        self.assertEqual(parent.state, "BLOCKED")
        self._assert_blocked_commands_refused(parent)

    def test_d988_06_poll_error_refuses_raw(self) -> None:
        parent = self._block_with_poll_error()
        self._assert_blocked_commands_refused(parent)
        self.assertTrue(parent.manual_recovery_required)
        self.assertIsNotNone(parent.conn)

    def test_d988_07_opt10081_without_tr_intent_cannot_use_parent_path(self) -> None:
        parent = self._ready_parent()
        self._assert_no_operational_raw(parent)
        before = self._journal()
        with self.assertRaises(ProtocolError):
            parent.request_opt10081(
                request_id="req-d988-nobudget",
                stock_code="005930",
                base_date="20261218",
                reserve_budget=False,
            )
        with self.assertRaises(ProtocolError):
            parent._rpc(
                "OPT10081_REQUEST",
                request_id="req-d988-direct-rpc",
                payload={
                    "stock_code": "005930",
                    "base_date": "20261218",
                    "adjust_flag": "1",
                    "rq_name": "주식일봉차트조회_abcd1234",
                    "screen_no": "7101",
                    "tr_code": "opt10081",
                    "prev_next": 0,
                    "reservation_id": "",
                },
            )
        after = self._journal()
        self.assertEqual(before, after)
        self.assertNotIn("req-d988-nobudget", after)
        self.assertNotIn("req-d988-direct-rpc", after)
        self.assertNotIn("TR_INTENT", after)

    def test_d988_08_request_opt10081_keeps_budget_procedure(self) -> None:
        parent = self._ready_parent()
        reply = parent.request_opt10081(
            request_id="req-d988-ok",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(reply["command"], "TR_RESPONSE")
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertIn("req-d988-ok", journal)
        self.assertLess(journal.find("TR_INTENT"), journal.find("TR_RESULT"))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d988_09_protocol_probe_helper_still_works(self) -> None:
        parent = self._connected()
        self._assert_no_operational_raw(parent)
        reply = send_protocol_probe(parent, self._envelope(parent, "HOST_STATUS", {}))
        self.assertTrue(reply["ok"])
        bad = self._envelope(parent, "HOST_STATUS", {})
        bad["command"] = "ACCOUNT_QUERY"
        denied = send_protocol_probe(parent, bad)
        self.assertFalse(denied["ok"])
        raw = self._envelope(
            parent,
            "OPT10081_REQUEST",
            {
                "stock_code": "005930",
                "base_date": "20261218",
                "adjust_flag": "1",
                "rq_name": "주식일봉차트조회_abcd1234",
                "screen_no": "7101",
                "tr_code": "opt10081",
                "prev_next": 0,
                "reservation_id": "",
            },
            request_id="req-d988-helper-tr",
        )
        host_reply = send_protocol_probe(parent, raw)
        self.assertFalse(host_reply["ok"])
        self.assertNotIn("req-d988-helper-tr", self._journal())


if __name__ == "__main__":
    unittest.main()
