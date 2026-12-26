"""D9.8.1 negative IPC, lock, cancel, and shutdown tests.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
try:
    from tests.ocx_host_protocol_helper import send_protocol_probe
except ImportError:
    from ocx_host_protocol_helper import send_protocol_probe
from tools.ocx_host.host import FakeOcxHost, HostLock, HostLockError, inspect_process
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError
from tools.ocx_host.protocol import PROTOCOL_VERSION, ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d981-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class _D981Fixture:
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
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _assert_no_ok(self, request_id: str) -> None:
        journal = self._journal()
        self.assertIn(request_id, journal)
        self.assertNotIn('"fetch_status":"OK"', journal.replace(" ", ""))


def _host_message(host: FakeOcxHost, command: str, payload: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    host.last_sequence += 0
    message = {
        "protocol_version": PROTOCOL_VERSION,
        "command": command,
        "command_id": "cmd-" + uuid.uuid4().hex[:16],
        "request_id": "req-" + uuid.uuid4().hex[:12],
        "session_id": host.session_id or "sess-local-host01",
        "sequence": host.last_sequence + 1,
        "nonce": host.nonce or "localnoncevalue1",
        "payload": payload,
    }
    message.update(overrides)
    return message


def _armed_host() -> FakeOcxHost:
    host = FakeOcxHost(allowed_stock_codes=["005930"])
    hello = _host_message(host, "HOST_HELLO", {"role": "parent"}, session_id="sess-local-host01", nonce="localnoncevalue1")
    host.handle(hello)
    host.handle(_host_message(host, "MOCK_CONNECT", {"user_confirmed_mock": True}))
    host.handle(_host_message(host, "MOCK_SERVER_CHECK", {}))
    host.handle(_host_message(host, "SET_INPUT", {"key": "종목코드", "value": "005930"}))
    host.handle(_host_message(host, "SET_INPUT", {"key": "기준일자", "value": "20261218"}))
    host.handle(_host_message(host, "SET_INPUT", {"key": "수정주가구분", "value": "1"}))
    return host


class CancelPendingTests(_D981Fixture, unittest.TestCase):
    def test_d981_01_cancel_wrong_request_id_keeps_pending(self) -> None:
        host = _armed_host()
        host.pending_request_id = "request-A"
        host.state = "TR_PENDING"
        before_state = host.state
        with self.assertRaises(ProtocolError):
            host.handle(_host_message(host, "CANCEL_PENDING", {}, request_id="request-B"))
        self.assertEqual(host.pending_request_id, "request-A")
        self.assertEqual(host.state, before_state)
        self.assertEqual(host.cancel_count, 0)

    def test_d981_02_cancel_matching_request_id(self) -> None:
        host = _armed_host()
        host.pending_request_id = "request-A"
        host.state = "TR_PENDING"
        reply = host.handle(_host_message(host, "CANCEL_PENDING", {}, request_id="request-A"))
        self.assertTrue(reply["payload"]["cancelled"])
        self.assertEqual(reply["payload"]["request_id"], "request-A")
        self.assertIsNone(host.pending_request_id)
        self.assertEqual(host.state, "MOCK_CONFIRMED")
        self.assertEqual(host.cancel_count, 1)

    def test_d981_03_cancel_without_pending_rejected(self) -> None:
        host = _armed_host()
        state = host.state
        with self.assertRaises(ProtocolError) as ctx:
            host.handle(_host_message(host, "CANCEL_PENDING", {}, request_id="request-A"))
        self.assertIn("no pending request", str(ctx.exception))
        self.assertEqual(host.state, state)
        self.assertIsNone(host.pending_request_id)

    def test_d981_04_cancel_forged_session_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        reply = send_protocol_probe(parent, self._envelope(parent, "CANCEL_PENDING", {}, session_id="sess-forged-session"))
        self.assertFalse(reply["ok"])
        self.assertIn("session_id", str(reply.get("error")))

    def test_d981_05_cancel_duplicate_command_id_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        first = self._envelope(parent, "HOST_STATUS", {})
        self.assertTrue(send_protocol_probe(parent, first)["ok"])
        reply = send_protocol_probe(parent, self._envelope(parent, "CANCEL_PENDING", {}, command_id=first["command_id"]))
        self.assertFalse(reply["ok"])
        self.assertIn("command_id", str(reply.get("error")))

    def test_d981_06_cancel_stale_sequence_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        reply = send_protocol_probe(parent, self._envelope(parent, "CANCEL_PENDING", {}, sequence=1))
        self.assertFalse(reply["ok"])
        self.assertIn("sequence", str(reply.get("error")))

    def test_d981_07_repeated_cancel_rejected(self) -> None:
        host = _armed_host()
        host.pending_request_id = "request-A"
        host.state = "TR_PENDING"
        host.handle(_host_message(host, "CANCEL_PENDING", {}, request_id="request-A"))
        with self.assertRaises(ProtocolError):
            host.handle(_host_message(host, "CANCEL_PENDING", {}, request_id="request-A"))
        self.assertIsNone(host.pending_request_id)
        self.assertEqual(host.cancel_count, 1)
        self.assertEqual(host.state, "MOCK_CONFIRMED")


class TrResponseValidationTests(_D981Fixture, unittest.TestCase):
    def _expect_blocked(self, tamper: str, request_id: str) -> FakeHostParent:
        parent = self._ready_parent(tamper=tamper)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(request_id=request_id, stock_code="005930", base_date="20261218")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self._assert_no_ok(request_id)
        self.assertTrue(parent.audit_log_path.exists())
        return parent

    def test_d981_08_request_id_mismatch(self) -> None:
        self._expect_blocked("request_id", "req-d981-rid")

    def test_d981_09_command_id_mismatch(self) -> None:
        self._expect_blocked("command_id", "req-d981-cid")

    def test_d981_10_sequence_mismatch(self) -> None:
        self._expect_blocked("sequence", "req-d981-seq")

    def test_d981_11_session_id_mismatch(self) -> None:
        self._expect_blocked("session_id", "req-d981-sid")

    def test_d981_12_rq_name_mismatch(self) -> None:
        self._expect_blocked("rq_name", "req-d981-rq")

    def test_d981_13_screen_no_mismatch(self) -> None:
        self._expect_blocked("screen_no", "req-d981-scr")

    def test_d981_14_tr_code_mismatch(self) -> None:
        self._expect_blocked("tr_code", "req-d981-tr")

    def test_d981_15_command_mismatch(self) -> None:
        self._expect_blocked("command", "req-d981-cmd")

    def test_d981_16_result_error_is_not_ok(self) -> None:
        parent = self._ready_parent(tamper="result_error")
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(request_id="req-d981-err", stock_code="005930", base_date="20261218")
        journal = self._journal()
        self.assertIn('"fetch_status":"FETCH_FAILED"', journal.replace(" ", ""))
        self.assertNotIn('"fetch_status":"OK"', journal.replace(" ", ""))
        self.assertEqual(parent.state, "BLOCKED")

    def test_d981_17_result_empty_is_not_ok(self) -> None:
        parent = self._ready_parent(tamper="result_empty")
        reply = parent.request_opt10081(request_id="req-d981-empty", stock_code="005930", base_date="20261218")
        self.assertEqual(reply["payload"]["result"], "EMPTY")
        journal = self._journal()
        self.assertIn('"fetch_status":"EMPTY"', journal.replace(" ", ""))
        self.assertNotIn('"fetch_status":"OK"', journal.replace(" ", ""))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d981_18_invalid_result_blocked(self) -> None:
        self._expect_blocked("result_invalid", "req-d981-badres")

    def test_d981_19_repeat_cnt_negative(self) -> None:
        self._expect_blocked("repeat_neg", "req-d981-neg")

    def test_d981_20_repeat_cnt_rows_mismatch(self) -> None:
        self._expect_blocked("repeat_mismatch", "req-d981-mis")

    def test_d981_21_repeat_cnt_over_limit(self) -> None:
        self._expect_blocked("repeat_over", "req-d981-over")


class HostLockTests(_D981Fixture, unittest.TestCase):
    def _lock_path(self) -> Path:
        return self.work / "probe.lock"

    def test_d981_22_corrupt_json_lock_not_deleted(self) -> None:
        path = self._lock_path()
        path.write_text("{bad", encoding="utf-8")
        lock = HostLock(path)
        with self.assertRaises(HostLockError):
            lock.acquire()
        self.assertTrue(path.exists())
        self.assertEqual(path.read_text(encoding="utf-8"), "{bad")

    def test_d981_23_missing_pid_lock_not_deleted(self) -> None:
        path = self._lock_path()
        path.write_text(json.dumps({"host_instance_id": "abc"}), encoding="utf-8")
        with self.assertRaises(HostLockError):
            HostLock(path).acquire()
        self.assertTrue(path.exists())

    def test_d981_24_pid_zero_lock_not_deleted(self) -> None:
        path = self._lock_path()
        path.write_text(json.dumps({"pid": 0, "creation_time": 1, "host_instance_id": "abc"}), encoding="utf-8")
        with self.assertRaises(HostLockError):
            HostLock(path).acquire()
        self.assertTrue(path.exists())

    def _patch_inspect(self, fake_pid: int, status: str):
        real = inspect_process

        def _side(pid: int) -> Dict[str, Any]:
            if int(pid) == int(fake_pid):
                return {"status": status, "creation_time": None}
            return real(pid)

        return patch("tools.ocx_host.host.inspect_process", side_effect=_side)

    def test_d981_25_access_denied_keeps_lock(self) -> None:
        path = self._lock_path()
        path.write_text(json.dumps({"pid": 424242, "creation_time": 1, "host_instance_id": "abc"}), encoding="utf-8")
        with self._patch_inspect(424242, "ACCESS_DENIED"):
            with self.assertRaises(HostLockError) as ctx:
                HostLock(path).acquire()
        self.assertIn("ACCESS_DENIED", str(ctx.exception))
        self.assertTrue(path.exists())

    def test_d981_26_unknown_process_keeps_lock(self) -> None:
        path = self._lock_path()
        path.write_text(json.dumps({"pid": 424242, "creation_time": 1, "host_instance_id": "abc"}), encoding="utf-8")
        with self._patch_inspect(424242, "UNKNOWN"):
            with self.assertRaises(HostLockError) as ctx:
                HostLock(path).acquire()
        self.assertIn("UNKNOWN", str(ctx.exception))
        self.assertTrue(path.exists())

    def test_d981_27_confirmed_dead_pid_allows_stale_replace(self) -> None:
        path = self._lock_path()
        path.write_text(json.dumps({"pid": 424242, "creation_time": 1, "host_instance_id": "old"}), encoding="utf-8")
        with self._patch_inspect(424242, "DEAD"):
            lock = HostLock(path)
            lock.acquire()
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["host_instance_id"], lock.instance_id)
        lock.release()
        self.assertFalse(path.exists())

    def test_d981_28_pid_reuse_compares_creation_time(self) -> None:
        path = self._lock_path()
        live = inspect_process(os.getpid())
        self.assertEqual(live["status"], "ALIVE")
        path.write_text(
            json.dumps({"pid": os.getpid(), "creation_time": 1, "host_instance_id": "old-instance"}),
            encoding="utf-8",
        )
        lock = HostLock(path)
        lock.acquire()
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["host_instance_id"], lock.instance_id)
        self.assertNotEqual(data["creation_time"], 1)
        lock.release()

    def test_d981_29_concurrent_lock_race(self) -> None:
        path = self._lock_path()
        results = []

        def _try() -> None:
            lock = HostLock(path)
            try:
                lock.acquire()
                results.append(("ok", lock))
            except HostLockError:
                results.append(("blocked", None))

        threads = [threading.Thread(target=_try) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        winners = [item for item in results if item[0] == "ok"]
        self.assertEqual(len(winners), 1)
        winners[0][1].release()

    def test_d981_30_other_host_cannot_delete_lock(self) -> None:
        path = self._lock_path()
        owner = HostLock(path)
        owner.acquire()
        stranger = HostLock(path)
        stranger.instance_id = "not-the-owner"
        stranger.release()
        self.assertTrue(path.exists())
        owner.release()

    def test_d981_31_normal_exit_clears_own_lock(self) -> None:
        parent = self._parent()
        parent.start_host()
        lock_path = self.work / "host.lock"
        self.assertTrue(lock_path.exists())
        parent.shutdown()
        self.assertFalse(lock_path.exists())
        self.assertEqual(parent.state, "STOPPED")


class ParentShutdownTests(_D981Fixture, unittest.TestCase):
    def test_d981_32_shutdown_refused_while_pending(self) -> None:
        parent = self._ready_parent()
        parent.pending_request_id = "request-A"
        parent.pending_tr = {"request_id": "request-A"}
        parent.state = "TR_PENDING"
        with self.assertRaises(IpcBlockedError):
            parent.shutdown()
        self.assertEqual(parent.pending_request_id, "request-A")
        self.assertIsNotNone(parent.conn)
        self.assertIsNone(parent.proc.poll() if parent.proc else 0)

    def test_d981_33_host_shutdown_refusal_is_not_ignored(self) -> None:
        parent = self._ready_parent()
        parent.pending_request_id = "request-A"
        parent.state = "TR_PENDING"
        with self.assertRaises(IpcBlockedError):
            parent.shutdown()
        self.assertIsNotNone(parent.conn)

    def test_d981_34_shutdown_during_delayed_response(self) -> None:
        parent = self._parent(timeout_sec=1.0)
        parent.start_host(delay_sec=3.0)
        parent.prepare_mock_session()
        errors = []

        def _request() -> None:
            try:
                parent.request_opt10081(request_id="req-d981-delay", stock_code="005930", base_date="20261218")
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=_request)
        worker.start()
        time.sleep(0.3)
        with self.assertRaises(IpcBlockedError):
            parent.shutdown()
        self.assertIsNotNone(parent.conn)
        worker.join(timeout=4.0)
        self.assertTrue(errors)
        self.assertEqual(parent.state, "BLOCKED")
        self._assert_no_ok("req-d981-delay")
        with self.assertRaises(IpcBlockedError):
            parent.close()
        self.assertIsNotNone(parent.conn)

    def test_d981_35_shutdown_after_disconnect_refused(self) -> None:
        parent = self._ready_parent()
        assert parent.conn is not None
        parent.conn.close()
        parent.conn = None
        with self.assertRaises(IpcBlockedError):
            parent.shutdown()
        self.assertNotEqual(parent.state, "STOPPED")

    def test_d981_36_shutdown_after_success(self) -> None:
        parent = self._ready_parent()
        parent.request_opt10081(request_id="req-d981-ok", stock_code="005930", base_date="20261218")
        parent.shutdown()
        self.assertEqual(parent.state, "STOPPED")
        self.assertTrue(parent.host_shutdown_confirmed)

    def test_d981_37_close_before_host_exit_refused(self) -> None:
        parent = self._ready_parent()
        with self.assertRaises(IpcBlockedError):
            parent.close()
        self.assertIsNotNone(parent.conn)
        self.assertIsNone(parent.proc.poll() if parent.proc else 0)
        with self.assertRaises(IpcBlockedError):
            parent.kill_host()


if __name__ == "__main__":
    unittest.main()
