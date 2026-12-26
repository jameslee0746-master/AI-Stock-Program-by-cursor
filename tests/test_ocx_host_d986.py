"""D9.8.6 general RPC transport and ok-field tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
from tools.ocx_host.ipc import IpcError
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d986-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D986RpcErrorAndOkTests(unittest.TestCase):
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

    def _connected(self, timeout_sec: float = 2.0) -> FakeHostParent:
        parent = self._parent(timeout_sec=timeout_sec)
        parent.start_host()
        self.assertEqual(parent.state, "CONNECTED")
        return parent

    def _assert_blocked_keeps_ipc(self, parent: FakeHostParent) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertNotEqual(parent.state, "CONNECTED")
        if parent.proc is not None:
            self.assertIsNone(parent.proc.poll())
        with self.assertRaises(IpcBlockedError):
            parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.mock_connect()
        with self.assertRaises(IpcBlockedError):
            parent.set_input("종목코드", "005930")

    def _tamper_ok(self, value: Any, *, drop: bool = False) -> FakeHostParent:
        parent = self._connected()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Dict[str, Any]:
            reply = dict(real_recv(conn, timeout_sec))
            if drop:
                reply.pop("ok", None)
            else:
                reply["ok"] = value
            return reply

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        return parent

    def test_d986_01_send_message_ipc_error_blocks(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.send_message", side_effect=IpcError("IPC send failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_02_recv_message_ipc_error_blocks(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.recv_message", side_effect=IpcError("IPC receive failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_03_response_timeout_blocks(self) -> None:
        parent = self._connected(timeout_sec=0.3)
        with patch("tools.ocx_host.parent.send_message", return_value=None):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertIn("receive failed", parent.last_error)
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_04_disconnect_blocks(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        parent.conn.close()
        with self.assertRaises(IpcBlockedError):
            parent.host_status()
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_05_uncertain_response_after_send_blocks(self) -> None:
        parent = self._connected()
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: Dict[str, Any]) -> None:
            real_send(conn, message)
            raise IpcError("IPC response uncertain after send")

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_06_error_sets_blocked(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.recv_message", side_effect=IpcError("IPC receive failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(parent.state, "BLOCKED")

    def test_d986_07_error_sets_manual_recovery_required(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.send_message", side_effect=IpcError("IPC send failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertTrue(parent.manual_recovery_required)

    def test_d986_08_error_keeps_ipc_connection(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.recv_message", side_effect=IpcError("IPC receive failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertIsNotNone(parent.conn)
        self.assertFalse(parent.host_shutdown_confirmed)

    def test_d986_09_blocked_rejects_host_status_retry(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.send_message", side_effect=IpcError("IPC send failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.host_status()

    def test_d986_10_blocked_rejects_mock_connect_retry(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.recv_message", side_effect=IpcError("IPC receive failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.mock_connect()

    def test_d986_11_blocked_rejects_set_input_retry(self) -> None:
        parent = self._connected()
        with patch("tools.ocx_host.parent.send_message", side_effect=IpcError("IPC send failed: injected")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.set_input("종목코드", "005930")

    def test_d986_12_ok_true_succeeds(self) -> None:
        parent = self._connected()
        reply = parent.host_status()
        self.assertIs(reply["ok"], True)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d986_13_ok_false_blocks(self) -> None:
        parent = self._tamper_ok(False)
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_14_ok_missing_blocks(self) -> None:
        parent = self._tamper_ok(None, drop=True)
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_15_ok_string_true_blocks(self) -> None:
        parent = self._tamper_ok("True")
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_16_ok_int_one_blocks(self) -> None:
        parent = self._tamper_ok(1)
        self._assert_blocked_keeps_ipc(parent)

    def test_d986_17_bad_ok_does_not_keep_connected(self) -> None:
        parent = self._tamper_ok(False)
        self.assertNotEqual(parent.state, "CONNECTED")
        self.assertEqual(parent.state, "BLOCKED")


if __name__ == "__main__":
    unittest.main()
