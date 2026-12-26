"""D9.8.12 KeyboardInterrupt/SystemExit safety during TR_INTENT recording.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import inspect
import os
import tempfile
import traceback
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

from tools.daily_collector import call_budget as call_budget_mod
from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    QuietHoldError,
    RateLimitExceededError,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError, ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9812-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9812IntentWritingInterruptTests(unittest.TestCase):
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

    def _intent_lines(self, request_id: str) -> int:
        count = 0
        for raw in self._journal().splitlines():
            if request_id in raw and "TR_INTENT" in raw:
                count += 1
        return count

    def _request(self, parent: FakeHostParent, request_id: str) -> Any:
        return parent.request_opt10081(
            request_id=request_id,
            stock_code="005930",
            base_date="20261218",
        )

    def _assert_interrupt_blocked(self, parent: FakeHostParent, request_id: str) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())
        self.assertEqual(parent.pending_request_id, request_id)
        journal_before_retry = self._journal()
        intent_count = self._intent_lines(request_id)
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                self._request(parent, request_id + "-retry")
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(self._journal(), journal_before_retry)
        self.assertEqual(self._intent_lines(request_id), intent_count)
        self.assertNotIn(request_id + "-retry", self._journal())

    def _assert_no_reservation_side_effects(self, parent: FakeHostParent, request_id: str, before: str) -> None:
        self.assertEqual(self._journal(), before)
        self.assertNotIn(request_id, self._journal())
        self.assertIsNone(parent.pending_request_id)

    def test_d9812_01_keyboardinterrupt_before_journal_append(self) -> None:
        parent = self._ready_parent()
        before = self._journal()

        def _before_append(path: Path, line: str) -> None:
            raise KeyboardInterrupt()

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_before_append):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(KeyboardInterrupt):
                    self._request(parent, "req-d9812-kb-before")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)
        self.assertEqual(self._intent_lines("req-d9812-kb-before"), 0)
        self._assert_interrupt_blocked(parent, "req-d9812-kb-before")

    def test_d9812_02_keyboardinterrupt_after_journal_append(self) -> None:
        parent = self._ready_parent()

        def _append_then_interrupt(path: Path, line: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
            raise KeyboardInterrupt()

        caught: Optional[BaseException] = None
        tb = None
        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_append_then_interrupt):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                try:
                    self._request(parent, "req-d9812-kb-append")
                except KeyboardInterrupt as exc:
                    caught = exc
                    tb = exc.__traceback__
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertIsNotNone(tb)
        frames = "".join(traceback.format_tb(tb))
        self.assertIn("request_opt10081", frames)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9812-kb-append"), 1)
        self._assert_interrupt_blocked(parent, "req-d9812-kb-append")

    def test_d9812_03_keyboardinterrupt_after_journal_fsync(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_interrupt(path: Path, line: str) -> None:
            real_append(path, line)
            raise KeyboardInterrupt()

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_interrupt):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(KeyboardInterrupt):
                    self._request(parent, "req-d9812-kb-fsync")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9812-kb-fsync"), 1)
        self._assert_interrupt_blocked(parent, "req-d9812-kb-fsync")

    def test_d9812_04_keyboardinterrupt_during_backup(self) -> None:
        parent = self._ready_parent()
        real_mirror = self.budget._mirror_backup

        def _mirror() -> None:
            journal = self._journal()
            if "TR_INTENT" in journal and "req-d9812-kb-backup" in journal:
                raise KeyboardInterrupt()
            return real_mirror()

        with patch.object(self.budget, "_mirror_backup", side_effect=_mirror):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(KeyboardInterrupt):
                    self._request(parent, "req-d9812-kb-backup")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9812-kb-backup"), 1)
        self._assert_interrupt_blocked(parent, "req-d9812-kb-backup")

    def test_d9812_05_keyboardinterrupt_during_header(self) -> None:
        parent = self._ready_parent()
        real_header = self.budget._write_header_file

        def _header(text: str) -> None:
            journal = self._journal()
            if "TR_INTENT" in journal and "req-d9812-kb-header" in journal:
                raise KeyboardInterrupt()
            return real_header(text)

        with patch.object(self.budget, "_write_header_file", side_effect=_header):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(KeyboardInterrupt):
                    self._request(parent, "req-d9812-kb-header")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9812-kb-header"), 1)
        self._assert_interrupt_blocked(parent, "req-d9812-kb-header")

    def test_d9812_06_keyboardinterrupt_propagates_to_caller(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_interrupt(path: Path, line: str) -> None:
            real_append(path, line)
            raise KeyboardInterrupt("d9812-kb-propagate")

        caught: Optional[BaseException] = None
        tb = None
        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_interrupt):
            try:
                self._request(parent, "req-d9812-kb-prop")
            except KeyboardInterrupt as exc:
                caught = exc
                tb = exc.__traceback__
        self.assertIsNotNone(caught)
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertEqual(str(caught), "d9812-kb-propagate")
        self.assertIsNotNone(tb)
        self.assertIn("request_opt10081", "".join(traceback.format_tb(tb)))
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d9812_07_remaining_tr_intent_leaves_parent_blocked(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_interrupt(path: Path, line: str) -> None:
            real_append(path, line)
            raise KeyboardInterrupt()

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9812-kb-remain")
        self.assertIn("TR_INTENT", self._journal())
        self.assertIn("req-d9812-kb-remain", self._journal())
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertEqual(parent.pending_request_id, "req-d9812-kb-remain")

    def test_d9812_08_blocked_after_interrupt_refuses_new_tr(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_interrupt(path: Path, line: str) -> None:
            real_append(path, line)
            raise KeyboardInterrupt()

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9812-kb-newtr")
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    self._request(parent, "req-d9812-kb-newtr-2")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9812_09_blocked_after_interrupt_refuses_general_rpc(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_interrupt(path: Path, line: str) -> None:
            real_append(path, line)
            raise KeyboardInterrupt()

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9812-kb-rpc")
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
            with self.assertRaises(IpcBlockedError):
                parent.mock_connect()
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9812_10_systemexit_after_journal_append(self) -> None:
        parent = self._ready_parent()

        def _append_then_exit(path: Path, line: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
            raise SystemExit(9)

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_append_then_exit):
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(SystemExit) as raised:
                    self._request(parent, "req-d9812-exit-append")
        self.assertEqual(raised.exception.code, 9)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._intent_lines("req-d9812-exit-append"), 1)
        self._assert_interrupt_blocked(parent, "req-d9812-exit-append")

    def test_d9812_11_systemexit_propagates_to_caller(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_exit(path: Path, line: str) -> None:
            real_append(path, line)
            raise SystemExit("d9812-exit-propagate")

        caught: Optional[BaseException] = None
        tb = None
        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_exit):
            try:
                self._request(parent, "req-d9812-exit-prop")
            except SystemExit as exc:
                caught = exc
                tb = exc.__traceback__
        self.assertIsNotNone(caught)
        self.assertIs(type(caught), SystemExit)
        self.assertEqual(caught.code, "d9812-exit-propagate")
        self.assertIsNotNone(tb)
        self.assertIn("request_opt10081", "".join(traceback.format_tb(tb)))
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9812_12_systemexit_leaves_parent_blocked(self) -> None:
        parent = self._ready_parent()
        real_append = call_budget_mod._fsync_append_line

        def _fsync_then_exit(path: Path, line: str) -> None:
            real_append(path, line)
            raise SystemExit(3)

        with patch("tools.daily_collector.call_budget._fsync_append_line", side_effect=_fsync_then_exit):
            with self.assertRaises(SystemExit):
                self._request(parent, "req-d9812-exit-blocked")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.pending_request_id, "req-d9812-exit-blocked")
        self.assertEqual(self._intent_lines("req-d9812-exit-blocked"), 1)

    def test_d9812_13_rate_limit_prereject_restores_state(self) -> None:
        self.budget.max_attempts_per_stock = 0
        parent = self._ready_parent()
        before = self._journal()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(RateLimitExceededError):
                self._request(parent, "req-d9812-rate")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)
        self.assertEqual(self._intent_lines("req-d9812-rate"), 0)

    def test_d9812_14_quiet_hold_prereject_restores_state(self) -> None:
        parent = self._ready_parent()
        before = self._journal()
        with patch.object(self.budget, "record_intent", side_effect=QuietHoldError("QUIET_HOLD")):
            with self.assertRaises(QuietHoldError):
                self._request(parent, "req-d9812-quiet")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)
        self.assertEqual(self._intent_lines("req-d9812-quiet"), 0)

    def test_d9812_15_journal_read_error_blocks_uncertain_prereject(self) -> None:
        parent = self._ready_parent()
        with patch.object(self.budget, "record_intent", side_effect=RateLimitExceededError("RATE")):
            with patch.object(parent, "_tr_intent_record_status", return_value=None):
                with patch("tools.ocx_host.parent.send_message") as send_mock:
                    with self.assertRaises(IpcBlockedError):
                        self._request(parent, "req-d9812-unread")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertEqual(parent.pending_request_id, "req-d9812-unread")
        self.assertEqual(self._intent_lines("req-d9812-unread"), 0)

    def test_d9812_16_normal_tr_path(self) -> None:
        parent = self._ready_parent()
        seen = {"writing": False, "pending_before_send": False}
        real_record = self.budget.record_intent
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _record(**kwargs: Any) -> Any:
            seen["writing"] = parent.state == "TR_INTENT_WRITING"
            return real_record(**kwargs)

        def _send(conn: Any, message: dict) -> None:
            if message.get("command") == "OPT10081_REQUEST":
                seen["pending_before_send"] = parent.state == "TR_PENDING"
                journal = self._journal()
                self.assertIn("TR_INTENT", journal)
                self.assertIn("req-d9812-ok", journal)
                self.assertNotIn("TR_RESULT", journal)
            return real_send(conn, message)

        with patch.object(self.budget, "record_intent", side_effect=_record):
            with patch("tools.ocx_host.parent.send_message", side_effect=_send):
                reply = self._request(parent, "req-d9812-ok")
        self.assertTrue(seen["writing"])
        self.assertTrue(seen["pending_before_send"])
        self.assertEqual(reply["command"], "TR_RESPONSE")
        self.assertEqual(reply["payload"]["result"], "OK")
        journal = self._journal()
        self.assertIn("TR_INTENT", journal)
        self.assertIn("TR_RESULT", journal)
        self.assertLess(journal.find("TR_INTENT"), journal.find("TR_RESULT"))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)
        self.assertIsNone(parent.pending_tr)
        self.assertFalse(parent.manual_recovery_required)

    def test_d9812_17_pending_and_duplicate_reservation_refused(self) -> None:
        parent = self._ready_parent()
        parent.pending_request_id = "req-d9812-pending"
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(ProtocolError):
                    self._request(parent, "req-d9812-dup")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        parent.pending_request_id = None
        reply = self._request(parent, "req-d9812-first")
        self.assertEqual(reply["payload"]["result"], "OK")
        with self.assertRaises(IpcBlockedError):
            self._request(parent, "req-d9812-first")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(self._intent_lines("req-d9812-first"), 1)

    def test_d9812_18_budget_limits_unchanged(self) -> None:
        signature = inspect.signature(PersistentCallBudget.__init__)
        self.assertEqual(signature.parameters["min_interval_sec"].default, 1.5)
        self.assertEqual(signature.parameters["max_per_second"].default, 1)
        self.assertEqual(signature.parameters["max_per_minute"].default, 40)
        self.assertEqual(signature.parameters["max_per_hour"].default, 250)
        self.assertEqual(signature.parameters["max_attempts_per_stock"].default, 3)
        source = (ROOT / "tools" / "daily_collector" / "call_budget.py").read_text(encoding="utf-8")
        self.assertIn("max_per_second: int = 1", source)
        self.assertIn("max_per_minute: int = 40", source)
        self.assertIn("max_per_hour: int = 250", source)
        self.assertIn("max_attempts_per_stock: int = 3", source)
        self.assertIn("min_interval_sec: float = 1.5", source)

    def test_d9812_19_non_mock_confirmed_creates_no_reservation(self) -> None:
        parent = self._parent()
        parent.start_host()
        self.assertEqual(parent.state, "CONNECTED")
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(ProtocolError):
                    self._request(parent, "req-d9812-connected")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self._assert_no_reservation_side_effects(parent, "req-d9812-connected", before)

        parent.mock_connect()
        self.assertEqual(parent.state, "MOCK_CONNECTED")
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(ProtocolError):
                    self._request(parent, "req-d9812-mockconn")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self._assert_no_reservation_side_effects(parent, "req-d9812-mockconn", before)

        parent.mock_server_check()
        parent.set_input("종목코드", "005930")
        parent.set_input("기준일자", "20261218")
        parent.set_input("수정주가구분", "1")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

        parent.state = "TR_INTENT_WRITING"
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(ProtocolError):
                    self._request(parent, "req-d9812-writing")
                with self.assertRaises(ProtocolError):
                    parent.host_status()
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)

        parent.state = "TR_PENDING"
        parent.pending_request_id = "req-d9812-already"
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(ProtocolError):
                    self._request(parent, "req-d9812-pending-state")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)

        parent.state = "BLOCKED"
        parent.pending_request_id = None
        parent.manual_recovery_required = True
        before = self._journal()
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    self._request(parent, "req-d9812-blocked")
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(self._journal(), before)

    def test_d9812_20_writing_state_forbids_rpc_and_new_reservation(self) -> None:
        parent = self._ready_parent()
        seen = {"rpc": False, "nested": False, "recover": False}
        real_record = self.budget.record_intent

        def _record(**kwargs: Any) -> Any:
            self.assertEqual(parent.state, "TR_INTENT_WRITING")
            with self.assertRaises(ProtocolError):
                parent.host_status()
            seen["rpc"] = True
            with self.assertRaises(ProtocolError):
                self._request(parent, "req-d9812-nested")
            seen["nested"] = True
            with self.assertRaises(ProtocolError):
                parent.mock_server_check()
            seen["recover"] = True
            self.assertEqual(parent.state, "TR_INTENT_WRITING")
            return real_record(**kwargs)

        with patch.object(self.budget, "record_intent", side_effect=_record):
            reply = self._request(parent, "req-d9812-guard")
        self.assertTrue(seen["rpc"])
        self.assertTrue(seen["nested"])
        self.assertTrue(seen["recover"])
        self.assertEqual(reply["payload"]["result"], "OK")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertEqual(self._intent_lines("req-d9812-nested"), 0)
        self.assertEqual(self._intent_lines("req-d9812-guard"), 1)


if __name__ == "__main__":
    unittest.main()
