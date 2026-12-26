"""D9.8.14 TR_INTENT_WRITING entry interrupt safety and restart guards.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import inspect
import os
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    QuietHoldError,
    RateLimitExceededError,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError, ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9814-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9814EntryInterruptAndRestartGuardTests(unittest.TestCase):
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
        sys.settrace(None)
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

    def _request(self, parent: FakeHostParent, request_id: str) -> Any:
        return parent.request_opt10081(
            request_id=request_id,
            stock_code="005930",
            base_date="20261218",
        )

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

    def _assert_blocked_interrupt(self, parent: FakeHostParent, request_id: str) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())
        journal_before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    self._request(parent, request_id + "-retry")
                with self.assertRaises(IpcBlockedError):
                    parent.host_status()
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), journal_before)
        self.assertNotIn(request_id + "-retry", self._journal())

    def _request_line(self, needle: str) -> int:
        source, start = inspect.getsourcelines(FakeHostParent.request_opt10081)
        for offset, line in enumerate(source):
            if line.strip() == needle:
                return start + offset
        raise AssertionError("line not found: " + needle)

    def _run_with_trace(
        self,
        parent: FakeHostParent,
        request_id: str,
        predicate: Callable[..., bool],
        exc_factory: Callable[[], BaseException],
    ) -> BaseException:
        fired = {"done": False}

        def tracer(frame: Any, event: str, arg: Any) -> Any:
            if fired["done"]:
                return tracer
            if event == "line" and frame.f_code.co_name == "request_opt10081":
                loc = frame.f_locals
                traced_parent = loc.get("self")
                if traced_parent is parent and predicate(parent, loc, frame):
                    fired["done"] = True
                    raise exc_factory()
            return tracer

        caught: Optional[BaseException] = None
        sys.settrace(tracer)
        try:
            self._request(parent, request_id)
        except BaseException as exc:
            caught = exc
        finally:
            sys.settrace(None)
        self.assertTrue(fired["done"])
        self.assertIsNotNone(caught)
        return caught  # type: ignore[return-value]

    def test_d9814_01_keyboardinterrupt_after_tr_intent_writing(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9814-writing-kb",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING" and p.pending_request_id is None,
            lambda: KeyboardInterrupt("after-writing"),
        )
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertEqual(str(caught), "after-writing")
        self.assertIn("request_opt10081", "".join(traceback.format_tb(caught.__traceback__)))
        self._assert_blocked_interrupt(parent, "req-d9814-writing-kb")

    def test_d9814_02_keyboardinterrupt_after_pending_set(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9814-pending-kb",
            lambda p, loc, frame: (
                p.state == "TR_INTENT_WRITING"
                and p.pending_request_id == "req-d9814-pending-kb"
                and p._reserved_intent is None
            ),
            lambda: KeyboardInterrupt("after-pending"),
        )
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertEqual(parent.pending_request_id, "req-d9814-pending-kb")
        self._assert_blocked_interrupt(parent, "req-d9814-pending-kb")

    def test_d9814_03_systemexit_at_try_entry(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9814-try-exit",
            lambda p, loc, frame: (
                loc.get("tx_outcome") == "IN_PROGRESS"
                and p.state == "MOCK_CONFIRMED"
                and p.pending_request_id is None
                and frame.f_lineno == self._request_line('self.state = "TR_INTENT_WRITING"')
            ),
            lambda: SystemExit("try-entry"),
        )
        self.assertIs(type(caught), SystemExit)
        self.assertEqual(caught.code, "try-entry")
        self.assertIsNotNone(caught.__traceback__)
        self._assert_blocked_interrupt(parent, "req-d9814-try-exit")

    def test_d9814_04_systemexit_during_pending_set(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9814-pending-exit",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING" and p.pending_request_id is None,
            lambda: SystemExit(4),
        )
        self.assertIs(type(caught), SystemExit)
        self.assertEqual(caught.code, 4)
        self._assert_blocked_interrupt(parent, "req-d9814-pending-exit")

    def test_d9814_05_original_exception_propagates(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9814-prop",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            lambda: KeyboardInterrupt("propagate-entry"),
        )
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertEqual(str(caught), "propagate-entry")
        self.assertIn("request_opt10081", "".join(traceback.format_tb(caught.__traceback__)))

    def test_d9814_06_entry_interrupt_leaves_blocked(self) -> None:
        parent = self._ready_parent()
        self._run_with_trace(
            parent,
            "req-d9814-blocked",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            KeyboardInterrupt,
        )
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9814_07_manual_recovery_required(self) -> None:
        parent = self._ready_parent()
        self._run_with_trace(
            parent,
            "req-d9814-manual",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            KeyboardInterrupt,
        )
        self.assertTrue(parent.manual_recovery_required)

    def test_d9814_08_host_shutdown_confirmed_false(self) -> None:
        parent = self._ready_parent()
        self._run_with_trace(
            parent,
            "req-d9814-shutdown-flag",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            KeyboardInterrupt,
        )
        self.assertFalse(parent.host_shutdown_confirmed)

    def test_d9814_09_ipc_and_proc_kept(self) -> None:
        parent = self._ready_parent()
        before = self._snapshot(parent)
        self._run_with_trace(
            parent,
            "req-d9814-refs",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            KeyboardInterrupt,
        )
        self._assert_refs_unchanged(parent, before)
        self.assertIsNone(parent.proc.poll())

    def test_d9814_10_uncertain_intent_forbids_new_reservation(self) -> None:
        parent = self._ready_parent()
        self._run_with_trace(
            parent,
            "req-d9814-uncertain",
            lambda p, loc, frame: p.state == "TR_INTENT_WRITING",
            KeyboardInterrupt,
        )
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with self.assertRaises(IpcBlockedError):
                self._request(parent, "req-d9814-uncertain-2")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")

    def _assert_attach_refused(self, parent: FakeHostParent, action: str) -> None:
        before = self._snapshot(parent)
        if action == "start_host":
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent.start_host()
        else:
            with self.assertRaises((ProtocolError, IpcBlockedError)):
                parent.connect_existing(parent.pipe_address or r"\\.\pipe\unused", parent.authkey or b"0123456789abcdef")
        self._assert_refs_unchanged(parent, before)

    def test_d9814_11_writing_refuses_start_host(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_INTENT_WRITING"
        self._assert_attach_refused(parent, "start_host")

    def test_d9814_12_writing_refuses_connect_existing(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_INTENT_WRITING"
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9814_13_pending_refuses_start_host(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        parent.pending_request_id = "req-d9814-held"
        self._assert_attach_refused(parent, "start_host")

    def test_d9814_14_pending_refuses_connect_existing(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        parent.pending_request_id = "req-d9814-held"
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9814_15_pending_request_id_refuses_start_host(self) -> None:
        parent = self._ready_parent()
        parent.pending_request_id = "req-d9814-pending-only"
        self._assert_attach_refused(parent, "start_host")

    def test_d9814_16_reserved_intent_refuses_connect_existing(self) -> None:
        parent = self._ready_parent()
        parent._reserved_intent = object()
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9814_17_manual_recovery_refuses_restart(self) -> None:
        parent = self._ready_parent()
        parent.manual_recovery_required = True
        self._assert_attach_refused(parent, "start_host")
        self._assert_attach_refused(parent, "connect_existing")

    def test_d9814_18_refuse_keeps_proc(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        before = parent.proc
        with self.assertRaises(ProtocolError):
            parent.start_host()
        self.assertIs(parent.proc, before)

    def test_d9814_19_refuse_keeps_conn(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        before = parent.conn
        with self.assertRaises(ProtocolError):
            parent.connect_existing(parent.pipe_address, parent.authkey)
        self.assertIs(parent.conn, before)

    def test_d9814_20_refuse_keeps_pipe_and_pid(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_INTENT_WRITING"
        pipe = parent.pipe_address
        pid = parent.host_pid
        with self.assertRaises(ProtocolError):
            parent.start_host()
        self.assertEqual(parent.pipe_address, pipe)
        self.assertEqual(parent.host_pid, pid)

    def test_d9814_21_disconnected_start_host_regression(self) -> None:
        parent = self._parent()
        self.assertEqual(parent.state, "DISCONNECTED")
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        self.assertEqual(parent.state, "CONNECTED")
        self.assertIsNotNone(parent.proc)
        self.assertIsNotNone(parent.conn)

    def test_d9814_22_confirmed_stopped_allows_restart(self) -> None:
        parent = self._parent()
        parent.start_host()
        parent.shutdown()
        self.assertEqual(parent.state, "STOPPED")
        self.assertTrue(parent.host_shutdown_confirmed)
        self.assertIsNone(parent.conn)
        pid = parent.start_host()
        self.assertGreater(pid, 0)
        self.assertEqual(parent.state, "CONNECTED")

    def test_d9814_23_complete_only_after_result_and_pending_clear(self) -> None:
        parent = self._ready_parent()
        seen = {"complete_before_clear": False}
        real_clear = parent._clear_pending_after_tr_result

        def _clear(recorded: Any, request_id: str) -> None:
            seen["complete_before_clear"] = parent.state == "MOCK_CONFIRMED" and parent.pending_request_id is None
            return real_clear(recorded, request_id)

        with patch.object(parent, "_clear_pending_after_tr_result", side_effect=_clear):
            reply = self._request(parent, "req-d9814-complete")
        self.assertFalse(seen["complete_before_clear"])
        self.assertEqual(reply["payload"]["result"], "OK")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)
        self.assertIn("TR_RESULT", self._journal())

    def test_d9814_24_clean_prereject_requires_restore(self) -> None:
        self.budget.max_attempts_per_stock = 0
        parent = self._ready_parent()
        with self.assertRaises(RateLimitExceededError):
            self._request(parent, "req-d9814-rate")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)
        self.assertNotIn("TR_INTENT", self._journal())
        parent2_budget_hold = QuietHoldError("QUIET_HOLD")
        with patch.object(self.budget, "record_intent", side_effect=parent2_budget_hold):
            with self.assertRaises(QuietHoldError):
                self._request(parent, "req-d9814-quiet")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d9814_25_busy_states_refuse_general_rpc(self) -> None:
        parent = self._ready_parent()
        parent.state = "TR_PENDING"
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(ProtocolError):
                parent.host_status()
        self.assertEqual(send_mock.call_count, 0)
        parent.state = "TR_INTENT_WRITING"
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(ProtocolError):
                parent.host_status()
        self.assertEqual(send_mock.call_count, 0)

    def test_d9814_26_pending_kept_until_tr_result(self) -> None:
        parent = self._ready_parent()
        with patch.object(self.budget, "record_result", side_effect=OSError("record_result failed")):
            with self.assertRaises(IpcBlockedError):
                self._request(parent, "req-d9814-keep-pending")
        self.assertEqual(parent.pending_request_id, "req-d9814-keep-pending")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("TR_RESULT", self._journal())

    def test_d9814_27_close_refused_before_host_exit(self) -> None:
        parent = self._ready_parent()
        with self.assertRaises(IpcBlockedError):
            parent.close()
        self.assertIsNotNone(parent.conn)
        self.assertIsNone(parent.proc.poll())


if __name__ == "__main__":
    unittest.main()
