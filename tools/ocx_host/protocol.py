"""Strict JSON IPC schema for the Fake OCX Host.

The protocol has no generic method name and no dynamicCall signature field.
Unknown commands, order APIs, and arbitrary TR names are rejected.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, Optional, Set

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 256 * 1024
MAX_ID_LEN = 64
MAX_NONCE_LEN = 128
MAX_FIELD_LEN = 256
MAX_ROWS = 900

ALLOWED_COMMANDS = frozenset(
    {
        "HOST_HELLO",
        "HOST_STATUS",
        "MOCK_CONNECT",
        "MOCK_SERVER_CHECK",
        "SET_INPUT",
        "OPT10081_REQUEST",
        "TR_RESPONSE",
        "CANCEL_PENDING",
        "SHUTDOWN_REQUEST",
    }
)

FORBIDDEN_COMMANDS = frozenset(
    {
        "SendOrder",
        "SendOrderFO",
        "SendOrderCredit",
        "CommTerminate",
        "CommConnect",
        "CommRqData",
        "dynamicCall",
        "DYNAMIC_CALL",
        "SetRealReg",
        "SetRealRemove",
        "SendCondition",
        "CommKwRqData",
        "GetCommData",
        "GetRepeatCnt",
        "ACCOUNT_QUERY",
        "OPT10075",
        "opt10075",
    }
)

FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "method",
        "signature",
        "dynamicCall",
        "dynamic_call",
        "account",
        "account_no",
        "acc_no",
        "account_number",
    }
)

ALLOWED_TR_CODE = "opt10081"
ALLOWED_RQ_PREFIX = "주식일봉차트조회_"
ALLOWED_INPUT_KEYS = frozenset({"종목코드", "기준일자", "수정주가구분"})
ALLOWED_ADJUST_FLAGS = frozenset({"0", "1"})
SCREEN_NO_START = 7101
SCREEN_NO_END = 7150
KOA_OUTPUT_FIELDS = (
    "종목코드",
    "현재가",
    "거래량",
    "거래대금",
    "일자",
    "시가",
    "고가",
    "저가",
    "수정주가구분",
    "수정비율",
    "대업종구분",
    "소업종구분",
    "종목정보",
    "수정주가이벤트",
    "전일종가",
)

_STOCK_RE = re.compile(r"^\d{6}$")
_DATE_RE = re.compile(r"^\d{8}$")
_SCREEN_RE = re.compile(r"^[0-9]{4}$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{16,128}$")

REQUIRED_ENVELOPE = (
    "protocol_version",
    "command",
    "command_id",
    "request_id",
    "session_id",
    "sequence",
    "nonce",
    "payload",
)

COMMAND_PAYLOAD_FIELDS = {
    "HOST_HELLO": ("role",),
    "HOST_STATUS": (),
    "MOCK_CONNECT": ("user_confirmed_mock",),
    "MOCK_SERVER_CHECK": (),
    "SET_INPUT": ("key", "value"),
    "OPT10081_REQUEST": (
        "stock_code",
        "base_date",
        "adjust_flag",
        "rq_name",
        "screen_no",
        "tr_code",
        "prev_next",
        "reservation_id",
    ),
    "TR_RESPONSE": ("rq_name", "screen_no", "tr_code", "result"),
    "CANCEL_PENDING": (),
    "SHUTDOWN_REQUEST": (),
}


class ProtocolError(ValueError):
    """Raised when an IPC message fails schema or policy checks."""


def encode_message(message: Dict[str, Any]) -> bytes:
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message exceeds maximum length")
    return raw


def decode_message(raw: bytes) -> Dict[str, Any]:
    if not isinstance(raw, (bytes, bytearray)):
        raise ProtocolError("message must be bytes")
    if len(raw) == 0 or len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message length is invalid")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ProtocolError(f"message is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ProtocolError("message must be a JSON object")
    return data


def _require_str(value: Any, name: str, *, max_len: int, pattern: Optional[re.Pattern] = None) -> str:
    if not isinstance(value, str):
        raise ProtocolError(f"{name} must be a string")
    if not value or len(value) > max_len:
        raise ProtocolError(f"{name} length is invalid")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise ProtocolError(f"{name} format is invalid")
    return value


def validate_envelope(message: Dict[str, Any]) -> Dict[str, Any]:
    missing = [key for key in REQUIRED_ENVELOPE if key not in message]
    if missing:
        raise ProtocolError("missing fields: " + ",".join(missing))
    extra = [key for key in message.keys() if key not in REQUIRED_ENVELOPE and key not in ("ok", "error", "host_state")]
    if extra:
        raise ProtocolError("unexpected envelope fields: " + ",".join(sorted(extra)))
    version = message.get("protocol_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise ProtocolError("protocol_version is invalid")
    command = message.get("command")
    if not isinstance(command, str) or not command or len(command) > MAX_FIELD_LEN:
        raise ProtocolError("command is invalid")
    if command in FORBIDDEN_COMMANDS or command not in ALLOWED_COMMANDS:
        raise ProtocolError(f"command is forbidden: {command}")
    _require_str(message.get("command_id"), "command_id", max_len=MAX_ID_LEN, pattern=_ID_RE)
    _require_str(message.get("request_id"), "request_id", max_len=MAX_ID_LEN, pattern=_ID_RE)
    _require_str(message.get("session_id"), "session_id", max_len=MAX_ID_LEN, pattern=_ID_RE)
    sequence = message.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise ProtocolError("sequence must be a positive integer")
    _require_str(message.get("nonce"), "nonce", max_len=MAX_NONCE_LEN, pattern=_NONCE_RE)
    payload = message.get("payload")
    if not isinstance(payload, dict):
        raise ProtocolError("payload must be an object")
    for key in payload.keys():
        if not isinstance(key, str) or len(key) > MAX_FIELD_LEN:
            raise ProtocolError("payload key is invalid")
        if key in FORBIDDEN_PAYLOAD_KEYS:
            raise ProtocolError(f"payload field is forbidden: {key}")
    return message


def validate_command_payload(
    command: str,
    payload: Dict[str, Any],
    *,
    allowed_stock_codes: Iterable[str],
) -> None:
    required = COMMAND_PAYLOAD_FIELDS[command]
    missing = [key for key in required if key not in payload]
    if missing:
        raise ProtocolError("missing payload fields: " + ",".join(missing))
    allowed_codes: Set[str] = {str(code) for code in allowed_stock_codes}

    if command == "HOST_HELLO":
        role = payload.get("role")
        if role != "parent":
            raise ProtocolError("HOST_HELLO role must be parent")
        return
    if command in ("HOST_STATUS", "MOCK_SERVER_CHECK", "CANCEL_PENDING", "SHUTDOWN_REQUEST"):
        return
    if command == "MOCK_CONNECT":
        if payload.get("user_confirmed_mock") is not True:
            raise ProtocolError("MOCK_CONNECT requires user_confirmed_mock=true")
        return
    if command == "SET_INPUT":
        key = payload.get("key")
        value = payload.get("value")
        if key not in ALLOWED_INPUT_KEYS:
            raise ProtocolError(f"disallowed input key: {key}")
        if not isinstance(value, str) or not value or len(value) > MAX_FIELD_LEN:
            raise ProtocolError("SET_INPUT value is invalid")
        if key == "종목코드":
            if _STOCK_RE.fullmatch(value) is None or value not in allowed_codes:
                raise ProtocolError(f"stock_code not in allowed list: {value}")
        elif key == "기준일자":
            if _DATE_RE.fullmatch(value) is None:
                raise ProtocolError("invalid base_date format")
        elif key == "수정주가구분" and value not in ALLOWED_ADJUST_FLAGS:
            raise ProtocolError("invalid adjust_flag")
        return
    if command == "OPT10081_REQUEST":
        stock = payload.get("stock_code")
        if not isinstance(stock, str) or _STOCK_RE.fullmatch(stock) is None or stock not in allowed_codes:
            raise ProtocolError(f"stock_code not in allowed list: {stock}")
        base_date = payload.get("base_date")
        if not isinstance(base_date, str) or _DATE_RE.fullmatch(base_date) is None:
            raise ProtocolError("invalid base_date format")
        if payload.get("adjust_flag") not in ALLOWED_ADJUST_FLAGS:
            raise ProtocolError("invalid adjust_flag")
        rq_name = payload.get("rq_name")
        if not isinstance(rq_name, str) or not rq_name.startswith(ALLOWED_RQ_PREFIX) or len(rq_name) > MAX_ID_LEN:
            raise ProtocolError("rq_name is invalid")
        screen = payload.get("screen_no")
        if not isinstance(screen, str) or _SCREEN_RE.fullmatch(screen) is None:
            raise ProtocolError("screen_no is invalid")
        screen_num = int(screen)
        if screen_num < SCREEN_NO_START or screen_num > SCREEN_NO_END:
            raise ProtocolError("screen_no outside allowed range")
        if str(payload.get("tr_code") or "").lower() != ALLOWED_TR_CODE:
            raise ProtocolError("only opt10081 is permitted")
        prev_next = payload.get("prev_next")
        if not isinstance(prev_next, int) or isinstance(prev_next, bool) or prev_next not in (0, 2):
            raise ProtocolError("prev_next is invalid")
        reservation_id = payload.get("reservation_id")
        if not isinstance(reservation_id, str) or not reservation_id:
            raise ProtocolError("budget reservation is required")
        return
    if command == "TR_RESPONSE":
        validate_tr_response_payload(payload)
        return
    raise ProtocolError(f"unhandled command: {command}")


def validate_tr_response_payload(payload: Dict[str, Any]) -> None:
    if str(payload.get("tr_code") or "").lower() != ALLOWED_TR_CODE:
        raise ProtocolError("TR_RESPONSE tr_code is invalid")
    if not isinstance(payload.get("rq_name"), str) or not payload.get("rq_name"):
        raise ProtocolError("TR_RESPONSE rq_name is invalid")
    screen = payload.get("screen_no")
    if not isinstance(screen, str) or _SCREEN_RE.fullmatch(screen) is None:
        raise ProtocolError("TR_RESPONSE screen_no is invalid")
    result = payload.get("result")
    if result not in ("OK", "EMPTY", "ERROR"):
        raise ProtocolError("TR_RESPONSE result is invalid")
    repeat_cnt = payload.get("repeat_cnt")
    if not isinstance(repeat_cnt, int) or isinstance(repeat_cnt, bool):
        raise ProtocolError("TR_RESPONSE repeat_cnt must be an integer")
    if repeat_cnt < 0:
        raise ProtocolError("TR_RESPONSE repeat_cnt is negative")
    if repeat_cnt > MAX_ROWS:
        raise ProtocolError("TR_RESPONSE repeat_cnt exceeds limit")
    rows = payload.get("rows", [])
    if rows is None:
        rows = []
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ProtocolError("TR_RESPONSE rows are invalid")
    if result == "OK" and len(rows) != repeat_cnt:
        raise ProtocolError("TR_RESPONSE repeat_cnt does not match rows")
    if result in ("EMPTY", "ERROR") and (repeat_cnt != 0 or len(rows) != 0):
        raise ProtocolError("TR_RESPONSE empty or error payload is inconsistent")
    for row in rows:
        if not isinstance(row, dict):
            raise ProtocolError("TR_RESPONSE row is invalid")


def validate_request(
    message: Dict[str, Any],
    *,
    allowed_stock_codes: Iterable[str],
    expected_session_id: Optional[str] = None,
    expected_nonce: Optional[str] = None,
    last_sequence: int = 0,
    seen_command_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    validate_envelope(message)
    if expected_session_id is not None and message["session_id"] != expected_session_id:
        raise ProtocolError("session_id does not match")
    if expected_nonce is not None and message["nonce"] != expected_nonce:
        raise ProtocolError("nonce does not match")
    if int(message["sequence"]) <= int(last_sequence):
        raise ProtocolError("sequence is stale")
    command_id = str(message["command_id"])
    if seen_command_ids is not None and command_id in seen_command_ids:
        raise ProtocolError("command_id is duplicated")
    validate_command_payload(
        str(message["command"]),
        message["payload"],
        allowed_stock_codes=allowed_stock_codes,
    )
    if message["command"] == "OPT10081_REQUEST":
        if message["payload"]["reservation_id"] != message["request_id"]:
            raise ProtocolError("reservation_id must match request_id")
    return message
