"""D9.8.15 pending_tr and reservation_sent restart guards.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9815-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9815PendingTrRestartGuardTests(unittest.TestCase):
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
                self.parent._reserved_intent = None
                self.parent._reservation_sent = False
                if self.parent.state in ("TR_PENDING", "TR_INTENT_WRITING"):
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

    def _snapshot(self, parent: FakeHostParent) -> dict:
        return {
            "proc": parent.proc,
            "conn": parent.conn,
            "pipe_address": parent.pipe_address,
            "host_pid": parent.host_pid,
        }

    def _assert_refs_unchanged(self, parent: FakeHostParent, before: dict) -> None:
        self.assertIs(parent.proc, before["proc"])
        self.assertIs(parent.conn, before["conn"])
        self.assertEqual(parent.pipe_address, before["pipe_address"])
        self.assertEqual(parent.host_pid, before["host_pid"])

    def _prepare_idle(self, parent: FakeHostParent, state: str) -> None:
        parent.state = state
        parent.host_shutdown_confirmed = state == "STOPPED"
        parent.pending_request_id = None
        parent._reserved_intent = None
        parent.pending_tr = None
        parent._reservation_sent = False
        parent.manual_recovery_required = False
        parent.conn = None
        parent.proc = None

    def _assert_attach_refused(self, parent: FakeHostParent, action: str) -> None:
        before = self._snapshot(parent)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with patch("tools.ocx_host.parent.connect_pipe") as connect_mock:
                with self.assertRaises(ProtocolError):
                    if action == "start_host":
                        parent.start_host()
                    else:
                        parent.connect_existing(
                            parent.pipe_address or r"\\.\pipe\unused",
                            parent.authkey or b"0123456789abcdef",
                        )
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(connect_mock.call_count, 0)
        self._assert_refs_unchanged(parent, before)

    def test_d9815_01_stopped_pending_tr_refuses_start_host(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        self._assert_attach_refused(parent, "start_host")

    def test_d9815_02_stopped_pending_tr_refuses_connect_existing(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9815_03_disconnected_pending_tr_refuses_start_host(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "DISCONNECTED")
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        self._assert_attach_refused(parent, "start_host")

    def test_d9815_04_disconnected_pending_tr_refuses_connect_existing(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "DISCONNECTED")
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9815_05_stopped_reservation_sent_refuses_start_host(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent._reservation_sent = True
        self._assert_attach_refused(parent, "start_host")

    def test_d9815_06_stopped_reservation_sent_refuses_connect_existing(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent._reservation_sent = True
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9815_07_clean_stopped_allows_restart(self) -> None:
        parent = self._parent()
        parent.start_host()
        parent.shutdown()
        self.assertEqual(parent.state, "STOPPED")
        self.assertTrue(parent.host_shutdown_confirmed)
        self.assertIsNone(parent.pending_tr)
        self.assertFalse(parent._reservation_sent)
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d9815_08_disconnected_allows_new_host(self) -> None:
        parent = self._parent()
        self.assertEqual(parent.state, "DISCONNECTED")
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        self.assertEqual(parent.state, "CONNECTED")
        self.assertIsNotNone(parent.proc)
        self.assertIsNotNone(parent.conn)

    def test_d9815_09_refuse_keeps_proc(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        before = parent.proc
        self._assert_attach_refused(parent, "start_host")
        self.assertIs(parent.proc, before)

    def test_d9815_10_refuse_keeps_conn(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "STOPPED")
        parent._reservation_sent = True
        before = parent.conn
        self._assert_attach_refused(parent, "connect_existing")
        self.assertIs(parent.conn, before)

    def test_d9815_11_refuse_keeps_pipe_and_pid(self) -> None:
        parent = self._parent()
        self._prepare_idle(parent, "DISCONNECTED")
        parent.pipe_address = r"\\.\pipe\kept"
        parent.host_pid = 4242
        parent.pending_tr = {"request_id": "stale-pending-tr"}
        self._assert_attach_refused(parent, "start_host")
        self.assertEqual(parent.pipe_address, r"\\.\pipe\kept")
        self.assertEqual(parent.host_pid, 4242)

    def test_d9815_12_refuse_does_not_launch_or_connect(self) -> None:
        parent = self._parent()
        cases = [
            ("STOPPED", {"pending_tr": {"request_id": "stale-pending-tr"}}),
            ("DISCONNECTED", {"pending_tr": {"request_id": "stale-pending-tr"}}),
            ("STOPPED", {"_reservation_sent": True}),
        ]
        for state, fields in cases:
            self._prepare_idle(parent, state)
            for name, value in fields.items():
                setattr(parent, name, value)
            self._assert_attach_refused(parent, "start_host")
            self._assert_attach_refused(parent, "connect_existing")


if __name__ == "__main__":
    unittest.main()
