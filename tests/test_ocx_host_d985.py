"""D9.8.5 RPC type checks and start_host PID verification tests.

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
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d985-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D985RpcTypeAndPidTests(unittest.TestCase):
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

    def _assert_blocked_keeps_ipc(self, parent: FakeHostParent) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertNotEqual(parent.state, "CONNECTED")
        self.assertIsNone(parent.host_pid)
        with self.assertRaises(IpcBlockedError):
            parent.host_status()

    def _start_with_hello_tamper(self, mutator) -> FakeHostParent:
        parent = self._parent()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Dict[str, Any]:
            reply = real_recv(conn, timeout_sec)
            if reply.get("command") == "HOST_HELLO":
                reply = dict(reply)
                payload = reply.get("payload")
                if isinstance(payload, dict):
                    reply["payload"] = dict(payload)
                mutator(reply)
            return reply

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(IpcBlockedError):
                parent.start_host()
        return parent

    def test_d985_01_protocol_version_true_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("protocol_version", True))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_02_sequence_true_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("sequence", True))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_03_protocol_version_string_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("protocol_version", "1"))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_04_sequence_string_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("sequence", "1"))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_05_missing_command_id_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.pop("command_id", None))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_06_missing_request_id_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.pop("request_id", None))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_07_payload_type_error_rejected(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("payload", "bad-payload"))
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_08_invalid_response_blocks_parent(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("protocol_version", True))
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "CONNECTED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d985_09_blocked_rejects_host_status_retry(self) -> None:
        parent = self._start_with_hello_tamper(lambda reply: reply.__setitem__("sequence", True))
        self._assert_blocked_keeps_ipc(parent)
        with self.assertRaises(IpcBlockedError):
            parent.host_status()

    def test_d985_10_start_host_pid_matches_proc(self) -> None:
        parent = self._parent()
        host_pid = parent.start_host()
        self.assertIsNotNone(parent.proc)
        self.assertEqual(host_pid, parent.proc.pid if parent.proc else None)
        self.assertEqual(parent.host_pid, parent.proc.pid if parent.proc else None)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d985_11_missing_hello_pid_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload.pop("host_pid", None)
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_12_zero_hello_pid_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = 0
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_13_negative_hello_pid_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = -7
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_14_bool_hello_pid_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = True
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_15_string_hello_pid_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = "1234"
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)

    def test_d985_16_hello_pid_mismatch_rejected(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = int(payload.get("host_pid") or 1) + 99
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self._assert_blocked_keeps_ipc(parent)
        self.assertIsNotNone(parent.proc)
        if parent.proc is not None:
            self.assertNotEqual(parent.host_pid, parent.proc.pid)

    def test_d985_17_pid_failure_does_not_connect(self) -> None:
        def _mutate(reply: Dict[str, Any]) -> None:
            payload = dict(reply.get("payload") or {})
            payload["host_pid"] = 0
            reply["payload"] = payload

        parent = self._start_with_hello_tamper(_mutate)
        self.assertNotEqual(parent.state, "CONNECTED")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNone(parent.host_pid)
        self.assertIsNotNone(parent.conn)


if __name__ == "__main__":
    unittest.main()
