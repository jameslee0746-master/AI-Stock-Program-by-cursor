"""D9.8.3 connect_existing PID and shutdown exit-confirmation tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
from tools.ocx_host.host import inspect_process
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d983-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D983ConnectShutdownTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parent: Optional[FakeHostParent] = None
        self.host_proc: Optional[subprocess.Popen] = None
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
        if self.host_proc is not None and self.host_proc.poll() is None:
            self.host_proc.kill()
            try:
                self.host_proc.wait(timeout=2.0)
            except Exception:
                pass
        if self.host_proc is not None:
            for stream in (self.host_proc.stdout, self.host_proc.stderr, self.host_proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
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

    def _start_unattached_host(self) -> subprocess.Popen:
        pipe = r"\\.\pipe\cursorai_ocx_host_d983_" + os.urandom(4).hex()
        ready = self.work / "unattached.ready"
        lock = self.work / "unattached.lock"
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [
                PYTHON,
                "-X",
                "utf8",
                "-m",
                "tools.ocx_host",
                "--fake",
                "--pipe",
                pipe,
                "--lock-file",
                str(lock),
                "--ready-file",
                str(ready),
                "--allow-stock",
                "005930",
            ],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None
        authkey = b"0123456789abcdef01234567"
        proc.stdin.write(authkey + b"\n")
        proc.stdin.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if ready.exists():
                break
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else b""
                raise AssertionError(err.decode("utf-8", errors="replace"))
            time.sleep(0.05)
        else:
            proc.kill()
            raise AssertionError("unattached host ready timeout")
        proc._d983_pipe = pipe  # type: ignore[attr-defined]
        proc._d983_authkey = authkey  # type: ignore[attr-defined]
        self.host_proc = proc
        return proc

    def _connect_existing(self) -> FakeHostParent:
        host = self._start_unattached_host()
        parent = self._parent()
        parent.connect_existing(host._d983_pipe, host._d983_authkey)  # type: ignore[attr-defined]
        return parent

    def test_d983_01_connect_existing_obtains_host_pid(self) -> None:
        parent = self._connect_existing()
        self.assertIsNone(parent.proc)
        self.assertIsInstance(parent.host_pid, int)
        self.assertGreater(parent.host_pid or 0, 0)
        self.assertEqual(parent.host_pid, self.host_proc.pid if self.host_proc else None)
        self.assertEqual(parent.state, "CONNECTED")
        self.assertEqual(inspect_process(int(parent.host_pid or 0))["status"], "ALIVE")

    def test_d983_02_missing_host_pid_rejected(self) -> None:
        host = self._start_unattached_host()
        parent = self._parent()
        real_rpc = FakeHostParent._rpc

        def _rpc(this: FakeHostParent, command: str, **kwargs: Any) -> Dict[str, Any]:
            reply = real_rpc(this, command, **kwargs)
            if command == "HOST_HELLO":
                payload = dict(reply.get("payload") or {})
                payload.pop("host_pid", None)
                reply = dict(reply)
                reply["payload"] = payload
            return reply

        with patch.object(FakeHostParent, "_rpc", _rpc):
            with self.assertRaises(IpcBlockedError):
                parent.connect_existing(host._d983_pipe, host._d983_authkey)  # type: ignore[attr-defined]
        self.assertIsNone(parent.host_pid)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertNotEqual(parent.state, "CONNECTED")

    def test_d983_03_connect_existing_shutdown_confirms_exit(self) -> None:
        parent = self._connect_existing()
        host_pid = int(parent.host_pid or 0)
        parent.shutdown()
        self.assertTrue(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "STOPPED")
        self.assertIsNone(parent.conn)
        self.assertEqual(inspect_process(host_pid)["status"], "DEAD")

    def test_d983_04_stopped_true_but_host_still_alive(self) -> None:
        parent = self._connect_existing()
        with patch("tools.ocx_host.host.inspect_process", return_value={"status": "ALIVE", "creation_time": 1}):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)

    def test_d983_05_delayed_host_exit_is_waited(self) -> None:
        parent = self._connect_existing()
        calls = {"n": 0}
        real = inspect_process

        def _inspect(pid: int) -> Dict[str, Any]:
            calls["n"] += 1
            if calls["n"] < 4:
                return {"status": "ALIVE", "creation_time": 1}
            return real(pid)

        with patch("tools.ocx_host.host.inspect_process", side_effect=_inspect):
            parent.shutdown()
        self.assertGreaterEqual(calls["n"], 4)
        self.assertTrue(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "STOPPED")
        self.assertIsNone(parent.conn)

    def test_d983_06_host_exit_timeout_blocks(self) -> None:
        parent = self._connect_existing()
        with patch("tools.ocx_host.host.inspect_process", return_value={"status": "ALIVE", "creation_time": 1}):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)

    def test_d983_07_host_pid_unknown_blocks(self) -> None:
        parent = self._connect_existing()
        with patch("tools.ocx_host.host.inspect_process", return_value={"status": "UNKNOWN", "creation_time": None}):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)

    def test_d983_08_host_pid_access_denied_blocks(self) -> None:
        parent = self._connect_existing()
        with patch("tools.ocx_host.host.inspect_process", return_value={"status": "ACCESS_DENIED", "creation_time": None}):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)

    def test_d983_09_close_refused_before_exit_confirmation(self) -> None:
        parent = self._connect_existing()
        with self.assertRaises(IpcBlockedError):
            parent.close()
        self.assertIsNotNone(parent.conn)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertNotEqual(parent.state, "STOPPED")

    def test_d983_10_ipc_closes_only_after_exit_confirmation(self) -> None:
        parent = self._connect_existing()
        self.assertIsNotNone(parent.conn)
        parent.shutdown()
        self.assertTrue(parent.host_shutdown_confirmed)
        self.assertIsNone(parent.conn)
        self.assertEqual(parent.state, "STOPPED")

    def test_d983_11_missing_pid_and_proc_cannot_confirm_shutdown(self) -> None:
        parent = self._connect_existing()
        parent.host_pid = None
        parent.proc = None
        real_rpc = parent._rpc

        def _rpc(command: str, **kwargs: Any) -> Dict[str, Any]:
            if command == "SHUTDOWN_REQUEST":
                return {
                    "ok": True,
                    "payload": {"stopped": True},
                    "command": "SHUTDOWN_REQUEST",
                }
            return real_rpc(command, **kwargs)

        with patch.object(parent, "_rpc", side_effect=_rpc):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "STOPPED")


if __name__ == "__main__":
    unittest.main()
