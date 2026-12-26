"""D9.8.7 poll exception and mock_server_check state tests.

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
from tools.ocx_host.ipc import IpcError, recv_message
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d987-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class FakeConn:
    def __init__(
        self,
        *,
        poll_result: Any = True,
        poll_error: Optional[BaseException] = None,
        recv_error: Optional[BaseException] = None,
        recv_bytes_value: bytes = b"{}",
    ) -> None:
        self.poll_result = poll_result
        self.poll_error = poll_error
        self.recv_error = recv_error
        self.recv_bytes_value = recv_bytes_value
        self.poll_calls = 0

    def poll(self, timeout: float) -> Any:
        self.poll_calls += 1
        if self.poll_error is not None:
            raise self.poll_error
        return self.poll_result

    def recv_bytes(self, maxlength: int) -> bytes:
        if self.recv_error is not None:
            raise self.recv_error
        return self.recv_bytes_value


class D987PollAndServerCheckTests(unittest.TestCase):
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

    def _ready_for_server_check(self) -> FakeHostParent:
        parent = self._connected()
        parent.mock_connect()
        self.assertEqual(parent.state, "MOCK_CONNECTED")
        return parent

    def _assert_poll_blocked(self, parent: FakeHostParent) -> None:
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

    def _tamper_server_gubun(self, value: Any, *, drop: bool = False) -> FakeHostParent:
        parent = self._ready_for_server_check()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Dict[str, Any]:
            reply = dict(real_recv(conn, timeout_sec))
            payload = dict(reply.get("payload") or {})
            if drop:
                payload.pop("server_gubun", None)
            else:
                payload["server_gubun"] = value
            reply["payload"] = payload
            return reply

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(IpcBlockedError):
                parent.mock_server_check()
        return parent

    def test_d987_01_poll_oserror_becomes_ipc_error(self) -> None:
        conn = FakeConn(poll_error=OSError("poll oserror"))
        with self.assertRaises(IpcError) as ctx:
            recv_message(conn, 0.1)  # type: ignore[arg-type]
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(conn.poll_calls, 1)

    def test_d987_02_poll_valueerror_becomes_ipc_error(self) -> None:
        conn = FakeConn(poll_error=ValueError("poll valueerror"))
        with self.assertRaises(IpcError) as ctx:
            recv_message(conn, 0.1)  # type: ignore[arg-type]
        self.assertIsInstance(ctx.exception.__cause__, ValueError)
        self.assertEqual(conn.poll_calls, 1)

    def test_d987_03_poll_timeout_becomes_ipc_error(self) -> None:
        conn = FakeConn(poll_result=False)
        with self.assertRaises(IpcError) as ctx:
            recv_message(conn, 0.1)  # type: ignore[arg-type]
        self.assertIn("delayed or missing", str(ctx.exception))
        self.assertEqual(conn.poll_calls, 1)

    def test_d987_04_recv_bytes_error_becomes_ipc_error(self) -> None:
        conn = FakeConn(recv_error=OSError("recv_bytes failed"))
        with self.assertRaises(IpcError) as ctx:
            recv_message(conn, 0.1)  # type: ignore[arg-type]
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(conn.poll_calls, 1)

    def test_d987_05_decode_error_becomes_ipc_error(self) -> None:
        conn = FakeConn(recv_bytes_value=b"{not-json")
        with self.assertRaises(IpcError) as ctx:
            recv_message(conn, 0.1)  # type: ignore[arg-type]
        self.assertIsNotNone(ctx.exception.__cause__)
        self.assertEqual(conn.poll_calls, 1)

    def test_d987_06_general_rpc_poll_error_blocks(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=OSError("poll oserror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(parent.state, "BLOCKED")

    def test_d987_07_poll_error_keeps_ipc(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=ValueError("poll valueerror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertIsNotNone(parent.conn)
        self.assertFalse(parent.host_shutdown_confirmed)

    def test_d987_08_poll_error_sets_manual_recovery(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=OSError("poll oserror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertTrue(parent.manual_recovery_required)

    def test_d987_09_poll_error_rejects_host_status_retry(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=OSError("poll oserror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        with self.assertRaises(IpcBlockedError):
            parent.host_status()

    def test_d987_10_poll_error_rejects_mock_connect_retry(self) -> None:
        parent = self._connected()
        assert parent.conn is not None
        with patch.object(parent.conn, "poll", side_effect=OSError("poll oserror")):
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self._assert_poll_blocked(parent)

    def test_d987_11_server_gubun_one_succeeds(self) -> None:
        parent = self._ready_for_server_check()
        reply = parent.mock_server_check()
        self.assertEqual(reply["payload"]["server_gubun"], "1")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d987_12_server_gubun_zero_blocks(self) -> None:
        parent = self._tamper_server_gubun("0")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d987_13_server_gubun_missing_blocks(self) -> None:
        parent = self._tamper_server_gubun(None, drop=True)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d987_14_server_gubun_int_blocks(self) -> None:
        parent = self._tamper_server_gubun(1)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d987_15_server_gubun_true_blocks(self) -> None:
        parent = self._tamper_server_gubun(True)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")

    def test_d987_16_server_check_failure_keeps_blocked(self) -> None:
        parent = self._tamper_server_gubun("0")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d987_17_server_check_failure_not_mock_confirmed(self) -> None:
        parent = self._tamper_server_gubun("0")
        self.assertNotEqual(parent.state, "MOCK_CONFIRMED")
        self.assertEqual(parent.state, "BLOCKED")

    def test_d987_18_server_check_failure_rejects_set_input(self) -> None:
        parent = self._tamper_server_gubun("0")
        with self.assertRaises(IpcBlockedError):
            parent.set_input("종목코드", "005930")
        self.assertEqual(parent.state, "BLOCKED")

    def test_d987_19_server_check_failure_rejects_opt10081_without_intent(self) -> None:
        parent = self._tamper_server_gubun("0")
        before = self.budget.journal_path.read_text(encoding="utf-8") if self.budget.journal_path.exists() else ""
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d987-blocked",
                stock_code="005930",
                base_date="20261218",
            )
        after = self.budget.journal_path.read_text(encoding="utf-8") if self.budget.journal_path.exists() else ""
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("req-d987-blocked", after)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
