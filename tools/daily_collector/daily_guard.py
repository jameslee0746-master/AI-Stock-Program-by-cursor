"""Dedicated opt10081-only OCX Guard.

The raw OCX lives only in a process vault. The gateway does not store the
widget or the vault token on its public object graph. Every OCX call goes
through one command handler that applies a per-method allow-list.

Same-process Python code can still import the vault. That is not a complete
security boundary. A separate OCX host process is required to contain a
hostile caller inside this interpreter. This module does not start that host.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set

from .call_budget import PersistentCallBudget, ensure_exclusive_environment
from .config import (
    ALLOWED_ADJUST_FLAGS,
    ALLOWED_INPUT_KEYS,
    ALLOWED_RQ_NAME,
    ALLOWED_RQ_NAME_PREFIX,
    ALLOWED_TR_CODE,
    KOA_OUTPUT_FIELDS,
    MOCK_SERVER_GUBUN,
    SCREEN_NO_END,
    SCREEN_NO_START,
)

MAX_REPEAT_CNT = 900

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

_METHOD_SIGNATURES = {
    "CommConnect": "CommConnect()",
    "GetConnectState": "GetConnectState()",
    "GetLoginInfo": "GetLoginInfo(QString)",
    "SetInputValue": "SetInputValue(QString, QString)",
    "CommRqData": "CommRqData(QString, QString, int, QString)",
    "GetRepeatCnt": "GetRepeatCnt(QString, QString)",
    "GetCommData": "GetCommData(QString, QString, int, QString)",
}

_VAULT: Dict[str, Any] = {}
_INTERNAL_GATES: Dict[str, Any] = {}


def make_rq_name(request_id: str) -> str:
    """Build a per-request opt10081 name from the allowed prefix and a short request id."""
    digest = hashlib.sha256(str(request_id).encode("utf-8")).hexdigest()[:8]
    return ALLOWED_RQ_NAME_PREFIX + digest


def rq_name_allowed(rq_name: str) -> bool:
    text = str(rq_name or "")
    return text.startswith(ALLOWED_RQ_NAME_PREFIX) and len(text) > len(ALLOWED_RQ_NAME_PREFIX)


class DailyGuardViolation(SecurityError if hasattr(__builtins__, "SecurityError") else RuntimeError):
    """Raised whenever a disallowed OCX call or argument is attempted."""


def _method_name_from_sig(signature: str) -> str:
    return signature.split("(", 1)[0].strip()


def _is_order_method(method: str) -> bool:
    return method.startswith("SendOrder")


def seal_ocx(raw: Any) -> str:
    """Store the widget in the vault and return a token. Callers outside build_gateway must not keep it."""
    token = secrets.token_hex(16)
    _VAULT[token] = raw
    return token


def _vault_dynamic(token: str, signature: str, args: tuple) -> Any:
    """Removed arbitrary dynamicCall path. Any direct call is refused."""
    del token, args
    method = _method_name_from_sig(str(signature))
    raise DailyGuardViolation(
        f"Guard blocked {method}: arbitrary vault dynamicCall is removed; use the allowed command handler"
    )


def _vault_bind(token: str, signal_name: str, slot: Any) -> None:
    if signal_name not in ("OnReceiveTrData", "OnReceiveMsg", "OnEventConnect"):
        raise DailyGuardViolation(f"Guard blocked signal {signal_name}")
    raw = _VAULT.get(token)
    if raw is None:
        raise DailyGuardViolation("OCX vault token is not valid")
    signal = getattr(raw, signal_name, None)
    if signal is not None and hasattr(signal, "connect"):
        signal.connect(slot)


def _vault_disconnect(token: str, signal_name: str, slot: Any) -> None:
    raw = _VAULT.get(token)
    if raw is None:
        raise DailyGuardViolation("OCX vault token is not valid")
    signal = getattr(raw, signal_name, None)
    if signal is None:
        return
    if not hasattr(signal, "disconnect"):
        raise DailyGuardViolation(f"signal disconnect unavailable: {signal_name}")
    try:
        signal.disconnect(slot)
    except TypeError:
        # PyQt raises TypeError when the slot is already disconnected.
        slots = getattr(signal, "_slots", None)
        if isinstance(slots, list) and slot in slots:
            raise DailyGuardViolation(f"signal disconnect failed: {signal_name}")
        return
    except Exception as exc:
        raise DailyGuardViolation(f"signal disconnect failed: {signal_name}: {exc}") from exc
    slots = getattr(signal, "_slots", None)
    if isinstance(slots, list) and slot in slots:
        raise DailyGuardViolation(f"signal disconnect failed: {signal_name}")


def _enforce_allow_list(method: str, args: tuple) -> None:
    if _is_order_method(method):
        raise DailyGuardViolation(f"Guard blocked {method}: order functions are forbidden on every path")
    for prefix in BLOCKED_PREFIXES:
        if method.startswith(prefix):
            raise DailyGuardViolation(f"Guard blocked {method}: explicitly forbidden prefix {prefix}")
    if method not in ALLOWED_DYNAMIC_CALL_NAMES:
        raise DailyGuardViolation(f"Guard blocked {method}: not in opt10081 daily-bar allow-list")
    if method == "GetLoginInfo" and (len(args) != 1 or str(args[0]) != "GetServerGubun"):
        raise DailyGuardViolation("Guard blocked GetLoginInfo: only GetServerGubun is permitted")
    if method == "CommRqData":
        if len(args) < 4 or not rq_name_allowed(str(args[0])) or str(args[1]).lower() != ALLOWED_TR_CODE:
            raise DailyGuardViolation("Guard blocked CommRqData: only opt10081 is permitted")
        if int(args[2]) not in (0, 2):
            raise DailyGuardViolation(f"Guard blocked CommRqData: invalid prev_next={args[2]!r}")


def _execute_allowed(token: str, method: str, args: tuple, gate: Any = None) -> Any:
    """Single OCX command handler. External gate objects are rejected."""
    if gate is not None:
        raise DailyGuardViolation("external gate injection is forbidden")
    internal = _INTERNAL_GATES.get(token)
    if not isinstance(internal, _GatewayGate):
        raise DailyGuardViolation("internal gateway gate is not registered")
    _enforce_allow_list(method, args)
    internal.authorize(method, tuple(args))
    raw = _VAULT.get(token)
    if raw is None:
        raise DailyGuardViolation("OCX vault token is not valid")
    signature = _METHOD_SIGNATURES[method]
    return raw.dynamicCall(signature, *args)


class _GatewayGate:
    """Login, mock-server, allow-list, scan, and reservation checks for the command handler."""

    def __init__(self, gateway: "OcxGateway") -> None:
        self._gateway = gateway

    def authorize(self, method: str, args: tuple) -> None:
        gw = self._gateway
        if gw._closed:
            raise DailyGuardViolation("guard is closed")
        if method == "CommConnect":
            if gw._state != "LOGIN_PENDING" or not gw._connect_called:
                raise DailyGuardViolation("CommConnect requires explicit mock-server confirmation")
            return
        if method == "GetConnectState":
            return
        if method == "GetLoginInfo":
            if gw._state not in ("SERVER_TYPE_CHECK", "MOCK_SERVER_CONFIRMED", "TR_ALLOWED"):
                raise DailyGuardViolation("GetServerGubun is only allowed during server type check")
            return
        if method == "SetInputValue":
            if len(args) != 2:
                raise DailyGuardViolation("SetInputValue requires (key, value)")
            gw._validate_input(str(args[0]), str(args[1]))
            return
        if method == "CommRqData":
            gw._require_tr_ready()
            if not gw._reservation_open:
                raise DailyGuardViolation("CommRqData requires gateway budget reservation")
            stock = gw._staged_inputs.get("종목코드", "")
            if stock not in gw._allowed_codes:
                raise DailyGuardViolation(f"stock_code not in allowed list: {stock}")
            for key in ALLOWED_INPUT_KEYS:
                if key not in gw._staged_inputs:
                    raise DailyGuardViolation(f"missing staged input {key}")
            gw._scan("BEFORE_COMM_RQ_HANDLER")
            gw._require_tr_ready()
            screen = str(args[3])
            if screen != gw._last_screen_no:
                raise DailyGuardViolation("CommRqData screen_no does not match the reserved request")
            if str(args[0]) != gw._active_rq_name:
                raise DailyGuardViolation("CommRqData rq_name does not match the reserved request")
            return
        if method in ("GetRepeatCnt", "GetCommData"):
            gw._authorize_response_read(method, tuple(args))
            return
        raise DailyGuardViolation(f"Guard blocked {method}: unhandled method")


class OcxGateway:
    """Restricted OCX interface. The widget and vault token are not attributes."""

    def __init__(
        self,
        raw: Any,
        budget: PersistentCallBudget,
        allowed_stock_codes: Iterable[str],
        *,
        fixed_adjust_flag: str = "1",
        allow_continuation: bool = False,
        screen_start: int = SCREEN_NO_START,
        screen_end: int = SCREEN_NO_END,
        process_scanner: Optional[Any] = None,
        audit_path: Optional[Any] = None,
    ) -> None:
        codes = {str(code).strip() for code in allowed_stock_codes}
        if not codes or any(not _STOCK_CODE_RE.match(code) for code in codes):
            raise DailyGuardViolation("allowed_stock_codes must contain valid 6-digit stock codes")
        if fixed_adjust_flag not in ALLOWED_ADJUST_FLAGS:
            raise DailyGuardViolation(f"Invalid fixed_adjust_flag: {fixed_adjust_flag}")
        token = seal_ocx(raw)
        self._budget = budget
        self._allowed_codes = codes
        self._fixed_adjust_flag = fixed_adjust_flag
        self._allow_continuation = bool(allow_continuation)
        self._screen_start = int(screen_start)
        self._screen_end = int(screen_end)
        self._process_scanner = process_scanner
        self._audit_path = audit_path
        self._state = "DISCONNECTED"
        self._connect_called = False
        self._login_event_ok = False
        self._server_verified_mock = False
        self._staged_inputs: Dict[str, str] = {}
        self._active_tr_response: Optional[str] = None
        self._last_screen_no: Optional[str] = None
        self._next_screen_num = self._screen_start
        self._closed = False
        self._reservation_open = False
        self._allocated_screens: Set[str] = set()
        self._consumed_screens: Set[str] = set()
        self._active_rq_name: Optional[str] = None
        self._tr_state = "IDLE"
        self._completed_during_send = False
        self._last_response_result: Optional[str] = None
        self._callback_error: Optional[str] = None
        self._discarded_rq_names: Set[str] = set()
        self._active_request_id: Optional[str] = None
        self._tracked_response_read = False
        self._response_read_log: List[Dict[str, Any]] = []
        self._reset_extraction_state()
        self._bindings: list = []
        gate = _GatewayGate(self)
        _INTERNAL_GATES[token] = gate

        def _call(method: str, args: tuple) -> Any:
            return _execute_allowed(token, method, tuple(args))

        def _bind(signal_name: str, slot: Any) -> None:
            _vault_bind(token, signal_name, slot)
            self._bindings.append((signal_name, slot))

        def _unbind_all() -> None:
            failures = []
            for signal_name, slot in list(self._bindings):
                try:
                    _vault_disconnect(token, signal_name, slot)
                except Exception as exc:
                    failures.append(f"{signal_name}:{exc}")
            if failures:
                raise DailyGuardViolation("signal disconnect failed: " + "; ".join(failures))
            self._bindings.clear()

        def _release() -> None:
            _INTERNAL_GATES.pop(token, None)
            _VAULT.pop(token, None)

        self._call = _call
        self._bind = _bind
        self._unbind_all = _unbind_all
        self._release = _release
        self._bind("OnEventConnect", self._on_event_connect)

    def _on_event_connect(self, err_code: Any) -> None:
        self._login_event_ok = int(err_code) == 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def tr_state(self) -> str:
        return self._tr_state

    @property
    def last_response_result(self) -> Optional[str]:
        return self._last_response_result

    @property
    def callback_error(self) -> Optional[str]:
        return self._callback_error

    def _set_tr_state(self, state: str) -> None:
        self._tr_state = state

    def _require_not_blocked(self) -> None:
        if self._tr_state == "BLOCKED":
            raise DailyGuardViolation(
                "gateway is BLOCKED; restart the process before any OCX login, TR, or retry"
            )

    def _reset_extraction_state(self) -> None:
        self._response_entered = False
        self._repeat_cnt_read = False
        self._expected_row_count: Optional[int] = None
        self._completed_row_count = 0
        self._expected_fields = tuple(KOA_OUTPUT_FIELDS)
        self._successfully_read_fields: Set[tuple] = set()
        self._completed_rows: Set[int] = set()
        self._row_read_counts: Dict[int, int] = {}
        self._extraction_failed = False
        self._response_screen_no: Optional[str] = None
        self._response_rq_name: Optional[str] = None

    def _mark_extraction_failed(self, error: str) -> None:
        self._extraction_failed = True
        self.fail_response_processing(error)

    def _extraction_complete(self) -> bool:
        if self._extraction_failed or not self._response_entered or not self._repeat_cnt_read:
            return False
        if self._expected_row_count is None:
            return False
        expected_reads = int(self._expected_row_count) * len(self._expected_fields)
        return (
            self._completed_row_count == int(self._expected_row_count)
            and len(self._successfully_read_fields) == expected_reads
        )

    def _require_active_response(self, tr_code: str, rq_name: str) -> None:
        if self._tr_state != "RESPONSE_PROCESSING" or not self._response_entered:
            raise DailyGuardViolation("TR data read requires an entered response")
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            raise DailyGuardViolation(f"unexpected tr_code {tr_code!r}")
        if str(rq_name or "") != str(self._response_rq_name or ""):
            raise DailyGuardViolation("rq_name does not match the entered response")

    def _authorize_response_read(self, method: str, args: tuple) -> None:
        if not self._tracked_response_read:
            raise DailyGuardViolation(f"{method} is only allowed through tracked response reads")
        if self._tr_state != "RESPONSE_PROCESSING" or not self._response_entered:
            raise DailyGuardViolation(f"{method} only allowed inside active opt10081 response")
        if self._active_tr_response != ALLOWED_TR_CODE:
            raise DailyGuardViolation(f"{method} only allowed inside active opt10081 response")
        if method == "GetRepeatCnt":
            if len(args) != 2:
                raise DailyGuardViolation("GetRepeatCnt requires exactly (tr_code, rq_name)")
            tr_code, rq_name = args
            if str(tr_code).lower() != ALLOWED_TR_CODE:
                raise DailyGuardViolation("GetRepeatCnt tr_code is not opt10081")
            if str(rq_name or "") != str(self._response_rq_name or ""):
                raise DailyGuardViolation("GetRepeatCnt rq_name does not match the entered response")
            return
        if len(args) != 4:
            raise DailyGuardViolation("GetCommData requires exactly (tr_code, rq_name, index, field_name)")
        tr_code, rq_name, index, field_name = args
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            raise DailyGuardViolation("GetCommData tr_code is not opt10081")
        if str(rq_name or "") != str(self._response_rq_name or ""):
            raise DailyGuardViolation("GetCommData rq_name does not match the entered response")
        if not self._repeat_cnt_read or self._expected_row_count is None:
            raise DailyGuardViolation("GetCommData requires a successful GetRepeatCnt")
        if isinstance(index, bool):
            raise DailyGuardViolation("GetCommData index is invalid")
        try:
            row_index = int(index)
        except (TypeError, ValueError):
            raise DailyGuardViolation("GetCommData index is invalid")
        if row_index < 0 or row_index >= int(self._expected_row_count):
            raise DailyGuardViolation(f"GetCommData index out of range: {row_index}")
        if str(field_name) not in self._expected_fields:
            raise DailyGuardViolation(f"GetCommData field is not allowed: {field_name}")

    def _record_response_read(
        self,
        *,
        tr_code: str,
        rq_name: str,
        row_index: Optional[int],
        field_name: str,
        read_success: bool,
    ) -> None:
        self._response_read_log.append(
            {
                "request_id": self._active_request_id,
                "rq_name": str(rq_name),
                "screen_no": self._response_screen_no,
                "tr_code": str(tr_code).lower(),
                "row_index": row_index,
                "field_name": str(field_name),
                "read_success": bool(read_success),
            }
        )

    def _scan(self, stage: str) -> None:
        if self._process_scanner is None:
            raise DailyGuardViolation(f"{stage}: process scanner is not configured")
        ensure_exclusive_environment(self._process_scanner, audit_path=self._audit_path, stage=stage)

    def _require_tr_ready(self) -> None:
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        self._require_not_blocked()
        if self._state != "TR_ALLOWED" or not self._server_verified_mock or not self._login_event_ok:
            raise DailyGuardViolation(
                f"TR blocked until LOGIN_SUCCESS, MOCK_SERVER_CONFIRMED, and TR_ALLOWED (state={self._state})"
            )

    def invoke(self, signature: str, args: tuple = ()) -> Any:
        """Public call gate. CommRqData is never accepted here; reservation happens inside issue_opt10081."""
        method = _method_name_from_sig(signature)
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        if _is_order_method(method):
            raise DailyGuardViolation(f"Guard blocked {method}: order functions are forbidden on every path")
        if method == "CommConnect":
            self._require_not_blocked()
            if self._state != "USER_CONFIRMED_MOCK" or self._connect_called:
                raise DailyGuardViolation("CommConnect requires explicit mock-server confirmation")
            self._scan("BEFORE_CONNECT")
            self._connect_called = True
            self._state = "LOGIN_PENDING"
            return self._call("CommConnect", ())
        if method == "GetConnectState":
            _enforce_allow_list(method, tuple(args))
            return self._call("GetConnectState", ())
        if method == "GetLoginInfo":
            _enforce_allow_list(method, tuple(args))
            return self._call("GetLoginInfo", ("GetServerGubun",))
        if method == "SetInputValue":
            if len(args) != 2:
                raise DailyGuardViolation("SetInputValue requires (key, value)")
            return self.set_input_value(str(args[0]), str(args[1]))
        if method == "CommRqData":
            self._require_tr_ready()
            raise DailyGuardViolation("CommRqData requires gateway budget reservation; direct invoke is refused")
        if method in ("GetRepeatCnt", "GetCommData"):
            raise DailyGuardViolation(
                f"Guard blocked {method}: response data reads must use the tracked read path"
            )
        _enforce_allow_list(method, tuple(args))
        raise DailyGuardViolation(f"Guard blocked {method}: unhandled method")

    def bind_signal(self, signal_name: str, slot: Any) -> None:
        if signal_name not in ("OnReceiveTrData", "OnReceiveMsg", "OnEventConnect"):
            raise DailyGuardViolation(f"Guard blocked signal {signal_name}")
        self._bind(signal_name, slot)

    def confirm_user_selected_mock(self) -> None:
        self._require_not_blocked()
        if self._state != "DISCONNECTED":
            raise DailyGuardViolation(f"invalid transition from {self._state}")
        self._state = "USER_CONFIRMED_MOCK"

    def connect(self) -> None:
        self.invoke("CommConnect()")

    def mark_login_success(self) -> None:
        if self._state != "LOGIN_PENDING":
            raise DailyGuardViolation(f"invalid transition from {self._state}")
        if not self._login_event_ok:
            self._state = "BLOCKED"
            raise DailyGuardViolation("OnEventConnect success has not been observed")
        state = int(self.invoke("GetConnectState()") or 0)
        if state != 1:
            self._state = "BLOCKED"
            raise DailyGuardViolation(f"login is not successful (state={state})")
        self._state = "LOGIN_SUCCESS"

    def begin_server_type_check(self) -> None:
        if self._state != "LOGIN_SUCCESS":
            raise DailyGuardViolation(f"invalid transition from {self._state}")
        self._state = "SERVER_TYPE_CHECK"

    def confirm_mock_server(self) -> str:
        if self._state != "SERVER_TYPE_CHECK":
            raise DailyGuardViolation(f"invalid transition from {self._state}")
        gubun = str(self.invoke("GetLoginInfo(QString)", ("GetServerGubun",)) or "").strip()
        if gubun != MOCK_SERVER_GUBUN:
            self._state = "BLOCKED"
            self._server_verified_mock = False
            raise DailyGuardViolation(f"mock server required (GetServerGubun=='1'), got {gubun!r}")
        self._server_verified_mock = True
        self._state = "MOCK_SERVER_CONFIRMED"
        return gubun

    def allow_tr(self) -> None:
        if self._state != "MOCK_SERVER_CONFIRMED" or not self._server_verified_mock or not self._login_event_ok:
            raise DailyGuardViolation(f"mock server is not confirmed (state={self._state})")
        self._state = "TR_ALLOWED"

    def arm_mock_session(self) -> None:
        self._require_not_blocked()
        self.confirm_user_selected_mock()
        self.connect()
        self.mark_login_success()
        self.begin_server_type_check()
        self.confirm_mock_server()
        self.allow_tr()

    def _validate_input(self, key: str, value: str) -> str:
        if key not in ALLOWED_INPUT_KEYS:
            raise DailyGuardViolation(f"disallowed input key: {key}")
        val = str(value).strip()
        if key == "종목코드":
            if not _STOCK_CODE_RE.match(val) or val not in self._allowed_codes:
                raise DailyGuardViolation(f"stock_code not in allowed list: {val}")
        elif key == "기준일자":
            if not _YYYYMMDD_RE.match(val):
                raise DailyGuardViolation(f"invalid base_date format: {val}")
            datetime.strptime(val, "%Y%m%d")
        elif key == "수정주가구분" and val != self._fixed_adjust_flag:
            raise DailyGuardViolation(f"adjust_flag {val!r} != fixed {self._fixed_adjust_flag!r}")
        return val

    def set_input_value(self, key: str, value: str) -> None:
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        val = self._validate_input(key, value)
        self._staged_inputs[key] = val
        return self._call("SetInputValue", (key, val))

    def allocate_screen_no(self) -> str:
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        for number in range(self._screen_start, self._screen_end + 1):
            candidate = f"{number:04d}"
            if candidate not in self._allocated_screens and candidate not in self._consumed_screens:
                self._allocated_screens.add(candidate)
                return candidate
        raise DailyGuardViolation("SCREEN_POOL_EXHAUSTED")

    def _canonical_screen_no(self, screen_no: Any) -> str:
        if not isinstance(screen_no, str) or re.fullmatch(r"[0-9]{4}", screen_no) is None:
            raise DailyGuardViolation(f"screen_no {screen_no!r} is not a 4-digit ASCII screen number")
        number = int(screen_no)
        if not (self._screen_start <= number <= self._screen_end):
            raise DailyGuardViolation(f"screen_no {screen_no!r} outside allowed range")
        return screen_no

    def _claim_screen_for_tr(self, screen_no: Optional[str]) -> str:
        """Consume a screen number before any budget reservation. Used numbers never return."""
        if screen_no is None:
            chosen = self.allocate_screen_no()
        else:
            chosen = self._canonical_screen_no(screen_no)
            if chosen in self._consumed_screens:
                raise DailyGuardViolation(f"screen_no reuse forbidden: {chosen}")
            if chosen not in self._allocated_screens:
                self._allocated_screens.add(chosen)
        if chosen in self._consumed_screens:
            raise DailyGuardViolation(f"screen_no reuse forbidden: {chosen}")
        self._allocated_screens.discard(chosen)
        self._consumed_screens.add(chosen)
        return chosen

    def issue_opt10081(
        self,
        *,
        request_id: str,
        rq_name: str,
        tr_code: str,
        prev_next: int,
        call_class: str,
        parent_request_id: Optional[str] = None,
        screen_no: Optional[str] = None,
    ) -> tuple:
        """Check every TR condition, fsync TR_INTENT, then call OCX."""
        self._require_tr_ready()
        if str(rq_name) not in (ALLOWED_RQ_NAME, make_rq_name(request_id)) and not rq_name_allowed(str(rq_name)):
            raise DailyGuardViolation(f"only {ALLOWED_RQ_NAME} prefix is allowed, got {rq_name!r}")
        unique_rq_name = make_rq_name(request_id)
        if rq_name_allowed(str(rq_name)) and str(rq_name) != unique_rq_name:
            raise DailyGuardViolation("rq_name does not match this request_id")
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            raise DailyGuardViolation(f"only {ALLOWED_TR_CODE} is allowed, got {tr_code!r}")
        prev_next_int = int(prev_next)
        if prev_next_int not in (0, 2):
            raise DailyGuardViolation(f"invalid prev_next={prev_next_int}")
        if prev_next_int == 2 and not self._allow_continuation:
            raise DailyGuardViolation("continuation (prev_next=2) disabled in config")
        for key in ALLOWED_INPUT_KEYS:
            if key not in self._staged_inputs:
                raise DailyGuardViolation(f"missing staged input {key}")
        stock = self._staged_inputs["종목코드"]
        if stock not in self._allowed_codes:
            raise DailyGuardViolation(f"stock_code not in allowed list: {stock}")
        self._require_not_blocked()
        if self._tr_state != "IDLE":
            raise DailyGuardViolation(f"TR already pending (state={self._tr_state})")
        chosen = self._claim_screen_for_tr(screen_no)
        self._completed_during_send = False
        self._reset_extraction_state()
        self._active_request_id = str(request_id)
        self._response_read_log = []
        self._set_tr_state("RESERVED")

        def _send() -> Any:
            self._scan("BEFORE_COMM_RQ")
            self._require_tr_ready()
            self._last_screen_no = chosen
            self._active_rq_name = unique_rq_name
            self._reservation_open = True
            self._set_tr_state("SENDING")
            try:
                return self._call(
                    "CommRqData",
                    (unique_rq_name, ALLOWED_TR_CODE, prev_next_int, chosen),
                )
            except Exception:
                self._set_tr_state("BLOCKED")
                raise
            finally:
                self._reservation_open = False

        try:
            _record, ret = self._budget.commit_intent_and_call(
                _send,
                request_id=request_id,
                stock_code=stock,
                base_date=self._staged_inputs["기준일자"],
                adjust_flag=self._staged_inputs["수정주가구분"],
                screen_no=chosen,
                tr_code=ALLOWED_TR_CODE,
                call_class=call_class,
                prev_next=prev_next_int,
                parent_request_id=parent_request_id,
            )
        except Exception:
            if self._tr_state in ("RESERVED", "SENDING") and self._active_rq_name is None:
                self._set_tr_state("IDLE")
            elif self._tr_state == "RESERVED":
                self._set_tr_state("IDLE")
            raise
        ret_int = int(ret)
        if self._completed_during_send or self._tr_state in ("IDLE", "RESPONSE_PROCESSING"):
            self._completed_during_send = False
        elif self._tr_state == "BLOCKED":
            pass
        elif ret_int == 0:
            self._set_tr_state("WAITING_RESPONSE")
        elif ret_int < 0:
            self.fail_tr_request()
        else:
            self._set_tr_state("BLOCKED")
        return ret_int, chosen

    def enter_tr_response(self, tr_code: str, rq_name: str, screen_no: str) -> None:
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation(f"unexpected tr_code {tr_code!r}")
        if rq_name is None or str(rq_name).strip() == "":
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation("rq_name is required to enter response processing")
        if screen_no is None or str(screen_no).strip() == "":
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation("screen_no is required to enter response processing")
        name = str(rq_name)
        screen = str(screen_no)
        if name in self._discarded_rq_names:
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation("discarded rq_name cannot enter response processing")
        if self._tr_state not in ("SENDING", "WAITING_RESPONSE"):
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation(f"TR response is not expected (state={self._tr_state})")
        if not self._active_rq_name or name != self._active_rq_name:
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation("rq_name does not match the active request")
        if not self._last_screen_no or screen != self._last_screen_no:
            self._last_response_result = "RESPONSE_REJECTED"
            raise DailyGuardViolation("screen_no does not match the active request")
        self._reset_extraction_state()
        self._response_entered = True
        self._response_rq_name = name
        self._response_screen_no = screen
        self._active_tr_response = ALLOWED_TR_CODE
        self._set_tr_state("RESPONSE_PROCESSING")

    def exit_tr_response(self) -> None:
        self._active_tr_response = None

    def read_repeat_cnt(self, tr_code: str, rq_name: str) -> int:
        self._require_active_response(tr_code, rq_name)
        self._tracked_response_read = True
        try:
            raw = self._call("GetRepeatCnt", (tr_code, rq_name))
            cnt = int(raw)
        except Exception as exc:
            self._record_response_read(
                tr_code=tr_code,
                rq_name=rq_name,
                row_index=None,
                field_name="",
                read_success=False,
            )
            self._mark_extraction_failed(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self._tracked_response_read = False
        if cnt < 0 or cnt > MAX_REPEAT_CNT:
            self._record_response_read(
                tr_code=tr_code,
                rq_name=rq_name,
                row_index=None,
                field_name="",
                read_success=False,
            )
            self._mark_extraction_failed(f"repeat_cnt out of range: {cnt}")
            raise DailyGuardViolation(f"repeat_cnt out of range: {cnt}")
        self._repeat_cnt_read = True
        self._expected_row_count = cnt
        self._completed_row_count = 0
        self._successfully_read_fields.clear()
        self._completed_rows.clear()
        self._row_read_counts.clear()
        self._record_response_read(
            tr_code=tr_code,
            rq_name=rq_name,
            row_index=None,
            field_name="",
            read_success=True,
        )
        return cnt

    def read_comm_data(self, tr_code: str, rq_name: str, index: int, field_name: str) -> str:
        self._require_active_response(tr_code, rq_name)
        if not self._repeat_cnt_read or self._expected_row_count is None:
            raise DailyGuardViolation("GetCommData requires a successful GetRepeatCnt")
        row_index = int(index)
        field = str(field_name)
        if row_index < 0 or row_index >= int(self._expected_row_count):
            self._mark_extraction_failed(f"row index out of range: {row_index}")
            raise DailyGuardViolation(f"row index out of range: {row_index}")
        if field not in self._expected_fields:
            self._mark_extraction_failed(f"unexpected field {field}")
            raise DailyGuardViolation(f"unexpected field {field}")
        self._tracked_response_read = True
        try:
            raw = self._call("GetCommData", (tr_code, rq_name, row_index, field))
        except Exception as exc:
            self._record_response_read(
                tr_code=tr_code,
                rq_name=rq_name,
                row_index=row_index,
                field_name=field,
                read_success=False,
            )
            self._mark_extraction_failed(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self._tracked_response_read = False
        value = "" if raw is None else str(raw)
        key = (row_index, field)
        if key not in self._successfully_read_fields:
            self._successfully_read_fields.add(key)
            self._row_read_counts[row_index] = int(self._row_read_counts.get(row_index, 0)) + 1
            if self._row_read_counts[row_index] == len(self._expected_fields):
                self._completed_rows.add(row_index)
                self._completed_row_count = len(self._completed_rows)
        self._record_response_read(
            tr_code=tr_code,
            rq_name=rq_name,
            row_index=row_index,
            field_name=field,
            read_success=True,
        )
        return value

    def complete_tr_request(self) -> None:
        if self._tr_state == "BLOCKED" or self._extraction_failed:
            raise DailyGuardViolation("cannot complete a failed TR response")
        if self._tr_state != "RESPONSE_PROCESSING":
            raise DailyGuardViolation(f"cannot complete TR from {self._tr_state}")
        if not self._extraction_complete():
            raise DailyGuardViolation("TR completion refused: extraction incomplete")
        self._set_tr_state("COMPLETED")
        self._last_response_result = "RESPONSE_OK"
        self._callback_error = None
        self._completed_during_send = True
        self._active_rq_name = None
        self._active_tr_response = None
        self._reset_extraction_state()
        self._set_tr_state("IDLE")

    def process_tr_response(self, screen_no: str, rq_name: str, tr_code: str) -> Dict[str, Any]:
        self.enter_tr_response(tr_code, rq_name, screen_no)
        try:
            cnt = self.read_repeat_cnt(tr_code, rq_name)
            rows = []
            for index in range(cnt):
                row = {}
                for field_name in self._expected_fields:
                    row[field_name] = self.read_comm_data(tr_code, rq_name, index, field_name)
                rows.append(row)
            self.complete_tr_request()
            return {"repeat_cnt": cnt, "rows": rows, "result": "RESPONSE_OK"}
        except Exception as exc:
            if self._tr_state != "BLOCKED":
                self._mark_extraction_failed(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.exit_tr_response()

    def fail_response_processing(self, error: str = "") -> None:
        self._callback_error = str(error or "RESPONSE_PROCESSING_FAILED")
        self._last_response_result = "RESPONSE_PROCESSING_FAILED"
        self._active_tr_response = None
        self._set_tr_state("BLOCKED")

    def timeout_tr_request(self, rq_name: Optional[str] = None) -> None:
        name = str(rq_name or self._active_rq_name or "")
        if name:
            self._discarded_rq_names.add(name)
        if self._active_rq_name and name and name != self._active_rq_name:
            return
        if self._tr_state in ("IDLE", "TIMED_OUT") and self._active_rq_name is None:
            self._last_response_result = "RESPONSE_TIMEOUT"
            self._set_tr_state("IDLE")
            return
        self._set_tr_state("TIMED_OUT")
        self._last_response_result = "RESPONSE_TIMEOUT"
        if name:
            self._discarded_rq_names.add(name)
        self._active_rq_name = None
        self._active_tr_response = None
        self._set_tr_state("IDLE")

    def fail_tr_request(self) -> None:
        if self._tr_state == "BLOCKED":
            return
        if self._tr_state in ("IDLE", "FAILED"):
            self._active_rq_name = None
            self._set_tr_state("IDLE")
            return
        self._set_tr_state("FAILED")
        self._active_rq_name = None
        self._active_tr_response = None
        self._set_tr_state("IDLE")

    def shutdown(self) -> None:
        if self._tr_state == "BLOCKED":
            raise DailyGuardViolation("shutdown refused while gateway is BLOCKED")
        if self._tr_state in ("SENDING", "WAITING_RESPONSE", "RESPONSE_PROCESSING", "RESERVED"):
            raise DailyGuardViolation("shutdown refused while TR is in progress")
        if self._reservation_open or self._active_tr_response is not None:
            raise DailyGuardViolation("shutdown refused while TR is in progress")
        unbind = self._unbind_all
        if unbind is not None:
            unbind()
        self._active_rq_name = None
        self._staged_inputs.clear()
        self._closed = True
        release = self._release
        self._call = None
        self._bind = None
        self._unbind_all = None
        self._release = None
        if release is not None:
            release()


class DailyBarGuard:
    """Facade over OcxGateway. It does not receive or store the raw OCX."""

    def __init__(
        self,
        gateway: OcxGateway,
        budget: PersistentCallBudget,
        allowed_stock_codes: Iterable[str],
        **_unused: Any,
    ) -> None:
        del allowed_stock_codes
        self._gateway = gateway
        self._budget = budget
        self.blocked_attempts: list = []

    @property
    def state(self) -> str:
        return self._gateway.state

    def _block(self, method: str, reason: str) -> None:
        self.blocked_attempts.append({"method": method, "reason": reason})
        raise DailyGuardViolation(f"Guard blocked {method}: {reason}")

    def dynamic_call(self, signature: str, *args: Any) -> Any:
        method = _method_name_from_sig(str(signature))
        try:
            if _is_order_method(method):
                self._block(method, "order functions are forbidden on every path")
            if method == "CommRqData":
                self._block(method, "use comm_rq_opt10081() so the gateway reserves the budget")
            if method == "CommConnect":
                self._block(method, "use connect() only after the user confirms the mock server")
            return self._gateway.invoke(str(signature), tuple(args))
        except DailyGuardViolation as exc:
            self.blocked_attempts.append({"method": method, "reason": str(exc)})
            raise

    def confirm_user_selected_mock(self) -> None:
        self._gateway.confirm_user_selected_mock()

    def connect(self) -> None:
        self._gateway.connect()

    def mark_login_success(self) -> None:
        self._gateway.mark_login_success()

    def begin_server_type_check(self) -> None:
        self._gateway.begin_server_type_check()

    def confirm_mock_server(self) -> str:
        return self._gateway.confirm_mock_server()

    def allow_tr(self) -> None:
        self._gateway.allow_tr()

    def arm_mock_session(self) -> None:
        self._gateway.arm_mock_session()

    def set_input_value(self, key: str, value: str) -> None:
        self._gateway.set_input_value(key, value)

    def allocate_screen_no(self) -> str:
        return self._gateway.allocate_screen_no()

    def comm_rq_opt10081(self, **kwargs: Any) -> tuple:
        return self._gateway.issue_opt10081(**kwargs)

    def process_tr_response(self, screen_no: str, rq_name: str, tr_code: str) -> Dict[str, Any]:
        return self._gateway.process_tr_response(screen_no, rq_name, tr_code)

    def _enter_tr_response(self, tr_code: str, rq_name: str, screen_no: str) -> None:
        self._gateway.enter_tr_response(tr_code, rq_name, screen_no)

    def _exit_tr_response(self) -> None:
        self._gateway.exit_tr_response()

    def _complete_tr_request(self) -> None:
        self._gateway.complete_tr_request()

    def timeout_tr_request(self, rq_name: Optional[str] = None) -> None:
        self._gateway.timeout_tr_request(rq_name)

    def fail_tr_request(self) -> None:
        self._gateway.fail_tr_request()

    def fail_response_processing(self, error: str = "") -> None:
        self._gateway.fail_response_processing(error)

    @property
    def tr_state(self) -> str:
        return self._gateway.tr_state

    @property
    def last_response_result(self) -> Optional[str]:
        return self._gateway.last_response_result

    @property
    def callback_error(self) -> Optional[str]:
        return self._gateway.callback_error

    def get_repeat_cnt(self, tr_code: str, rq_name: str) -> int:
        return int(self._gateway.read_repeat_cnt(tr_code, rq_name))

    def get_comm_data(self, tr_code: str, rq_name: str, index: int, field_name: str) -> str:
        return self._gateway.read_comm_data(tr_code, rq_name, index, field_name)

    def bind_events(self, on_tr: Any, on_msg: Any) -> None:
        self._gateway.bind_signal("OnReceiveTrData", on_tr)
        self._gateway.bind_signal("OnReceiveMsg", on_msg)

    def set_process_scanner(self, scanner: Any) -> None:
        self._gateway._process_scanner = scanner

    def shutdown(self) -> None:
        self._gateway.shutdown()


def build_gateway(
    raw: Any,
    budget: PersistentCallBudget,
    allowed_stock_codes: Iterable[str],
    **kwargs: Any,
) -> OcxGateway:
    """Seal the widget inside the gateway and return only the restricted interface."""
    return OcxGateway(raw, budget, allowed_stock_codes, **kwargs)
