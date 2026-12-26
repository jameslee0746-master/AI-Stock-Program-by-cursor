"""D9.8.4 general RPC response correlation tests.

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
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d984-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D984RpcCorrelationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parent: Optional[FakeHostParent] = None
        self.parents: list = []
        self.host_proc: Optional[subprocess.Popen] = None
        self.host_procs: list = []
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
        for parent in list(self.parents) + ([self.parent] if self.parent is not None else []):
            try:
                parent.kill_host(operator_approved=True)
            except Exception:
                pass
            try:
                parent.host_shutdown_confirmed = True
                parent.pending_request_id = None
                parent.pending_tr = None
                if parent.state == "TR_PENDING":
                    parent.state = "BLOCKED"
                parent.close()
            except Exception:
                pass
        for proc in list(self.host_procs) + ([self.host_proc] if self.host_proc is not None else []):
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr, proc.stdin):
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
        self.parents.append(self.parent)
        return self.parent

    def _start_unattached_host(self) -> subprocess.Popen:
        token = os.urandom(4).hex()
        pipe = r"\\.\pipe\cursorai_ocx_host_d984_" + token
        ready = self.work / ("unattached_" + token + ".ready")
        lock = self.work / ("unattached_" + token + ".lock")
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
        proc._d984_pipe = pipe  # type: ignore[attr-defined]
        proc._d984_authkey = authkey  # type: ignore[attr-defined]
        self.host_proc = proc
        self.host_procs.append(proc)
        return proc

    def _connect(self) -> FakeHostParent:
        host = self._start_unattached_host()
        parent = self._parent()
        parent.connect_existing(host._d984_pipe, host._d984_authkey)  # type: ignore[attr-defined]
        return parent

    def _assert_blocked_keeps_ipc(self, parent: FakeHostParent) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertNotEqual(parent.state, "CONNECTED")
        with self.assertRaises(IpcBlockedError):
            parent.host_status()

    def _tamper_status(self, field: str, value: Any) -> FakeHostParent:
        host = self._start_unattached_host()
        parent = self._parent()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Dict[str, Any]:
            reply = real_recv(conn, timeout_sec)
            if reply.get("command") == "HOST_HELLO":
                parent._d984_hello = dict(reply)  # type: ignore[attr-defined]
                return reply
            if reply.get("command") == "HOST_STATUS":
                if field == "reuse_hello":
                    saved = getattr(parent, "_d984_hello", None)
                    if saved is None:
                        raise AssertionError("HOST_HELLO reply was not captured")
                    return dict(saved)
                reply = dict(reply)
                reply[field] = value
            return reply

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(IpcBlockedError):
                parent.connect_existing(host._d984_pipe, host._d984_authkey)  # type: ignore[attr-defined]
        return parent

    def test_d984_01_host_hello_normal(self) -> None:
        parent = self._parent()
        parent.start_host()
        self.assertEqual(parent.state, "CONNECTED")
        self.assertGreater(parent.host_pid or 0, 0)

    def test_d984_02_host_status_normal(self) -> None:
        parent = self._connect()
        reply = parent.host_status()
        self.assertEqual(reply["command"], "HOST_STATUS")
        self.assertEqual(reply["request_id"].startswith("status-"), True)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d984_03_reuse_previous_hello_as_status_fails(self) -> None:
        parent = self._tamper_status("reuse_hello", None)
        self._assert_blocked_keeps_ipc(parent)
        self.assertIsNone(parent.host_pid)

    def test_d984_04_command_mismatch(self) -> None:
        parent = self._tamper_status("command", "HOST_HELLO")
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_05_command_id_mismatch(self) -> None:
        parent = self._tamper_status("command_id", "cmd-tampered-status")
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_06_request_id_mismatch(self) -> None:
        parent = self._tamper_status("request_id", "hello-existing")
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_07_sequence_mismatch(self) -> None:
        parent = self._tamper_status("sequence", 1)
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_08_protocol_version_mismatch(self) -> None:
        parent = self._tamper_status("protocol_version", 2)
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_09_session_id_mismatch(self) -> None:
        parent = self._tamper_status("session_id", "sess-tampered-status")
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_10_nonce_mismatch(self) -> None:
        parent = self._tamper_status("nonce", "tamperednoncevalue")
        self._assert_blocked_keeps_ipc(parent)

    def test_d984_11_same_pid_wrong_correlation_blocked(self) -> None:
        parent = self._tamper_status("reuse_hello", None)
        self._assert_blocked_keeps_ipc(parent)
        self.assertIsNone(parent.host_pid)
        self.assertNotEqual(parent.state, "CONNECTED")

    def test_d984_12_connected_only_after_valid_hello_and_status(self) -> None:
        parent = self._connect()
        self.assertEqual(parent.state, "CONNECTED")
        self.assertGreater(parent.host_pid or 0, 0)
        failed = self._tamper_status("command", "HOST_HELLO")
        self.assertNotEqual(failed.state, "CONNECTED")
        self.assertEqual(failed.state, "BLOCKED")
        self._assert_blocked_keeps_ipc(failed)


if __name__ == "__main__":
    unittest.main()
