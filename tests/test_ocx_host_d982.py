"""D9.8.2 HostLock race, TR_RESPONSE ok, close, and shutdown tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
from tools.ocx_host.host import HostLock, HostLockError, current_process_creation_time, inspect_process
from tools.ocx_host.ipc import IpcError
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError
from tools.ocx_host.protocol import ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable

LOCK_WORKER = r"""
import json, os, sys, time
from pathlib import Path
from tools.ocx_host import host as host_mod
from tools.ocx_host.host import HostLock, HostLockError, current_process_creation_time, inspect_process

lock_path = Path(sys.argv[1])
result_path = Path(sys.argv[2])
hold_sec = float(sys.argv[3])
start_path = Path(sys.argv[4])
stale_pid = int(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] else 0
scan_mode = sys.argv[6] if len(sys.argv) > 6 else "real"
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline and not start_path.exists():
    time.sleep(0.01)

real_inspect = inspect_process
create_diag = {"called": False, "handle": None, "last_error": None}

def _read_lock_text():
    try:
        return lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "READ_ERROR: " + str(exc)

def _patched_inspect(pid):
    if scan_mode in ("dead", "unknown", "access_denied") and stale_pid and int(pid) == int(stale_pid):
        if scan_mode == "dead":
            return {"status": "DEAD", "creation_time": None}
        if scan_mode == "access_denied":
            return {"status": "ACCESS_DENIED", "creation_time": None, "error": 5}
        return {"status": "UNKNOWN", "creation_time": None}
    return real_inspect(pid)

if scan_mode != "real":
    host_mod.inspect_process = _patched_inspect

if os.name == "nt":
    import ctypes
    kernel32 = ctypes.windll.kernel32
    real_create = kernel32.CreateFileW
    class _CreateFileProbe(object):
        def __call__(self, *args):
            handle = real_create(*args)
            err = int(kernel32.GetLastError() or 0)
            create_diag["called"] = True
            create_diag["handle"] = int(handle) if handle is not None else None
            create_diag["last_error"] = err
            if handle is None or int(handle) in (-1, 0xFFFFFFFF):
                create_diag["failed"] = True
            return handle
        def __setattr__(self, name, value):
            if name == "_real":
                object.__setattr__(self, name, value)
            else:
                setattr(real_create, name, value)
    kernel32.CreateFileW = _CreateFileProbe()

diag = {
    "pid": os.getpid(),
    "scan_mode": scan_mode,
    "stale_pid": stale_pid or None,
    "real_inspect": real_inspect(stale_pid) if stale_pid else None,
    "effective_inspect": (host_mod.inspect_process(stale_pid) if stale_pid else None),
    "creation_time": current_process_creation_time(),
    "lock_before": _read_lock_text(),
}
lock = HostLock(lock_path)
try:
    lock.acquire()
    payload = {
        "status": "ok",
        "pid": lock.pid,
        "instance_id": lock.instance_id,
        "create_file": create_diag,
        "lock_after": _read_lock_text(),
    }
    payload.update(diag)
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    time.sleep(hold_sec)
    lock.release()
except HostLockError as exc:
    payload = {
        "status": "blocked",
        "error": str(exc),
        "create_file": create_diag,
        "lock_after": _read_lock_text(),
    }
    payload.update(diag)
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    try:
        lock.release()
    except Exception:
        pass
except Exception as exc:
    payload = {
        "status": "error",
        "error": type(exc).__name__ + ": " + str(exc),
        "create_file": create_diag,
        "lock_after": _read_lock_text(),
    }
    payload.update(diag)
    result_path.write_text(json.dumps(payload), encoding="utf-8")
"""


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d982-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class _D982Fixture:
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

    def _ready_parent(self, **start_kw: Any) -> FakeHostParent:
        parent = self._parent(timeout_sec=float(start_kw.pop("timeout_sec", 2.0)))
        parent.start_host(**start_kw)
        parent.prepare_mock_session()
        return parent

    def _journal(self) -> str:
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _assert_no_ok(self, request_id: str) -> None:
        journal = self._journal()
        self.assertIn(request_id, journal)
        self.assertNotIn('"fetch_status":"OK"', journal.replace(" ", ""))

    def _run_lock_workers(
        self,
        lock_path: Path,
        count: int,
        hold_sec: float = 1.2,
        stale_pid: int = 0,
        scan_mode: str = "real",
    ) -> List[Dict[str, Any]]:
        start_path = self.work / "lock.start"
        if start_path.exists():
            start_path.unlink()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        procs = []
        results = []
        for index in range(count):
            result_path = self.work / f"lock_result_{index}.json"
            if result_path.exists():
                result_path.unlink()
            proc = subprocess.Popen(
                [
                    PYTHON,
                    "-X",
                    "utf8",
                    "-c",
                    LOCK_WORKER,
                    str(lock_path),
                    str(result_path),
                    str(hold_sec),
                    str(start_path),
                    str(stale_pid),
                    scan_mode,
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            procs.append((proc, result_path))
        time.sleep(0.2)
        start_path.write_text("go", encoding="utf-8")
        for proc, result_path in procs:
            proc.wait(timeout=10)
            stderr = proc.stderr.read() if proc.stderr else b""
            self.assertTrue(result_path.exists(), stderr)
            item = json.loads(result_path.read_text(encoding="utf-8"))
            item["worker_pid"] = proc.pid
            item["stderr"] = stderr.decode("utf-8", errors="replace")
            results.append(item)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        return results

    def _assert_lock_race(self, results: List[Dict[str, Any]], winners_expected: int, losers_expected: int) -> None:
        winners = [item for item in results if item.get("status") == "ok"]
        losers = [item for item in results if item.get("status") == "blocked"]
        detail = json.dumps(results, ensure_ascii=False, indent=2)
        self.assertEqual(len(winners), winners_expected, detail)
        self.assertEqual(len(losers), losers_expected, detail)


class HostLockRaceTests(_D982Fixture, unittest.TestCase):
    def test_d982_01_concurrent_create_when_absent(self) -> None:
        lock_path = self.work / "race_create.lock"
        results = self._run_lock_workers(lock_path, 3, hold_sec=0.8)
        self._assert_lock_race(results, 1, 2)

    def test_d982_02_concurrent_stale_replace_threads(self) -> None:
        lock_path = self.work / "race_stale_thread.lock"
        dead = subprocess.Popen([PYTHON, "-c", "pass"])
        dead.wait(timeout=5)
        lock_path.write_text(
            json.dumps({"pid": dead.pid, "creation_time": 1, "host_instance_id": "stale"}),
            encoding="utf-8",
        )
        results: List[Any] = []

        def _try() -> None:
            lock = HostLock(lock_path)
            try:
                lock.acquire()
                results.append(("ok", lock))
            except HostLockError:
                results.append(("blocked", None))

        threads = [threading.Thread(target=_try) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        winners = [item for item in results if item[0] == "ok"]
        self.assertEqual(len(winners), 1)
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertEqual(data["host_instance_id"], winners[0][1].instance_id)
        winners[0][1].release()

    def test_d982_03_concurrent_stale_replace_processes(self) -> None:
        lock_path = self.work / "race_stale_proc.lock"
        dead = subprocess.Popen([PYTHON, "-c", "pass"])
        dead.wait(timeout=5)
        real_status = inspect_process(dead.pid)
        lock_before = json.dumps({"pid": dead.pid, "creation_time": 1, "host_instance_id": "stale"})
        lock_path.write_text(lock_before, encoding="utf-8")
        results = self._run_lock_workers(
            lock_path,
            3,
            hold_sec=1.0,
            stale_pid=dead.pid,
            scan_mode="dead",
        )
        self._assert_lock_race(results, 1, 2)
        winners = [item for item in results if item["status"] == "ok"]
        held = json.loads(winners[0]["lock_after"])
        self.assertEqual(held["host_instance_id"], winners[0]["instance_id"], json.dumps(results, ensure_ascii=False))
        for item in results:
            self.assertEqual(item["effective_inspect"]["status"], "DEAD", json.dumps(results, ensure_ascii=False))
            self.assertIsNotNone(item.get("pid"))
            self.assertIn("creation_time", item)
            self.assertIn("real_inspect", item)
            self.assertIn("create_file", item)
        self.assertIn(real_status.get("status"), ("DEAD", "UNKNOWN", "ACCESS_DENIED", "ALIVE", "INVALID"))

    def test_d982_04_only_one_owner_in_all_races(self) -> None:
        absent = self.work / "owner_absent.lock"
        stale = self.work / "owner_stale.lock"
        dead = subprocess.Popen([PYTHON, "-c", "pass"])
        dead.wait(timeout=5)
        stale.write_text(
            json.dumps({"pid": dead.pid, "creation_time": 1, "host_instance_id": "stale"}),
            encoding="utf-8",
        )
        for path in (absent, stale):
            results = self._run_lock_workers(
                path,
                2,
                hold_sec=0.6,
                stale_pid=dead.pid if path == stale else 0,
                scan_mode="dead" if path == stale else "real",
            )
            winners = [item for item in results if item["status"] == "ok"]
            self.assertEqual(len(winners), 1, json.dumps(results, ensure_ascii=False, indent=2))

    def test_d982_05_loser_cannot_delete_winner_lock(self) -> None:
        lock_path = self.work / "owner_keep.lock"
        owner = HostLock(lock_path)
        owner.acquire()
        before = lock_path.read_text(encoding="utf-8")
        loser = HostLock(lock_path)
        with self.assertRaises(HostLockError):
            loser.acquire()
        loser.release()
        self.assertTrue(lock_path.exists())
        self.assertEqual(lock_path.read_text(encoding="utf-8"), before)
        owner.release()

    def test_d982_16_unknown_inspection_does_not_replace_stale_lock(self) -> None:
        lock_path = self.work / "race_unknown_proc.lock"
        dead = subprocess.Popen([PYTHON, "-c", "pass"])
        dead.wait(timeout=5)
        lock_before = json.dumps({"pid": dead.pid, "creation_time": 1, "host_instance_id": "stale-unknown"})
        lock_path.write_text(lock_before, encoding="utf-8")
        results = self._run_lock_workers(
            lock_path,
            3,
            hold_sec=0.4,
            stale_pid=dead.pid,
            scan_mode="unknown",
        )
        self._assert_lock_race(results, 0, 3)
        self.assertTrue(lock_path.exists())
        self.assertEqual(lock_path.read_text(encoding="utf-8"), lock_before)
        detail = json.dumps(results, ensure_ascii=False, indent=2)
        inspected_unknown = 0
        for item in results:
            self.assertEqual(item["effective_inspect"]["status"], "UNKNOWN", detail)
            self.assertNotEqual(item["effective_inspect"]["status"], "DEAD")
            self.assertNotEqual(item["effective_inspect"]["status"], "CLEAN")
            self.assertEqual(item.get("lock_after"), lock_before, detail)
            error = str(item.get("error") or "")
            create_file = item.get("create_file") or {}
            blocked_unknown = "LOCK_BLOCKED: process inspection UNKNOWN" in error
            blocked_guard = error == "duplicate host execution is blocked" and int(create_file.get("last_error") or 0) == 32
            self.assertTrue(blocked_unknown or blocked_guard, detail)
            if blocked_unknown:
                inspected_unknown += 1
        self.assertGreaterEqual(inspected_unknown, 1, detail)


class TrResponseOkTests(_D982Fixture, unittest.TestCase):
    def test_d982_06_ok_true_normal_response(self) -> None:
        parent = self._ready_parent()
        reply = parent.request_opt10081(request_id="req-d982-ok", stock_code="005930", base_date="20261218")
        self.assertIs(reply["ok"], True)
        self.assertEqual(reply["payload"]["result"], "OK")
        journal = self._journal()
        self.assertIn('"fetch_status":"OK"', journal.replace(" ", ""))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def _expect_bad_ok(self, tamper: str, request_id: str) -> None:
        parent = self._ready_parent(tamper=tamper)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(request_id=request_id, stock_code="005930", base_date="20261218")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertIsNotNone(parent.pending_tr)
        self._assert_no_ok(request_id)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(request_id=request_id + "-retry", stock_code="005930", base_date="20261218")

    def test_d982_07_ok_false_with_result_ok_rejected(self) -> None:
        self._expect_bad_ok("ok_false", "req-d982-okfalse")

    def test_d982_08_ok_missing_rejected(self) -> None:
        self._expect_bad_ok("ok_missing", "req-d982-okmiss")

    def test_d982_09_ok_string_true_rejected(self) -> None:
        self._expect_bad_ok("ok_string", "req-d982-okstr")

    def test_d982_10_ok_int_one_rejected(self) -> None:
        self._expect_bad_ok("ok_int", "req-d982-okint")


class ConnectCloseShutdownTests(_D982Fixture, unittest.TestCase):
    def _start_unattached_host(self) -> subprocess.Popen:
        pipe = r"\\.\pipe\cursorai_ocx_host_d982_" + os.urandom(4).hex()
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
        proc._d982_pipe = pipe  # type: ignore[attr-defined]
        proc._d982_authkey = authkey  # type: ignore[attr-defined]
        return proc

    def test_d982_11_connect_existing_close_requires_confirmation(self) -> None:
        host = self._start_unattached_host()
        try:
            parent = self._parent()
            parent.connect_existing(host._d982_pipe, host._d982_authkey)  # type: ignore[attr-defined]
            self.assertIsNone(parent.proc)
            self.assertIsNotNone(parent.conn)
            with self.assertRaises(IpcBlockedError):
                parent.close()
            self.assertIsNotNone(parent.conn)
            self.assertNotEqual(parent.state, "STOPPED")
        finally:
            if host.poll() is None:
                host.kill()
                host.wait(timeout=2)
            for stream in (host.stdout, host.stderr, host.stdin):
                if stream is not None:
                    stream.close()

    def test_d982_12_shutdown_reject_blocks(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_rpc", side_effect=ProtocolError("shutdown refused while TR is pending")):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)
        self.assertIsNone(parent.proc.poll() if parent.proc else 0)
        with self.assertRaises(IpcBlockedError):
            parent.close()

    def test_d982_13_shutdown_timeout_blocks(self) -> None:
        parent = self._ready_parent()
        with patch("tools.ocx_host.parent.recv_message", side_effect=IpcError("IPC response delayed or missing")):
            with self.assertRaises(IpcBlockedError):
                parent.shutdown()
        self.assertEqual(parent.state, "BLOCKED")
        self.assertIsNotNone(parent.conn)
        self.assertIsNone(parent.proc.poll() if parent.proc else 0)
        with self.assertRaises(IpcBlockedError):
            parent.close()

    def test_d982_14_shutdown_disconnect_blocks(self) -> None:
        parent = self._ready_parent()
        assert parent.conn is not None
        parent.conn.close()
        with self.assertRaises(IpcBlockedError):
            parent.shutdown()
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotEqual(parent.state, "STOPPED")
        with self.assertRaises(IpcBlockedError):
            parent.kill_host()

    def test_d982_15_parent_has_no_cancel_api(self) -> None:
        self.assertFalse(hasattr(FakeHostParent, "cancel_pending"))
        self.assertFalse(hasattr(FakeHostParent, "cancel"))


if __name__ == "__main__":
    unittest.main()
