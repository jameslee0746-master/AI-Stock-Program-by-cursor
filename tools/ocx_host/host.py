"""Fake OCX Host process. Owns no real OCX object in this stage.

CANCEL_PENDING is handled only when the Fake Host is idle on the pipe.
OPT10081_REQUEST is processed synchronously, so a live pending TR cannot
receive CANCEL_PENDING on the same Named Pipe. In-process cancel checks
are not IPC realtime cancel. Asynchronous cancel is a later design stage.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .ipc import IpcError, listen_pipe, recv_message, send_message
from .protocol import (
    KOA_OUTPUT_FIELDS,
    MAX_ROWS,
    ProtocolError,
    validate_request,
)

HOST_STATES = (
    "STARTING",
    "LISTENING",
    "SESSION_OPEN",
    "MOCK_CONNECTED",
    "MOCK_CONFIRMED",
    "TR_PENDING",
    "BLOCKED",
    "STOPPED",
)

CANCEL_POLICY = "matching_request_id_once"
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_NOT_FOUND = 1168
ERROR_SHARING_VIOLATION = 32
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_ALWAYS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = 0xFFFFFFFF


class HostLockError(RuntimeError):
    """Raised when the host lock cannot be acquired safely."""


def inspect_process(pid: int) -> Dict[str, Any]:
    """Return ALIVE, DEAD, ACCESS_DENIED, or UNKNOWN. Never treat UNKNOWN as dead."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return {"status": "INVALID", "creation_time": None}
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return {"status": "DEAD", "creation_time": None}
        except PermissionError:
            return {"status": "ACCESS_DENIED", "creation_time": None}
        except OSError:
            return {"status": "UNKNOWN", "creation_time": None}
        return {"status": "ALIVE", "creation_time": None}
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        err = int(kernel32.GetLastError() or 0)
        if err == ERROR_ACCESS_DENIED:
            return {"status": "ACCESS_DENIED", "creation_time": None, "error": err}
        if err in (ERROR_INVALID_PARAMETER, ERROR_NOT_FOUND):
            return {"status": "DEAD", "creation_time": None, "error": err}
        return {"status": "UNKNOWN", "creation_time": None, "error": err}
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return {"status": "UNKNOWN", "creation_time": None}
        if int(code.value) != STILL_ACTIVE:
            return {"status": "DEAD", "creation_time": None}
        created = _process_creation_time(handle)
        if created is None:
            return {"status": "UNKNOWN", "creation_time": None}
        return {"status": "ALIVE", "creation_time": created}
    finally:
        kernel32.CloseHandle(handle)


def _process_creation_time(handle: Any) -> Optional[int]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    creation = wintypes.FILETIME()
    exit_time = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    ok = kernel32.GetProcessTimes(
        handle,
        ctypes.byref(creation),
        ctypes.byref(exit_time),
        ctypes.byref(kernel),
        ctypes.byref(user),
    )
    if not ok:
        return None
    return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)


def current_process_creation_time() -> Optional[int]:
    info = inspect_process(os.getpid())
    if info.get("status") != "ALIVE":
        return None
    value = info.get("creation_time")
    return int(value) if value is not None else None


class HostLock:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: Optional[int] = None
        self._guard_handle = None
        self._guard_fd: Optional[int] = None
        self.instance_id = uuid.uuid4().hex
        self.pid = os.getpid()
        self.creation_time = current_process_creation_time()

    def _guard_path(self) -> Path:
        return self.path.with_name(self.path.name + ".guard")

    def _acquire_exclusion(self) -> None:
        guard = self._guard_path()
        guard.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            self._acquire_windows_guard(guard)
            return
        try:
            self._guard_fd = os.open(str(guard), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError as exc:
            raise HostLockError("duplicate host execution is blocked") from exc

    def _acquire_windows_guard(self, guard: Path) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.GetLastError.restype = wintypes.DWORD
        handle = kernel32.CreateFileW(
            str(guard),
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_ALWAYS,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle is None or int(handle) in (-1, INVALID_HANDLE_VALUE):
            err = int(kernel32.GetLastError() or 0)
            if err == ERROR_SHARING_VIOLATION:
                raise HostLockError("duplicate host execution is blocked")
            raise HostLockError("LOCK_BLOCKED: host guard cannot be opened")
        self._guard_handle = handle

    def _release_exclusion(self) -> None:
        if os.name == "nt":
            if self._guard_handle is None:
                return
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(self._guard_handle)
            self._guard_handle = None
            return
        if self._guard_fd is not None:
            try:
                os.close(self._guard_fd)
            except OSError:
                pass
            self._guard_fd = None
            guard = self._guard_path()
            try:
                if guard.exists():
                    guard.unlink()
            except OSError:
                pass

    def _read_lock(self) -> Dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except Exception as exc:
            raise HostLockError("LOCK_BLOCKED: lock file cannot be read") from exc
        try:
            data = json.loads(raw)
        except Exception as exc:
            raise HostLockError("LOCK_BLOCKED: lock file JSON is corrupt") from exc
        if not isinstance(data, dict):
            raise HostLockError("LOCK_BLOCKED: lock file JSON is corrupt")
        if "pid" not in data:
            raise HostLockError("LOCK_BLOCKED: lock pid is missing")
        pid = data.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise HostLockError("LOCK_BLOCKED: lock pid is invalid")
        return data

    def _classify_existing(self, data: Dict[str, Any]) -> str:
        pid = int(data["pid"])
        info = inspect_process(pid)
        status = str(info.get("status") or "UNKNOWN")
        if status in ("ACCESS_DENIED", "UNKNOWN", "INVALID"):
            raise HostLockError(f"LOCK_BLOCKED: process inspection {status}")
        recorded_ctime = data.get("creation_time")
        if status == "ALIVE":
            live_ctime = info.get("creation_time")
            if recorded_ctime is None or live_ctime is None:
                raise HostLockError("LOCK_BLOCKED: process creation time is unknown")
            if int(live_ctime) == int(recorded_ctime):
                raise HostLockError("duplicate host execution is blocked")
            return "STALE_PID_REUSED"
        if status == "DEAD":
            return "STALE_DEAD"
        raise HostLockError("LOCK_BLOCKED: process inspection UNKNOWN")

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.creation_time is None and os.name == "nt":
            raise HostLockError("LOCK_BLOCKED: current process creation time is unknown")
        self._acquire_exclusion()
        try:
            self._acquire_locked()
        except Exception:
            self._release_exclusion()
            raise

    def _acquire_locked(self) -> None:
        if self.path.exists():
            data = self._read_lock()
            decision = self._classify_existing(data)
            if decision not in ("STALE_DEAD", "STALE_PID_REUSED"):
                raise HostLockError("LOCK_BLOCKED: existing lock cannot be replaced")
            try:
                current = self._read_lock()
            except HostLockError:
                raise
            if current.get("host_instance_id") != data.get("host_instance_id") or current.get("pid") != data.get("pid"):
                raise HostLockError("LOCK_BLOCKED: lock changed during stale check")
            try:
                self.path.unlink()
            except OSError as exc:
                raise HostLockError("LOCK_BLOCKED: stale lock could not be removed") from exc
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            self._fd = os.open(str(self.path), flags)
        except FileExistsError as exc:
            raise HostLockError("duplicate host execution is blocked") from exc
        payload = {
            "pid": self.pid,
            "creation_time": self.creation_time,
            "host_instance_id": self.instance_id,
        }
        os.write(self._fd, json.dumps(payload, separators=(",", ":")).encode("utf-8"))

    def release(self) -> None:
        owned_exclusion = self._guard_handle is not None or self._guard_fd is not None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict) and data.get("host_instance_id") == self.instance_id and data.get("pid") == self.pid:
                try:
                    self.path.unlink()
                except OSError:
                    pass
        if owned_exclusion:
            self._release_exclusion()


class FakeOcxHost:
    """In-process Fake Host logic. The process entrypoint wraps this over IPC."""

    def __init__(
        self,
        *,
        allowed_stock_codes: List[str],
        delay_sec: float = 0.0,
        tamper: str = "",
        unclear_response: bool = False,
    ) -> None:
        codes = [str(code).strip() for code in allowed_stock_codes]
        if not codes:
            raise ProtocolError("allowed_stock_codes is required")
        self.allowed_stock_codes = codes
        self.delay_sec = float(delay_sec)
        self.tamper = str(tamper or "")
        self.unclear_response = bool(unclear_response)
        self.state = "STARTING"
        self.session_id: Optional[str] = None
        self.nonce: Optional[str] = None
        self.last_sequence = 0
        self.seen_command_ids: Set[str] = set()
        self.inputs: Dict[str, str] = {}
        self.pending_request_id: Optional[str] = None
        self.real_ocx_created = False
        self.kiwoom_api_calls = 0
        self.cancel_count = 0

    def handle(self, message: Dict[str, Any]) -> Dict[str, Any]:
        if self.state == "BLOCKED":
            raise ProtocolError("host is BLOCKED")
        hello = message.get("command") == "HOST_HELLO" and self.session_id is None
        validate_request(
            message,
            allowed_stock_codes=self.allowed_stock_codes,
            expected_session_id=None if hello else self.session_id,
            expected_nonce=None if hello else self.nonce,
            last_sequence=self.last_sequence,
            seen_command_ids=self.seen_command_ids,
        )
        command = str(message["command"])
        self.seen_command_ids.add(str(message["command_id"]))
        self.last_sequence = int(message["sequence"])
        if command == "HOST_HELLO":
            return self._hello(message)
        if self.session_id is None:
            raise ProtocolError("HOST_HELLO is required first")
        if command == "HOST_STATUS":
            return self._reply(message, {"host_pid": os.getpid(), "state": self.state, "fake": True})
        if command == "MOCK_CONNECT":
            if self.state not in ("SESSION_OPEN",):
                raise ProtocolError(f"MOCK_CONNECT refused in {self.state}")
            self.state = "MOCK_CONNECTED"
            return self._reply(message, {"connected": True, "fake": True})
        if command == "MOCK_SERVER_CHECK":
            if self.state != "MOCK_CONNECTED":
                raise ProtocolError(f"MOCK_SERVER_CHECK refused in {self.state}")
            self.state = "MOCK_CONFIRMED"
            return self._reply(message, {"server_gubun": "1", "fake": True})
        if command == "SET_INPUT":
            if self.state not in ("MOCK_CONFIRMED",):
                raise ProtocolError(f"SET_INPUT refused in {self.state}")
            self.inputs[str(message["payload"]["key"])] = str(message["payload"]["value"])
            return self._reply(message, {"stored": True})
        if command == "OPT10081_REQUEST":
            return self._opt10081(message)
        if command == "CANCEL_PENDING":
            return self._cancel_pending(message)
        if command == "SHUTDOWN_REQUEST":
            if self.state == "TR_PENDING" or self.pending_request_id is not None:
                raise ProtocolError("shutdown refused while TR is pending")
            self.state = "STOPPED"
            return self._reply(message, {"stopped": True})
        if command == "TR_RESPONSE":
            raise ProtocolError("TR_RESPONSE is a host reply, not a parent command")
        raise ProtocolError(f"command is forbidden: {command}")

    def _cancel_pending(self, message: Dict[str, Any]) -> Dict[str, Any]:
        request_id = str(message["request_id"])
        if self.pending_request_id is None:
            raise ProtocolError("CANCEL_PENDING refused: no pending request")
        if request_id != self.pending_request_id:
            raise ProtocolError("cancel request_id mismatch")
        cancelled_id = self.pending_request_id
        self.pending_request_id = None
        if self.state == "TR_PENDING":
            self.state = "MOCK_CONFIRMED"
        self.cancel_count += 1
        return self._reply(
            message,
            {
                "cancelled": True,
                "request_id": cancelled_id,
                "policy": CANCEL_POLICY,
            },
        )

    def _hello(self, message: Dict[str, Any]) -> Dict[str, Any]:
        if self.session_id is not None:
            raise ProtocolError("session already established")
        self.session_id = str(message["session_id"])
        self.nonce = str(message["nonce"])
        self.state = "SESSION_OPEN"
        return self._reply(message, {"hello": True, "host_pid": os.getpid(), "fake": True})

    def _opt10081(self, message: Dict[str, Any]) -> Dict[str, Any]:
        if self.state != "MOCK_CONFIRMED":
            raise ProtocolError(f"OPT10081_REQUEST refused in {self.state}")
        if self.pending_request_id is not None:
            raise ProtocolError("pending TR already exists")
        payload = message["payload"]
        for key in ("종목코드", "기준일자", "수정주가구분"):
            if key not in self.inputs:
                raise ProtocolError(f"missing staged input {key}")
        if payload["stock_code"] != self.inputs["종목코드"]:
            raise ProtocolError("stock_code does not match staged input")
        if payload["base_date"] != self.inputs["기준일자"]:
            raise ProtocolError("base_date does not match staged input")
        if payload["adjust_flag"] != self.inputs["수정주가구분"]:
            raise ProtocolError("adjust_flag does not match staged input")
        self.pending_request_id = str(message["request_id"])
        self.state = "TR_PENDING"
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        row = {field: "" for field in KOA_OUTPUT_FIELDS}
        row.update(
            {
                "종목코드": payload["stock_code"],
                "현재가": "70500",
                "거래량": "12345678",
                "거래대금": "870000000000",
                "일자": payload["base_date"],
                "시가": "70000",
                "고가": "71000",
                "저가": "69500",
                "수정주가구분": "0",
                "전일종가": "70000",
            }
        )
        result = "OK"
        repeat_cnt: Any = 1
        rows: List[Dict[str, str]] = [row]
        if self.tamper == "result_error":
            result = "ERROR"
            repeat_cnt = 0
            rows = []
        elif self.tamper == "result_empty":
            result = "EMPTY"
            repeat_cnt = 0
            rows = []
        elif self.tamper == "result_invalid":
            result = "WEIRD"
        elif self.tamper == "repeat_neg":
            repeat_cnt = -1
        elif self.tamper == "repeat_mismatch":
            repeat_cnt = 2
            rows = [row]
        elif self.tamper == "repeat_over":
            repeat_cnt = MAX_ROWS + 1
            rows = []
        response = {
            "protocol_version": message["protocol_version"],
            "command": "TR_RESPONSE",
            "command_id": message["command_id"],
            "request_id": message["request_id"],
            "session_id": message["session_id"],
            "sequence": message["sequence"],
            "nonce": message["nonce"],
            "ok": True,
            "host_state": "MOCK_CONFIRMED",
            "payload": {
                "rq_name": payload["rq_name"],
                "screen_no": payload["screen_no"],
                "tr_code": "opt10081",
                "result": result,
                "repeat_cnt": repeat_cnt,
                "rows": rows,
                "trading_value_raw": row["거래대금"],
                "trading_value_unit_status": "PROVISIONAL",
                "error": "FAKE_HOST_ERROR" if result == "ERROR" else "",
            },
        }
        if self.tamper == "request_id":
            response["request_id"] = "tampered-request"
        elif self.tamper == "rq_name":
            response["payload"]["rq_name"] = "주식일봉차트조회_ffffffff"
        elif self.tamper == "command_id":
            response["command_id"] = "tampered-command"
        elif self.tamper == "sequence":
            response["sequence"] = int(message["sequence"]) + 9
        elif self.tamper == "session_id":
            response["session_id"] = "sess-tampered-session"
        elif self.tamper == "screen_no":
            response["payload"]["screen_no"] = "7199"
        elif self.tamper == "tr_code":
            response["payload"]["tr_code"] = "opt10075"
        elif self.tamper == "command":
            response["command"] = "HOST_STATUS"
        elif self.tamper == "ok_false":
            response["ok"] = False
        elif self.tamper == "ok_missing":
            response.pop("ok", None)
        elif self.tamper == "ok_string":
            response["ok"] = "True"
        elif self.tamper == "ok_int":
            response["ok"] = 1
        self.pending_request_id = None
        self.state = "MOCK_CONFIRMED"
        return response

    def _reply(self, message: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "protocol_version": message["protocol_version"],
            "command": message["command"],
            "command_id": message["command_id"],
            "request_id": message["request_id"],
            "session_id": message["session_id"],
            "sequence": message["sequence"],
            "nonce": message["nonce"],
            "ok": True,
            "host_state": self.state,
            "payload": payload,
        }


def serve_fake_host(
    *,
    pipe_address: str,
    authkey: bytes,
    lock_file: Path,
    allowed_stock_codes: List[str],
    delay_sec: float = 0.0,
    tamper: str = "",
    unclear_response: bool = False,
    ready_file: Optional[Path] = None,
) -> int:
    lock = HostLock(lock_file)
    lock.acquire()
    host = FakeOcxHost(
        allowed_stock_codes=allowed_stock_codes,
        delay_sec=delay_sec,
        tamper=tamper,
        unclear_response=unclear_response,
    )
    listener = listen_pipe(pipe_address, authkey)
    host.state = "LISTENING"
    if ready_file is not None:
        Path(ready_file).write_text(str(os.getpid()), encoding="utf-8")
    conn = None
    try:
        conn = listener.accept()
        while host.state != "STOPPED":
            try:
                raw_msg = recv_message(conn, timeout_sec=30.0)
            except IpcError:
                if host.state == "TR_PENDING":
                    host.state = "BLOCKED"
                break
            try:
                if host.unclear_response and raw_msg.get("command") == "OPT10081_REQUEST":
                    conn.send_bytes(b"{not-json")
                    host.state = "BLOCKED"
                    break
                reply = host.handle(raw_msg)
                send_message(conn, reply)
                if raw_msg.get("command") == "SHUTDOWN_REQUEST" and reply.get("ok") is True:
                    break
            except ProtocolError as exc:
                err = {
                    "protocol_version": raw_msg.get("protocol_version", 1),
                    "command": raw_msg.get("command") if raw_msg.get("command") in (
                        "HOST_HELLO",
                        "HOST_STATUS",
                        "MOCK_CONNECT",
                        "MOCK_SERVER_CHECK",
                        "SET_INPUT",
                        "OPT10081_REQUEST",
                        "TR_RESPONSE",
                        "CANCEL_PENDING",
                        "SHUTDOWN_REQUEST",
                    ) else "HOST_STATUS",
                    "command_id": raw_msg.get("command_id") or "invalid-command",
                    "request_id": raw_msg.get("request_id") or "invalid-request",
                    "session_id": raw_msg.get("session_id") or (host.session_id or "invalid-session"),
                    "sequence": raw_msg.get("sequence") if isinstance(raw_msg.get("sequence"), int) else 1,
                    "nonce": raw_msg.get("nonce") or (host.nonce or "invalid-nonce-value"),
                    "ok": False,
                    "error": str(exc),
                    "host_state": host.state,
                    "payload": {
                        "cancelled": False,
                        "request_id": raw_msg.get("request_id") or "",
                    },
                }
                try:
                    send_message(conn, err)
                except IpcError:
                    break
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        try:
            listener.close()
        except Exception:
            pass
        lock.release()
        host.state = "STOPPED"


def read_authkey_from_stdin() -> bytes:
    line = sys.stdin.buffer.readline()
    key = line.strip()
    if len(key) < 16:
        raise RuntimeError("authkey is missing")
    return key
