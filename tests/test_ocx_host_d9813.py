"""D9.8.13 TR transaction BaseException safety and TR_PENDING RPC refusal.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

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
        self._boot = "boot-d9813-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9813TransactionInterruptTests(unittest.TestCase):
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

    def _assert_blocked_after_interrupt(self, parent: FakeHostParent, request_id: str) -> None:
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertFalse(parent.host_shutdown_confirmed)
        self.assertIsNotNone(parent.conn)
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())
        journal_before = self._journal()
        with patch("tools.ocx_host.parent.send_message") as send_mock:
            with self.assertRaises(IpcBlockedError):
                self._request(parent, request_id + "-retry")
            with self.assertRaises(IpcBlockedError):
                parent.host_status()
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertEqual(self._journal(), journal_before)
        self.assertNotIn(request_id + "-retry", self._journal())

    def _run_with_trace(
        self,
        parent: FakeHostParent,
        request_id: str,
        predicate: Callable[[FakeHostParent, dict], bool],
        exc_factory: Callable[[], BaseException],
    ) -> BaseException:
        fired = {"done": False}

        def tracer(frame: Any, event: str, arg: Any) -> Any:
            if fired["done"]:
                return tracer
            if event == "line" and frame.f_code.co_name == "request_opt10081":
                loc = frame.f_locals
                traced_parent = loc.get("self")
                if traced_parent is parent and predicate(parent, loc):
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

    def _assert_propagated(self, caught: BaseException, expected_type: type, token: str) -> None:
        self.assertIs(type(caught), expected_type)
        self.assertIsNotNone(caught.__traceback__)
        self.assertIn("request_opt10081", "".join(traceback.format_tb(caught.__traceback__)))
        if token:
            self.assertIn(token, str(caught) if expected_type is KeyboardInterrupt else str(getattr(caught, "code", caught)))

    def test_d9813_01_keyboardinterrupt_immediately_after_tr_pending(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9813-pending-kb",
            lambda p, loc: p.state == "TR_PENDING" and loc.get("tx_outcome") == "IN_PROGRESS",
            lambda: KeyboardInterrupt("after-tr-pending"),
        )
        self._assert_propagated(caught, KeyboardInterrupt, "after-tr-pending")
        self.assertIn("TR_INTENT", self._journal())
        self.assertEqual(parent.pending_request_id, "req-d9813-pending-kb")
        self._assert_blocked_after_interrupt(parent, "req-d9813-pending-kb")

    def test_d9813_02_keyboardinterrupt_before_transaction_complete(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9813-complete-kb",
            lambda p, loc: (
                p.state == "MOCK_CONFIRMED"
                and p.pending_request_id is None
                and loc.get("tx_outcome") == "IN_PROGRESS"
                and "reply" in loc
            ),
            lambda: KeyboardInterrupt("before-complete"),
        )
        self._assert_propagated(caught, KeyboardInterrupt, "before-complete")
        self.assertIn("TR_RESULT", self._journal())
        self._assert_blocked_after_interrupt(parent, "req-d9813-complete-kb")

    def test_d9813_03_keyboardinterrupt_during_clean_prereject_restore(self) -> None:
        self.budget.max_attempts_per_stock = 0
        parent = self._ready_parent()

        def _restore() -> None:
            parent.state = "MOCK_CONFIRMED"
            raise KeyboardInterrupt("during-restore")

        with patch.object(parent, "_restore_after_clean_prereject", side_effect=_restore):
            with self.assertRaises(KeyboardInterrupt) as raised:
                self._request(parent, "req-d9813-restore-kb")
        self.assertEqual(str(raised.exception), "during-restore")
        self.assertEqual(self._journal().count("TR_INTENT"), 0)
        self._assert_blocked_after_interrupt(parent, "req-d9813-restore-kb")

    def test_d9813_04_interrupt_sets_blocked_and_manual_recovery(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_verify_reserved_intent_record", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-verify-kb")
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d9813_05_manual_recovery_required_after_pending_interrupt(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9813-manual-kb",
            lambda p, loc: p.state == "TR_PENDING" and loc.get("tx_outcome") == "IN_PROGRESS",
            KeyboardInterrupt,
        )
        self.assertIs(type(caught), KeyboardInterrupt)
        self.assertTrue(parent.manual_recovery_required)
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9813_06_original_keyboardinterrupt_propagates(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_verify_reserved_intent_record", side_effect=KeyboardInterrupt("propagate-kb")):
            caught = None
            try:
                self._request(parent, "req-d9813-prop-kb")
            except KeyboardInterrupt as exc:
                caught = exc
        self.assertIsNotNone(caught)
        self._assert_propagated(caught, KeyboardInterrupt, "propagate-kb")
        self.assertEqual(parent.state, "BLOCKED")

    def test_d9813_07_keyboardinterrupt_during_intent_verify(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_verify_reserved_intent_record", side_effect=KeyboardInterrupt("verify")):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-verify")
        self.assertEqual(parent.pending_request_id, "req-d9813-verify")
        self._assert_blocked_after_interrupt(parent, "req-d9813-verify")

    def test_d9813_08_keyboardinterrupt_before_reserved_send(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_send_reserved_opt10081", side_effect=KeyboardInterrupt("before-send-fn")):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-before-send-fn")
        self._assert_blocked_after_interrupt(parent, "req-d9813-before-send-fn")

    def test_d9813_09_keyboardinterrupt_before_send_message(self) -> None:
        parent = self._ready_parent()
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: dict) -> None:
            if message.get("command") == "OPT10081_REQUEST":
                raise KeyboardInterrupt("before-send-message")
            return real_send(conn, message)

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-before-send")
        self._assert_blocked_after_interrupt(parent, "req-d9813-before-send")

    def test_d9813_10_keyboardinterrupt_after_send_message(self) -> None:
        parent = self._ready_parent()
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: dict) -> None:
            real_send(conn, message)
            if message.get("command") == "OPT10081_REQUEST":
                raise KeyboardInterrupt("after-send-message")

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-after-send")
        self.assertEqual(parent.pending_request_id, "req-d9813-after-send")
        self._assert_blocked_after_interrupt(parent, "req-d9813-after-send")

    def test_d9813_11_keyboardinterrupt_during_recv_message(self) -> None:
        parent = self._ready_parent()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Any:
            if parent.state == "TR_PENDING" and parent._reservation_sent:
                raise KeyboardInterrupt("during-recv")
            return real_recv(conn, timeout_sec)

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-recv")
        self._assert_blocked_after_interrupt(parent, "req-d9813-recv")

    def test_d9813_12_keyboardinterrupt_during_tr_response_validation(self) -> None:
        parent = self._ready_parent()
        with patch.object(parent, "_accept_tr_response", side_effect=KeyboardInterrupt("during-accept")):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-accept")
        self._assert_blocked_after_interrupt(parent, "req-d9813-accept")

    def test_d9813_13_keyboardinterrupt_during_record_result(self) -> None:
        parent = self._ready_parent()
        with patch.object(self.budget, "record_result", side_effect=KeyboardInterrupt("during-result")):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-result")
        self.assertNotIn("TR_RESULT", self._journal())
        self.assertEqual(parent.pending_request_id, "req-d9813-result")
        self._assert_blocked_after_interrupt(parent, "req-d9813-result")

    def test_d9813_14_keyboardinterrupt_after_tr_result_append(self) -> None:
        parent = self._ready_parent()
        real_result = self.budget.record_result

        def _result(**kwargs: Any) -> Any:
            recorded = real_result(**kwargs)
            raise KeyboardInterrupt("after-result-append")

        with patch.object(self.budget, "record_result", side_effect=_result):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-after-result")
        self.assertIn("TR_RESULT", self._journal())
        self.assertEqual(parent.pending_request_id, "req-d9813-after-result")
        self._assert_blocked_after_interrupt(parent, "req-d9813-after-result")

    def test_d9813_15_keyboardinterrupt_during_pending_cleanup(self) -> None:
        parent = self._ready_parent()
        real_clear = parent._clear_pending_after_tr_result

        def _clear(recorded: Any, request_id: str) -> None:
            parent.pending_request_id = None
            raise KeyboardInterrupt("during-cleanup")

        with patch.object(parent, "_clear_pending_after_tr_result", side_effect=_clear):
            with self.assertRaises(KeyboardInterrupt):
                self._request(parent, "req-d9813-cleanup")
        self.assertIn("TR_RESULT", self._journal())
        self._assert_blocked_after_interrupt(parent, "req-d9813-cleanup")
        del real_clear

    def test_d9813_16_systemexit_during_tr_pending_transition(self) -> None:
        parent = self._ready_parent()
        caught = self._run_with_trace(
            parent,
            "req-d9813-pending-exit",
            lambda p, loc: p.state == "TR_PENDING" and loc.get("tx_outcome") == "IN_PROGRESS",
            lambda: SystemExit("pending-exit"),
        )
        self.assertIs(type(caught), SystemExit)
        self.assertEqual(caught.code, "pending-exit")
        self.assertIsNotNone(caught.__traceback__)
        self._assert_blocked_after_interrupt(parent, "req-d9813-pending-exit")

    def test_d9813_17_systemexit_after_send_message(self) -> None:
        parent = self._ready_parent()
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: dict) -> None:
            real_send(conn, message)
            if message.get("command") == "OPT10081_REQUEST":
                raise SystemExit(17)

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            with self.assertRaises(SystemExit) as raised:
                self._request(parent, "req-d9813-after-send-exit")
        self.assertEqual(raised.exception.code, 17)
        self._assert_blocked_after_interrupt(parent, "req-d9813-after-send-exit")

    def test_d9813_18_systemexit_during_recv_message(self) -> None:
        parent = self._ready_parent()
        real_recv = __import__("tools.ocx_host.parent", fromlist=["recv_message"]).recv_message

        def _recv(conn: Any, timeout_sec: float) -> Any:
            if parent.state == "TR_PENDING" and parent._reservation_sent:
                raise SystemExit(18)
            return real_recv(conn, timeout_sec)

        with patch("tools.ocx_host.parent.recv_message", side_effect=_recv):
            with self.assertRaises(SystemExit) as raised:
                self._request(parent, "req-d9813-recv-exit")
        self.assertEqual(raised.exception.code, 18)
        self._assert_blocked_after_interrupt(parent, "req-d9813-recv-exit")

    def test_d9813_19_systemexit_during_tr_result(self) -> None:
        parent = self._ready_parent()
        with patch.object(self.budget, "record_result", side_effect=SystemExit(19)):
            with self.assertRaises(SystemExit) as raised:
                self._request(parent, "req-d9813-result-exit")
        self.assertEqual(raised.exception.code, 19)
        self.assertEqual(parent.pending_request_id, "req-d9813-result-exit")
        self._assert_blocked_after_interrupt(parent, "req-d9813-result-exit")

    def _assert_tr_pending_rpc_refused(self, method_name: str) -> None:
        parent = self._ready_parent()
        seen = {"refused": False, "send_during_refuse": 0}
        real_send = __import__("tools.ocx_host.parent", fromlist=["send_message"]).send_message

        def _send(conn: Any, message: dict) -> None:
            if message.get("command") == "OPT10081_REQUEST":
                self.assertEqual(parent.state, "TR_PENDING")
                before = seen["send_during_refuse"]
                with patch("tools.ocx_host.parent.send_message", wraps=real_send) as nested_send:
                    with self.assertRaises(ProtocolError):
                        if method_name == "host_status":
                            parent.host_status()
                        elif method_name == "mock_connect":
                            parent.mock_connect()
                        elif method_name == "mock_server_check":
                            parent.mock_server_check()
                        else:
                            parent.set_input("종목코드", "005930")
                    seen["send_during_refuse"] = nested_send.call_count
                self.assertEqual(seen["send_during_refuse"], 0)
                seen["refused"] = True
                del before
            return real_send(conn, message)

        with patch("tools.ocx_host.parent.send_message", side_effect=_send):
            reply = self._request(parent, "req-d9813-rpc-" + method_name)
        self.assertTrue(seen["refused"])
        self.assertEqual(reply["payload"]["result"], "OK")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        status = parent.host_status()
        self.assertTrue(status["ok"])

    def test_d9813_20_tr_pending_refuses_host_status(self) -> None:
        self._assert_tr_pending_rpc_refused("host_status")

    def test_d9813_21_tr_pending_refuses_mock_connect(self) -> None:
        self._assert_tr_pending_rpc_refused("mock_connect")

    def test_d9813_22_tr_pending_refuses_mock_server_check(self) -> None:
        self._assert_tr_pending_rpc_refused("mock_server_check")

    def test_d9813_23_tr_pending_refuses_set_input(self) -> None:
        self._assert_tr_pending_rpc_refused("set_input")

    def test_d9813_24_rate_limit_prereject_restores_state(self) -> None:
        self.budget.max_attempts_per_stock = 0
        parent = self._ready_parent()
        before = self._journal()
        with self.assertRaises(RateLimitExceededError):
            self._request(parent, "req-d9813-rate")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)

    def test_d9813_25_quiet_hold_prereject_restores_state(self) -> None:
        parent = self._ready_parent()
        before = self._journal()
        with patch.object(self.budget, "record_intent", side_effect=QuietHoldError("QUIET_HOLD")):
            with self.assertRaises(QuietHoldError):
                self._request(parent, "req-d9813-quiet")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertFalse(parent.manual_recovery_required)
        self.assertIsNone(parent.pending_request_id)
        self.assertEqual(self._journal(), before)

    def test_d9813_26_normal_tr_then_general_rpc(self) -> None:
        parent = self._ready_parent()
        reply = self._request(parent, "req-d9813-ok")
        self.assertEqual(reply["payload"]["result"], "OK")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        self.assertIsNone(parent.pending_request_id)
        status = parent.host_status()
        self.assertTrue(status["ok"])
        parent.set_input("종목코드", "005930")
        self.assertEqual(parent.state, "MOCK_CONFIRMED")


if __name__ == "__main__":
    unittest.main()
