"""Dedicated opt10081-only OCX Guard (independent of Stage2C Guard and main.py).

Enforces D8.2 / D9 security boundaries:
- Single gateway for all OCX dynamicCall invocations.
- Strict allow-list:
    * CommConnect (once per process, mock server only, never auto-failover to real)
    * GetConnectState
    * GetLoginInfo("GetServerGubun") ONLY (all account/user info blocked)
    * SetInputValue for 종목코드, 기준일자, 수정주가구분 ONLY
    * CommRqData for opt10081 ONLY, with screen_no in 7101..7150 and != previous screen_no,
      and ONLY after write-ahead TR_INTENT fsync in PersistentCallBudget
    * GetRepeatCnt / GetCommData ONLY inside an active opt10081 response context
- Hard-blocks SendOrder*, CommTerminate, SetRealReg, SendCondition, CommKwRqData,
  account/balance/open-order TRs, and any other dynamicCall BEFORE touching OCX.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, Optional, Set

from .call_budget import PersistentCallBudget, ensure_exclusive_environment
from .config import (
    ALLOWED_ADJUST_FLAGS,
    ALLOWED_INPUT_KEYS,
    ALLOWED_TR_CODE,
    MOCK_SERVER_GUBUN,
    SCREEN_NO_END,
    SCREEN_NO_START,
)

_STOCK_CODE_RE = re.compile(r"^\d{6}$")
_YYYYMMDD_RE = re.compile(r"^\d{8}$")

BLOCKED_PREFIXES = (
    "SendOrder",
    "CommTerminate",
    "SetRealReg",
    "SendCondition",
    "CommKwRqData",
)

ALLOWED_DYNAMIC_CALL_NAMES = frozenset(
    {
        "CommConnect",
        "GetConnectState",
        "GetLoginInfo",
        "SetInputValue",
        "CommRqData",
        "GetRepeatCnt",
        "GetCommData",
    }
)


class DailyGuardViolation(SecurityError if hasattr(__builtins__, "SecurityError") else RuntimeError):
    """Raised whenever a disallowed OCX call or argument is attempted."""


def _method_name_from_sig(signature: str) -> str:
    return signature.split("(", 1)[0].strip()


def _enforce_allow_list(signature: str, args: tuple) -> None:
    """Reject a call before any dynamicCall. There is no second entry point."""
    method = _method_name_from_sig(signature)
    for prefix in BLOCKED_PREFIXES:
        if method.startswith(prefix):
            raise DailyGuardViolation(f"Guard blocked {method}: explicitly forbidden prefix {prefix}")
    if method not in ALLOWED_DYNAMIC_CALL_NAMES:
        raise DailyGuardViolation(f"Guard blocked {method}: not in opt10081 daily-bar allow-list")
    if method == "GetLoginInfo" and (len(args) != 1 or str(args[0]) != "GetServerGubun"):
        raise DailyGuardViolation("Guard blocked GetLoginInfo: only GetServerGubun is permitted")
    if method == "CommRqData" and (len(args) < 2 or str(args[1]).lower() != ALLOWED_TR_CODE):
        raise DailyGuardViolation("Guard blocked CommRqData: only opt10081 is permitted")


class OcxGateway:
    """Sole OCX call site. The widget lives only in these two closures, not as an attribute."""

    def __init__(self, raw: Any) -> None:
        def invoke(signature: str, args: tuple = ()) -> Any:
            _enforce_allow_list(signature, args)
            return raw.dynamicCall(signature, *args)

        def bind_signal(signal_name: str, slot: Any) -> None:
            if signal_name not in ("OnReceiveTrData", "OnReceiveMsg"):
                raise DailyGuardViolation(f"Guard blocked signal {signal_name}")
            signal = getattr(raw, signal_name, None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(slot)

        self.invoke = invoke
        self.bind_signal = bind_signal


class DailyBarGuard:
    """Single dynamicCall gateway for the standalone opt10081 daily-bar collector."""

    def __init__(
        self,
        ocx: Any,
        budget: PersistentCallBudget,
        allowed_stock_codes: Iterable[str],
        *,
        fixed_adjust_flag: str = "1",
        allow_continuation: bool = False,
        require_mock_server: bool = True,
        screen_start: int = SCREEN_NO_START,
        screen_end: int = SCREEN_NO_END,
        process_scanner: Optional[Any] = None,
        audit_path: Optional[Any] = None,
    ) -> None:
        if fixed_adjust_flag not in ALLOWED_ADJUST_FLAGS:
            raise DailyGuardViolation(f"Invalid fixed_adjust_flag: {fixed_adjust_flag}")
        codes = {str(c).strip() for c in allowed_stock_codes}
        if not codes or any(not _STOCK_CODE_RE.match(c) for c in codes):
            raise DailyGuardViolation("allowed_stock_codes must contain valid 6-digit stock codes")

        self._gateway = OcxGateway(ocx)
        self._budget = budget
        self._process_scanner = process_scanner
        self._audit_path = audit_path
        self._allowed_codes: Set[str] = codes
        self._fixed_adjust_flag = fixed_adjust_flag
        self._allow_continuation = bool(allow_continuation)
        self._require_mock_server = bool(require_mock_server)
        self._screen_start = int(screen_start)
        self._screen_end = int(screen_end)

        self._state = "DISCONNECTED"
        self._connect_called = False
        self._server_verified_mock = False
        self._last_screen_no: Optional[str] = None
        self._next_screen_num: int = self._screen_start
        self._staged_inputs: dict[str, str] = {}
        self._active_tr_response: Optional[str] = None
        self._closed = False
        self.blocked_attempts: list[dict[str, str]] = []

    def _block(self, method: str, reason: str) -> None:
        self.blocked_attempts.append({"method": method, "reason": reason})
        raise DailyGuardViolation(f"Guard blocked {method}: {reason}")

    def dynamic_call(self, signature: str, *args: Any) -> Any:
        """Gatekeeper for any raw dynamicCall attempt. Blocks everything outside allow-list."""
        method = _method_name_from_sig(str(signature))
        if self._closed:
            self._block(method, "guard is closed")

        for prefix in BLOCKED_PREFIXES:
            if method.startswith(prefix):
                self._block(method, f"explicitly forbidden prefix {prefix}")

        if method not in ALLOWED_DYNAMIC_CALL_NAMES:
            self._block(method, "not in opt10081 daily-bar allow-list")

        if method == "CommConnect":
            self._block(method, "use connect() only after the user confirms the mock server")

        if method == "GetConnectState":
            return self._gateway.invoke("GetConnectState()")

        if method == "GetLoginInfo":
            if len(args) != 1 or str(args[0]) != "GetServerGubun":
                self._block(method, "only GetServerGubun is permitted; account/user PII blocked")
            if self._state not in ("SERVER_TYPE_CHECK", "MOCK_SERVER_CONFIRMED", "TR_ALLOWED"):
                self._block(method, "GetServerGubun is only allowed during server type check")
            return str(self._gateway.invoke("GetLoginInfo(QString)", ("GetServerGubun",)) or "").strip()

        if method == "SetInputValue":
            if len(args) != 2:
                self._block(method, "SetInputValue requires (key, value)")
            return self.set_input_value(str(args[0]), str(args[1]))

        if method == "CommRqData":
            self._block(method, "use guard.comm_rq_opt10081() so write-ahead TR_INTENT is atomic")

        if method == "GetRepeatCnt":
            if self._active_tr_response != ALLOWED_TR_CODE:
                self._block(method, "GetRepeatCnt only allowed inside active opt10081 response")
            if len(args) != 2 or str(args[0]).lower() != ALLOWED_TR_CODE:
                self._block(method, "GetRepeatCnt trcode must be opt10081")
            return self._gateway.invoke("GetRepeatCnt(QString, QString)", (args[0], args[1]))

        if method == "GetCommData":
            if self._active_tr_response != ALLOWED_TR_CODE:
                self._block(method, "GetCommData only allowed inside active opt10081 response")
            if len(args) != 4 or str(args[0]).lower() != ALLOWED_TR_CODE:
                self._block(method, "GetCommData trcode must be opt10081")
            return self._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                (args[0], args[1], int(args[2]), str(args[3])),
            )

        self._block(method, "unhandled method")

    @property
    def state(self) -> str:
        return self._state

    def confirm_user_selected_mock(self) -> None:
        if self._state != "DISCONNECTED":
            self._block("confirm_user_selected_mock", f"invalid transition from {self._state}")
        self._state = "USER_CONFIRMED_MOCK"

    def connect(self) -> None:
        """CommConnect only after the user confirms the mock server. Never automatic."""
        if self._closed:
            self._block("CommConnect", "guard is closed")
        if self._state != "USER_CONFIRMED_MOCK":
            self._block("CommConnect", "user mock confirmation is required before CommConnect")
        if self._connect_called:
            self._block("CommConnect", "automatic re-login is forbidden")
        self._scan("BEFORE_CONNECT")
        self._connect_called = True
        self._state = "LOGIN_PENDING"
        self._gateway.invoke("CommConnect()")

    def mark_login_success(self) -> None:
        if self._state != "LOGIN_PENDING":
            self._block("GetConnectState", f"invalid transition from {self._state}")
        state = int(self._gateway.invoke("GetConnectState()") or 0)
        if state != 1:
            self._state = "BLOCKED"
            self._block("GetConnectState", f"login is not successful (state={state})")
        self._state = "LOGIN_SUCCESS"

    def begin_server_type_check(self) -> None:
        if self._state != "LOGIN_SUCCESS":
            self._block("GetServerGubun", f"invalid transition from {self._state}")
        self._state = "SERVER_TYPE_CHECK"

    def confirm_mock_server(self) -> str:
        if self._state != "SERVER_TYPE_CHECK":
            self._block("GetServerGubun", f"invalid transition from {self._state}")
        try:
            gubun = str(self._gateway.invoke("GetLoginInfo(QString)", ("GetServerGubun",)) or "").strip()
        except DailyGuardViolation:
            raise
        except Exception as exc:
            self._state = "BLOCKED"
            self._block("GetServerGubun", f"server check failed: {exc}")
        if self._require_mock_server and gubun != MOCK_SERVER_GUBUN:
            self._state = "BLOCKED"
            self._server_verified_mock = False
            self._block("GetServerGubun", f"mock server required (GetServerGubun=='1'), got {gubun!r}")
        self._server_verified_mock = True
        self._state = "MOCK_SERVER_CONFIRMED"
        return gubun

    def allow_tr(self) -> None:
        if self._state != "MOCK_SERVER_CONFIRMED" or not self._server_verified_mock:
            self._block("allow_tr", f"mock server is not confirmed (state={self._state})")
        self._state = "TR_ALLOWED"

    def arm_mock_session(self) -> None:
        """Test/helper path that still walks every login state. Does not skip a check."""
        self.confirm_user_selected_mock()
        self.connect()
        self.mark_login_success()
        self.begin_server_type_check()
        self.confirm_mock_server()
        self.allow_tr()

    def set_input_value(self, key: str, value: str) -> None:
        if self._closed:
            self._block("SetInputValue", "guard is closed")
        if key not in ALLOWED_INPUT_KEYS:
            self._block("SetInputValue", f"disallowed input key: {key}")
        val = str(value).strip()
        if key == "종목코드":
            if not _STOCK_CODE_RE.match(val) or val not in self._allowed_codes:
                self._block("SetInputValue", f"stock_code not in allowed list: {val}")
        elif key == "기준일자":
            if not _YYYYMMDD_RE.match(val):
                self._block("SetInputValue", f"invalid base_date format: {val}")
            try:
                datetime.strptime(val, "%Y%m%d")
            except ValueError:
                self._block("SetInputValue", f"invalid calendar date: {val}")
        elif key == "수정주가구분":
            if val != self._fixed_adjust_flag:
                self._block(
                    "SetInputValue",
                    f"adjust_flag {val!r} != fixed {self._fixed_adjust_flag!r}",
                )
        self._staged_inputs[key] = val
        self._gateway.invoke("SetInputValue(QString, QString)", (key, val))

    def allocate_screen_no(self) -> str:
        for _ in range(self._screen_end - self._screen_start + 1):
            candidate = f"{self._next_screen_num:04d}"
            self._next_screen_num += 1
            if self._next_screen_num > self._screen_end:
                self._next_screen_num = self._screen_start
            if candidate != self._last_screen_no:
                return candidate
        self._block("allocate_screen_no", "no distinct screen number available")
        return ""

    def comm_rq_opt10081(
        self,
        *,
        request_id: str,
        rq_name: str,
        tr_code: str,
        prev_next: int,
        call_class: str,
        parent_request_id: Optional[str] = None,
        screen_no: Optional[str] = None,
    ) -> tuple[int, str]:
        """Atomically validate inputs, fsync TR_INTENT, and invoke opt10081 CommRqData."""
        if self._closed:
            self._block("CommRqData", "guard is closed")
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            self._block("CommRqData", f"only {ALLOWED_TR_CODE} is allowed, got {tr_code!r}")
        if self._state != "TR_ALLOWED":
            self._block("CommRqData", f"TR blocked until TR_ALLOWED (state={self._state})")

        prev_next_int = int(prev_next)
        if prev_next_int not in (0, 2):
            self._block("CommRqData", f"invalid prev_next={prev_next_int}")
        if prev_next_int == 2 and not self._allow_continuation:
            self._block("CommRqData", "continuation (prev_next=2) disabled in config")

        for k in ALLOWED_INPUT_KEYS:
            if k not in self._staged_inputs:
                self._block("CommRqData", f"missing staged input {k}")

        chosen_screen = screen_no or self.allocate_screen_no()
        if not chosen_screen.isdigit() or not (self._screen_start <= int(chosen_screen) <= self._screen_end):
            self._block("CommRqData", f"screen_no {chosen_screen!r} outside {self._screen_start}-{self._screen_end}")
        if chosen_screen == self._last_screen_no:
            self._block("CommRqData", f"consecutive screen_no reuse forbidden: {chosen_screen}")

        def _send() -> Any:
            self._scan("BEFORE_COMM_RQ")
            self._last_screen_no = chosen_screen
            return self._gateway.invoke(
                "CommRqData(QString, QString, int, QString)",
                (rq_name, ALLOWED_TR_CODE, prev_next_int, chosen_screen),
            )

        _record, ret = self._budget.commit_intent_and_call(
            _send,
            request_id=request_id,
            stock_code=self._staged_inputs["종목코드"],
            base_date=self._staged_inputs["기준일자"],
            adjust_flag=self._staged_inputs["수정주가구분"],
            screen_no=chosen_screen,
            tr_code=ALLOWED_TR_CODE,
            call_class=call_class,
            prev_next=prev_next_int,
            parent_request_id=parent_request_id,
        )
        return int(ret), chosen_screen

    def enter_tr_response(self, tr_code: str) -> None:
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            self._block("OnReceiveTrData", f"unexpected tr_code {tr_code!r}")
        self._active_tr_response = ALLOWED_TR_CODE

    def exit_tr_response(self) -> None:
        self._active_tr_response = None

    def get_repeat_cnt(self, tr_code: str, rq_name: str) -> int:
        return int(self.dynamic_call("GetRepeatCnt(QString, QString)", tr_code, rq_name) or 0)

    def get_comm_data(self, tr_code: str, rq_name: str, index: int, field_name: str) -> str:
        val = self.dynamic_call("GetCommData(QString, QString, int, QString)", tr_code, rq_name, index, field_name)
        return "" if val is None else str(val)

    def bind_events(self, on_tr: Any, on_msg: Any) -> None:
        self._gateway.bind_signal("OnReceiveTrData", on_tr)
        self._gateway.bind_signal("OnReceiveMsg", on_msg)

    def set_process_scanner(self, scanner: Any) -> None:
        self._process_scanner = scanner

    def _scan(self, stage: str) -> None:
        if self._process_scanner is None:
            self._block(stage, "process scanner is not configured")
        ensure_exclusive_environment(self._process_scanner, audit_path=self._audit_path, stage=stage)

    def shutdown(self) -> None:
        """Clean shutdown WITHOUT calling CommTerminate (matches Stage2C / D8.2 policy)."""
        ShutdownManager().shutdown(self)


class ShutdownManager:
    """Only shutdown entry. It does not call CommTerminate."""

    def shutdown(self, guard: "DailyBarGuard") -> None:
        guard._active_tr_response = None
        guard._staged_inputs.clear()
        guard._closed = True
