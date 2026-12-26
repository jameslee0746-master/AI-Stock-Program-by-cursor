"""Parent-side Fake Host launcher and restricted IPC client.

The parent process never imports the OCX vault and never holds an OCX object.
Budget reservation and TR_INTENT fsync happen before OPT10081_REQUEST is sent.

This parent has no cancel_pending API. Fake Host handles OPT10081_REQUEST
synchronously, so CANCEL_PENDING cannot run on the same Named Pipe while a
TR is in flight. In-process cancel checks are not IPC realtime cancel.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.daily_collector.call_budget import (
    PersistentCallBudget,
    QuietHoldError,
    RateLimitExceededError,
)

from .ipc import IpcError, connect_pipe, recv_message, send_message
from .protocol import (
    ALLOWED_RQ_PREFIX,
    PROTOCOL_VERSION,
    ProtocolError,
    validate_command_payload,
    validate_envelope,
    validate_tr_response_payload,
)

PYTHON_EXE = sys.executable
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class HostLaunchError(RuntimeError):
    """Raised when the Fake Host process cannot be started or reached."""


class IpcBlockedError(RuntimeError):
    """Raised when IPC uncertainty forces the parent into BLOCKED."""


def make_rq_name(request_id: str) -> str:
    digest = hashlib.sha256(str(request_id).encode("utf-8")).hexdigest()[:8]
    return ALLOWED_RQ_PREFIX + digest


class FakeHostParent:
    def __init__(
        self,
        *,
        budget: PersistentCallBudget,
        allowed_stock_codes: List[str],
        work_dir: Path,
        timeout_sec: float = 2.0,
        python_exe: str = PYTHON_EXE,
    ) -> None:
        self.budget = budget
        self.allowed_stock_codes = [str(code) for code in allowed_stock_codes]
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.timeout_sec = float(timeout_sec)
        self.python_exe = python_exe
        self.state = "DISCONNECTED"
        self.session_id = "sess-" + uuid.uuid4().hex[:16]
        self.nonce = secrets.token_hex(16)
        self.sequence = 0
        self.pipe_address = ""
        self.authkey = b""
        self.proc: Optional[subprocess.Popen] = None
        self.conn = None
        self.host_pid: Optional[int] = None
        self.pending_request_id: Optional[str] = None
        self.pending_tr: Optional[Dict[str, Any]] = None
        self._reserved_intent = None
        self._reservation_sent = False
        self.last_error = ""
        self.manual_recovery_required = False
        self.host_shutdown_confirmed = False
        self.audit_log_path = self.work_dir / "ipc_audit.jsonl"
        self._lock_file = self.work_dir / "host.lock"
        self._ready_file = self.work_dir / "host.ready"

    def start_host(
        self,
        *,
        delay_sec: float = 0.0,
        tamper: str = "",
        unclear_response: bool = False,
        fail_start: bool = False,
    ) -> int:
        self._refuse_unsafe_host_attach("start_host")
        token = uuid.uuid4().hex[:12]
        self.pipe_address = "\\\\.\\pipe\\cursorai_ocx_host_" + token
        self.authkey = secrets.token_hex(24).encode("ascii")
        if self._ready_file.exists():
            self._ready_file.unlink()
        cmd = [
            self.python_exe,
            "-X",
            "utf8",
            "-m",
            "tools.ocx_host",
            "--fake",
            "--pipe",
            self.pipe_address,
            "--lock-file",
            str(self._lock_file),
            "--ready-file",
            str(self._ready_file),
            "--allow-stock",
            ",".join(self.allowed_stock_codes),
        ]
        if delay_sec:
            cmd.extend(["--delay-sec", str(delay_sec)])
        if tamper:
            cmd.extend(["--tamper", tamper])
        if unclear_response:
            cmd.append("--unclear-response")
        if fail_start:
            cmd.append("--fail-start")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except Exception as exc:
            raise HostLaunchError(f"Host start failed: {exc}") from exc
        assert self.proc.stdin is not None
        self.proc.stdin.write(self.authkey + b"\n")
        self.proc.stdin.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = b""
                if self.proc.stderr is not None:
                    err = self.proc.stderr.read() or b""
                raise HostLaunchError(
                    "Host start failed: " + err.decode("utf-8", errors="replace")
                )
            if self._ready_file.exists():
                break
            time.sleep(0.05)
        else:
            self._kill_host()
            raise HostLaunchError("Host start failed: ready timeout")
        try:
            self.conn = connect_pipe(self.pipe_address, self.authkey, timeout_sec=5.0)
        except IpcError as exc:
            self._kill_host()
            raise HostLaunchError(str(exc)) from exc
        self.host_pid = None
        self.host_shutdown_confirmed = False
        try:
            hello = self._rpc("HOST_HELLO", request_id="hello-" + token, payload={"role": "parent"})
            hello_pid = self._verified_host_pid(hello)
            if self.proc is None:
                raise HostLaunchError("host process is missing")
            proc_pid = self.proc.pid
            if not isinstance(proc_pid, int) or isinstance(proc_pid, bool) or proc_pid <= 0:
                raise HostLaunchError("host process pid is invalid")
            if hello_pid != proc_pid:
                raise HostLaunchError("HOST_HELLO host_pid does not match process pid")
        except (IpcError, ProtocolError, IpcBlockedError, HostLaunchError) as exc:
            self.host_pid = None
            if self.state != "BLOCKED":
                self._block(f"start_host failed to verify host pid: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        self.host_pid = hello_pid
        self.state = "CONNECTED"
        return int(self.host_pid)

    def connect_existing(self, pipe_address: str, authkey: bytes) -> None:
        self._refuse_unsafe_host_attach("connect_existing")
        self.pipe_address = pipe_address
        self.authkey = authkey
        self.conn = connect_pipe(pipe_address, authkey, timeout_sec=1.0)
        self.host_shutdown_confirmed = False
        self.host_pid = None
        try:
            hello = self._rpc("HOST_HELLO", request_id="hello-existing", payload={"role": "parent"})
            self.host_pid = self._verified_host_pid(hello)
            status = self._rpc("HOST_STATUS", request_id="status-existing", payload={})
            status_pid = self._verified_host_pid(status)
            if status_pid != self.host_pid:
                raise ProtocolError("HOST_STATUS host_pid does not match HOST_HELLO")
        except (IpcError, ProtocolError, IpcBlockedError, HostLaunchError) as exc:
            self.host_pid = None
            self._block(f"connect_existing failed to verify host pid: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        self.state = "CONNECTED"

    def host_status(self) -> Dict[str, Any]:
        self._refuse_general_rpc_if_busy()
        return self._rpc("HOST_STATUS", request_id="status-" + uuid.uuid4().hex[:8], payload={})

    def mock_connect(self) -> Dict[str, Any]:
        reply = self._rpc(
            "MOCK_CONNECT",
            request_id="mock-connect",
            payload={"user_confirmed_mock": True},
        )
        self.state = "MOCK_CONNECTED"
        return reply

    def mock_server_check(self) -> Dict[str, Any]:
        reply = self._rpc("MOCK_SERVER_CHECK", request_id="mock-check", payload={})
        payload = reply.get("payload") if isinstance(reply.get("payload"), dict) else {}
        server_gubun = payload.get("server_gubun") if "server_gubun" in payload else None
        if not isinstance(server_gubun, str) or server_gubun != "1":
            self._block("mock server check failed")
            raise IpcBlockedError(self.last_error)
        self.state = "MOCK_CONFIRMED"
        return reply

    def set_input(self, key: str, value: str) -> Dict[str, Any]:
        validate_command_payload("SET_INPUT", {"key": key, "value": value}, allowed_stock_codes=self.allowed_stock_codes)
        return self._rpc("SET_INPUT", request_id="input-" + uuid.uuid4().hex[:8], payload={"key": key, "value": value})

    def prepare_mock_session(self) -> None:
        self.mock_connect()
        self.mock_server_check()
        self.set_input("종목코드", self.allowed_stock_codes[0])
        self.set_input("기준일자", "20261218")
        self.set_input("수정주가구분", "1")

    def request_opt10081(
        self,
        *,
        request_id: str,
        stock_code: str,
        base_date: str,
        adjust_flag: str = "1",
        screen_no: str = "7101",
        prev_next: int = 0,
        call_class: str = "INITIAL",
        reserve_budget: bool = True,
    ) -> Dict[str, Any]:
        if self.state == "BLOCKED":
            raise IpcBlockedError("parent is BLOCKED; automatic retry is forbidden")
        self._refuse_unresolved_journal("request_opt10081")
        if self.state != "MOCK_CONFIRMED":
            raise ProtocolError("request_opt10081 requires MOCK_CONFIRMED")
        if self.pending_request_id is not None:
            raise ProtocolError("pending TR already exists")
        rq_name = make_rq_name(request_id)
        payload = {
            "stock_code": stock_code,
            "base_date": base_date,
            "adjust_flag": adjust_flag,
            "rq_name": rq_name,
            "screen_no": screen_no,
            "tr_code": "opt10081",
            "prev_next": prev_next,
            "reservation_id": request_id if reserve_budget else "",
        }
        validate_command_payload("OPT10081_REQUEST", payload, allowed_stock_codes=self.allowed_stock_codes)
        if stock_code not in self.allowed_stock_codes:
            raise ProtocolError(f"stock_code not in allowed list: {stock_code}")
        if not reserve_budget:
            raise ProtocolError("budget reservation is required")
        reserved = None
        tx_outcome = "IN_PROGRESS"
        try:
            self.state = "TR_INTENT_WRITING"
            self.pending_request_id = request_id
            try:
                reserved = self.budget.record_intent(
                    request_id=request_id,
                    stock_code=stock_code,
                    base_date=base_date,
                    adjust_flag=adjust_flag,
                    screen_no=screen_no,
                    tr_code="opt10081",
                    call_class=call_class,
                    prev_next=prev_next,
                    require_no_unresolved=True,
                )
            except Exception as exc:
                if self._record_intent_failure_is_clean_prereject(exc, request_id):
                    self._restore_after_clean_prereject()
                    if (
                        self.state == "MOCK_CONFIRMED"
                        and self.pending_request_id is None
                        and self._tr_intent_record_status(request_id) is False
                    ):
                        tx_outcome = "CLEAN_PREREJECT"
                    raise
                self._fail_closed_uncertain_intent(exc, request_id)
                raise IpcBlockedError(self.last_error) from exc
            self._reserved_intent = reserved
            self._reservation_sent = False
            self.pending_request_id = request_id
            self.state = "TR_PENDING"
            self._verify_reserved_intent_record(reserved, request_id=request_id, payload=payload)
            reply = self._send_reserved_opt10081(request_id=request_id, payload=payload)
            self._accept_tr_response(reply)
            if (
                self.state == "MOCK_CONFIRMED"
                and self.pending_request_id is None
                and self.pending_tr is None
                and self._reserved_intent is None
            ):
                tx_outcome = "COMPLETE"
            return reply
        except Exception as exc:
            if tx_outcome == "CLEAN_PREREJECT":
                raise
            if self.state != "BLOCKED":
                if reserved is None and self.state == "TR_INTENT_WRITING":
                    self._fail_closed_uncertain_intent(exc, request_id)
                else:
                    self._fail_closed_after_tr_intent(exc)
            raise IpcBlockedError(self.last_error) from exc
        finally:
            if tx_outcome not in ("COMPLETE", "CLEAN_PREREJECT"):
                current = sys.exc_info()[1]
                if current is None:
                    current = RuntimeError("TR reservation transaction did not complete")
                try:
                    self._fail_closed_incomplete_transaction(current, request_id)
                except Exception:
                    self.state = "BLOCKED"
                    self.last_error = "TR reservation transaction did not complete"
                    self.manual_recovery_required = True
                    self.host_shutdown_confirmed = False
                    if self.pending_request_id is None and reserved is not None:
                        self.pending_request_id = request_id

    def shutdown(self) -> None:
        if self.state == "BLOCKED":
            raise IpcBlockedError("shutdown refused while parent is BLOCKED")
        if self._has_pending_tr():
            raise IpcBlockedError("shutdown refused while TR is pending")
        if self.conn is None or self.state in ("DISCONNECTED", "STOPPED"):
            self._block("shutdown refused: host connection is not active")
            raise IpcBlockedError(self.last_error)
        try:
            reply = self._rpc("SHUTDOWN_REQUEST", request_id="shutdown", payload={})
        except (IpcError, ProtocolError, IpcBlockedError) as exc:
            self._block(f"host shutdown uncertain: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        if reply.get("ok") is not True or reply.get("payload", {}).get("stopped") is not True:
            self._block("host shutdown was not confirmed")
            raise IpcBlockedError(self.last_error)
        self._confirm_host_exit()
        self.host_shutdown_confirmed = True
        self.close()

    def close(self) -> None:
        if self._has_pending_tr():
            raise IpcBlockedError("IPC close refused while TR is pending")
        host_exited = self.proc is not None and self.proc.poll() is not None
        needs_confirmation = self.conn is not None or (self.proc is not None and self.proc.poll() is None)
        if self.proc is None and self.state not in ("DISCONNECTED", "STOPPED", "BLOCKED"):
            needs_confirmation = True
        if needs_confirmation and not self.host_shutdown_confirmed and not host_exited:
            raise IpcBlockedError("IPC close refused before host exit is confirmed")
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
        self._close_host_pipes()
        if self.state != "BLOCKED":
            self.state = "STOPPED"

    def kill_host(self, *, operator_approved: bool = False) -> None:
        if self._has_pending_tr() and not operator_approved:
            raise IpcBlockedError("force kill refused while TR is pending")
        if not operator_approved and self.proc is not None and self.proc.poll() is None:
            raise IpcBlockedError("force kill requires operator approval")
        self._kill_host()

    def _rpc(
        self,
        command: str,
        *,
        request_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        self._refuse_general_rpc_if_busy()
        if command == "OPT10081_REQUEST":
            raise ProtocolError("OPT10081_REQUEST must use request_opt10081")
        if self.conn is None:
            self._block("general RPC IPC is not connected")
            raise IpcBlockedError(self.last_error)
        self.sequence += 1
        message = {
            "protocol_version": PROTOCOL_VERSION,
            "command": command,
            "command_id": "cmd-" + uuid.uuid4().hex[:16],
            "request_id": request_id,
            "session_id": self.session_id,
            "sequence": self.sequence,
            "nonce": self.nonce,
            "payload": payload,
        }
        try:
            send_message(self.conn, message)
        except Exception as exc:
            self._block(f"general RPC send failed: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        try:
            reply = recv_message(self.conn, self.timeout_sec)
        except Exception as exc:
            self._block(f"general RPC receive failed: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        self._validate_rpc_correlation(message, reply)
        try:
            validate_envelope(reply)
        except ProtocolError as exc:
            self._block(f"RPC envelope validation failed: {exc}")
            raise IpcBlockedError(self.last_error) from exc
        if reply.get("session_id") != self.session_id or reply.get("nonce") != self.nonce:
            raise ProtocolError("response session or nonce mismatch")
        if reply.get("ok") is not True:
            self._block("general RPC ok must be boolean True")
            raise IpcBlockedError(self.last_error)
        return reply

    def _journal_records(self) -> List[Dict[str, Any]]:
        path = self.budget.journal_path
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
        records: List[Dict[str, Any]] = []
        for raw in text.splitlines():
            if not raw.strip():
                continue
            rec = json.loads(raw)
            if not isinstance(rec, dict):
                raise ProtocolError("journal record is not an object")
            records.append(rec)
        return records

    def _validate_tr_intent_record(self, rec: Dict[str, Any], request_id: str) -> None:
        required = (
            "request_id",
            "stock_code",
            "base_date",
            "adjust_flag",
            "screen_no",
            "tr_code",
            "prev_next",
        )
        missing = [name for name in required if name not in rec]
        if missing:
            raise ProtocolError("TR_INTENT is damaged: missing " + ",".join(missing))
        if str(rec.get("request_id")) != str(request_id):
            raise ProtocolError("TR_INTENT request_id mismatch")
        try:
            int(rec.get("prev_next"))
        except (TypeError, ValueError) as exc:
            raise ProtocolError("TR_INTENT prev_next is invalid") from exc

    def _recorded_tr_intent(self, request_id: str) -> Optional[Dict[str, Any]]:
        found: Optional[Dict[str, Any]] = None
        for rec in self._journal_records():
            if rec.get("record_type") == "TR_INTENT" and str(rec.get("request_id")) == str(request_id):
                self._validate_tr_intent_record(rec, request_id)
                found = rec
            if rec.get("record_type") == "TR_RESULT" and str(rec.get("request_id")) == str(request_id):
                return None
        return found

    def _tr_intent_record_status(self, request_id: str) -> Optional[bool]:
        try:
            path = self.budget.journal_path
            if not path.exists():
                return None
            text = path.read_text(encoding="utf-8")
        except Exception:
            return None
        found = False
        try:
            for raw in text.splitlines():
                if not raw.strip():
                    continue
                rec = json.loads(raw)
                if not isinstance(rec, dict):
                    return None
                if rec.get("record_type") == "TR_INTENT" and str(rec.get("request_id")) == str(request_id):
                    found = True
        except Exception:
            return None
        return found

    def _record_intent_failure_is_clean_prereject(self, exc: Exception, request_id: str) -> bool:
        if not isinstance(exc, (RateLimitExceededError, QuietHoldError)):
            return False
        return self._tr_intent_record_status(request_id) is False

    def _restore_after_clean_prereject(self) -> None:
        self.state = "MOCK_CONFIRMED"
        self.pending_request_id = None
        self._reserved_intent = None
        self._reservation_sent = False
        self.manual_recovery_required = False

    def _refuse_unsafe_host_attach(self, action: str) -> None:
        if self.state == "BLOCKED":
            raise IpcBlockedError("parent is BLOCKED; restart is required")
        if self.manual_recovery_required:
            raise IpcBlockedError(action + " refused while manual recovery is required")
        if self.state in ("TR_INTENT_WRITING", "TR_PENDING"):
            raise ProtocolError(action + " refused while TR reservation is in progress")
        if self._has_pending_tr() or self._reserved_intent is not None or self._reservation_sent:
            raise ProtocolError(action + " refused while a reservation is held")
        if self.state not in ("DISCONNECTED", "STOPPED"):
            raise ProtocolError(action + " requires DISCONNECTED or confirmed STOPPED")
        if self.state == "STOPPED" and not self.host_shutdown_confirmed:
            host_exited = self.proc is not None and self.proc.poll() is not None
            if not host_exited:
                raise ProtocolError(action + " refused before host exit is confirmed")
        if self.conn is not None:
            raise ProtocolError(action + " refused: existing IPC connection must not be overwritten")
        if self.proc is not None and self.proc.poll() is None:
            raise ProtocolError(action + " refused: existing Host process is still running")
        self._refuse_unresolved_journal(action)

    def _refuse_unresolved_journal(self, action: str) -> None:
        try:
            self.budget.assert_no_unresolved_intents()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            self.host_shutdown_confirmed = False
            self._block(
                action
                + " refused: unresolved or unreadable journal: "
                + type(exc).__name__
                + ": "
                + str(exc)
            )
            self._audit(
                "UNRESOLVED_TR_INTENT",
                action=action,
                reason=self.last_error,
                manual_recovery_required=True,
            )
            raise IpcBlockedError(self.last_error) from exc

    def _refuse_general_rpc_if_busy(self) -> None:
        if self.state == "BLOCKED":
            raise IpcBlockedError("parent is BLOCKED; automatic retry is forbidden")
        if self.state == "TR_INTENT_WRITING":
            raise ProtocolError("general RPC is forbidden while TR_INTENT is writing")
        if self.state == "TR_PENDING":
            raise ProtocolError("general RPC is forbidden while TR is pending")

    def _fail_closed_incomplete_transaction(self, exc: BaseException, request_id: str) -> None:
        if self.pending_request_id is None and (
            self._reserved_intent is not None or self.state in ("TR_PENDING", "TR_INTENT_WRITING")
        ):
            self.pending_request_id = request_id
        if self.state != "BLOCKED":
            if self._reserved_intent is None and self.state == "TR_INTENT_WRITING":
                self._fail_closed_uncertain_intent(exc, request_id)
            else:
                self._fail_closed_after_tr_intent(exc)
        else:
            self.manual_recovery_required = True
        self.host_shutdown_confirmed = False
        self.manual_recovery_required = True

    def _verify_reserved_intent_record(self, reserved: Any, *, request_id: str, payload: Dict[str, Any]) -> None:
        if reserved is None:
            raise ProtocolError("IntentRecord is missing after record_intent")
        if str(getattr(reserved, "request_id", "")) != str(request_id):
            raise ProtocolError("IntentRecord request_id mismatch")
        if str(getattr(reserved, "stock_code", "")) != str(payload.get("stock_code")):
            raise ProtocolError("IntentRecord stock_code mismatch")
        if str(getattr(reserved, "base_date", "")) != str(payload.get("base_date")):
            raise ProtocolError("IntentRecord base_date mismatch")
        if str(getattr(reserved, "adjust_flag", "")) != str(payload.get("adjust_flag")):
            raise ProtocolError("IntentRecord adjust_flag mismatch")
        if str(getattr(reserved, "screen_no", "")) != str(payload.get("screen_no")):
            raise ProtocolError("IntentRecord screen_no mismatch")
        if str(getattr(reserved, "tr_code", "")).lower() != str(payload.get("tr_code") or "").lower():
            raise ProtocolError("IntentRecord tr_code mismatch")
        if int(getattr(reserved, "prev_next", -1)) != int(payload.get("prev_next")):
            raise ProtocolError("IntentRecord prev_next mismatch")
        found = False
        for rec in self._journal_records():
            if rec.get("record_type") == "TR_INTENT" and str(rec.get("request_id")) == str(request_id):
                found = True
                break
        if not found:
            raise ProtocolError("TR_INTENT is missing after record_intent")
        intent = self._recorded_tr_intent(request_id)
        if intent is None:
            raise ProtocolError("TR_INTENT is not an open reservation after record_intent")
        mismatch = self._reservation_matches_payload(intent, request_id, payload)
        if mismatch is not None:
            raise ProtocolError("reserved TR payload mismatch: " + mismatch)

    def _fail_closed_uncertain_intent(self, exc: BaseException, request_id: str) -> None:
        if self.pending_request_id is None:
            self.pending_request_id = request_id
        cause = type(exc).__name__ + ": " + str(exc)
        reason = "TR_INTENT record is present or uncertain: " + cause
        if self.state != "BLOCKED":
            try:
                self._block(reason)
            except Exception:
                self.state = "BLOCKED"
                self.last_error = reason
                self.manual_recovery_required = True
        else:
            traced = str(self.last_error or reason)
            if cause not in traced:
                traced = traced + " | cause: " + cause
            self.last_error = traced
            self.manual_recovery_required = True
            try:
                self._audit(
                    "TR_INTENT_RECORD_UNCERTAIN",
                    reason=self.last_error,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    request_id=request_id,
                )
            except Exception:
                pass
        self.manual_recovery_required = True

    def _fail_closed_after_tr_intent(self, exc: BaseException) -> None:
        cause = type(exc).__name__ + ": " + str(exc)
        reason = "TR processing failed after budget reservation: " + cause
        if self.state != "BLOCKED":
            try:
                self._block(reason)
            except Exception:
                self.state = "BLOCKED"
                self.last_error = reason
                self.manual_recovery_required = True
        else:
            traced = str(self.last_error or reason)
            if cause not in traced:
                traced = traced + " | cause: " + cause
            self.last_error = traced
            self.manual_recovery_required = True
            try:
                self._audit(
                    "TR_POST_INTENT_EXCEPTION",
                    reason=self.last_error,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            except Exception:
                pass
        self.manual_recovery_required = True

    def _reservation_matches_payload(self, intent: Dict[str, Any], request_id: str, payload: Dict[str, Any]) -> Optional[str]:
        checks = (
            ("request_id", str(intent.get("request_id")), str(request_id)),
            ("stock_code", str(intent.get("stock_code")), str(payload.get("stock_code"))),
            ("base_date", str(intent.get("base_date")), str(payload.get("base_date"))),
            ("adjust_flag", str(intent.get("adjust_flag")), str(payload.get("adjust_flag"))),
            ("screen_no", str(intent.get("screen_no")), str(payload.get("screen_no"))),
            ("tr_code", str(intent.get("tr_code") or "").lower(), str(payload.get("tr_code") or "").lower()),
            ("prev_next", int(intent.get("prev_next")), int(payload.get("prev_next"))),
        )
        reserved = self._reserved_intent
        if reserved is not None:
            if str(getattr(reserved, "request_id", "")) != str(request_id):
                return "reserved request_id"
            if str(getattr(reserved, "stock_code", "")) != str(payload.get("stock_code")):
                return "reserved stock_code"
            if str(getattr(reserved, "base_date", "")) != str(payload.get("base_date")):
                return "reserved base_date"
            if str(getattr(reserved, "adjust_flag", "")) != str(payload.get("adjust_flag")):
                return "reserved adjust_flag"
            if str(getattr(reserved, "screen_no", "")) != str(payload.get("screen_no")):
                return "reserved screen_no"
            if str(getattr(reserved, "tr_code", "")).lower() != str(payload.get("tr_code") or "").lower():
                return "reserved tr_code"
            if int(getattr(reserved, "prev_next", -1)) != int(payload.get("prev_next")):
                return "reserved prev_next"
        for name, left, right in checks:
            if left != right:
                return name
        if str(payload.get("reservation_id") or "") != str(request_id):
            return "reservation_id"
        return None

    def _refuse_unreserved_tr(self, reason: str) -> None:
        if (
            self.state in ("TR_PENDING", "TR_INTENT_WRITING")
            or self.pending_request_id is not None
            or self._reserved_intent is not None
        ):
            self._block(reason)
            raise IpcBlockedError(self.last_error)
        raise ProtocolError(reason)

    def _send_reserved_opt10081(self, *, request_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.state == "BLOCKED":
            raise IpcBlockedError("parent is BLOCKED; automatic retry is forbidden")
        if self.state != "TR_PENDING":
            self._refuse_unreserved_tr("OPT10081_REQUEST requires TR_PENDING after TR_INTENT")
        if self.pending_request_id != request_id:
            self._refuse_unreserved_tr("pending_request_id does not match request_id")
        if self._reservation_sent:
            self._refuse_unreserved_tr("reserved OPT10081_REQUEST was already sent")
        intent = self._recorded_tr_intent(request_id)
        if intent is None:
            self._refuse_unreserved_tr("TR_INTENT is missing for request_id")
        if request_id not in self.budget.missing_result_request_ids():
            self._refuse_unreserved_tr("TR_INTENT is not an open reservation")
        mismatch = self._reservation_matches_payload(intent, request_id, payload)
        if mismatch is not None:
            self._refuse_unreserved_tr("reserved TR payload mismatch: " + mismatch)
        if self.conn is None:
            self._block("reserved TR IPC is not connected")
            raise IpcBlockedError(self.last_error)
        self._reservation_sent = True
        self.sequence += 1
        message = {
            "protocol_version": PROTOCOL_VERSION,
            "command": "OPT10081_REQUEST",
            "command_id": "cmd-" + uuid.uuid4().hex[:16],
            "request_id": request_id,
            "session_id": self.session_id,
            "sequence": self.sequence,
            "nonce": self.nonce,
            "payload": payload,
        }
        self.pending_tr = {
            "session_id": self.session_id,
            "request_id": request_id,
            "command_id": message["command_id"],
            "sequence": message["sequence"],
            "rq_name": payload.get("rq_name"),
            "screen_no": payload.get("screen_no"),
            "tr_code": payload.get("tr_code"),
            "expected_command": "TR_RESPONSE",
            "request_timestamp": time.time(),
        }
        send_message(self.conn, message)
        reply = recv_message(self.conn, self.timeout_sec)
        try:
            validate_envelope(reply)
        except ProtocolError as exc:
            raise IpcError(f"IPC response unclear: {exc}") from exc
        if reply.get("session_id") != self.session_id or reply.get("nonce") != self.nonce:
            raise ProtocolError("response session or nonce mismatch")
        if reply.get("command") != "TR_RESPONSE":
            raise ProtocolError("expected TR_RESPONSE")
        if reply.get("ok") is not True:
            raise ProtocolError("TR_RESPONSE ok must be boolean True")
        return reply

    def _validate_rpc_correlation(self, request: Dict[str, Any], reply: Dict[str, Any]) -> None:
        if not isinstance(reply, dict):
            self._block("RPC response correlation failed: reply")
            raise IpcBlockedError(self.last_error)
        fields = (
            "protocol_version",
            "command",
            "command_id",
            "request_id",
            "session_id",
            "sequence",
            "nonce",
        )
        missing = [field for field in fields if field not in reply]
        type_errors = []
        if "protocol_version" in reply:
            version = reply.get("protocol_version")
            if not isinstance(version, int) or isinstance(version, bool):
                type_errors.append("protocol_version")
        if "sequence" in reply:
            sequence = reply.get("sequence")
            if not isinstance(sequence, int) or isinstance(sequence, bool):
                type_errors.append("sequence")
        for field in ("command", "command_id", "request_id", "session_id", "nonce"):
            if field in reply and not isinstance(reply.get(field), str):
                type_errors.append(field)
        if missing or type_errors:
            reasons = []
            if missing:
                reasons.append("missing:" + ",".join(missing))
            if type_errors:
                reasons.append("type:" + ",".join(type_errors))
            self._block("RPC response correlation failed: " + ";".join(reasons))
            raise IpcBlockedError(self.last_error)
        mismatches = [field for field in fields if reply.get(field) != request.get(field)]
        if mismatches:
            self._block("RPC response correlation failed: " + ",".join(mismatches))
            raise IpcBlockedError(self.last_error)

    def _accept_tr_response(self, reply: Dict[str, Any]) -> None:
        pending = self.pending_tr or {}
        mismatches = []
        if reply.get("protocol_version") != PROTOCOL_VERSION:
            mismatches.append("protocol_version")
        if reply.get("session_id") != pending.get("session_id"):
            mismatches.append("session_id")
        if reply.get("request_id") != pending.get("request_id"):
            mismatches.append("request_id")
        if reply.get("command_id") != pending.get("command_id"):
            mismatches.append("command_id")
        if reply.get("sequence") != pending.get("sequence"):
            mismatches.append("sequence")
        if reply.get("command") != pending.get("expected_command"):
            mismatches.append("command")
        if reply.get("ok") is not True:
            mismatches.append("ok")
        payload = reply.get("payload") if isinstance(reply.get("payload"), dict) else {}
        if payload.get("rq_name") != pending.get("rq_name"):
            mismatches.append("rq_name")
        if payload.get("screen_no") != pending.get("screen_no"):
            mismatches.append("screen_no")
        if str(payload.get("tr_code") or "").lower() != str(pending.get("tr_code") or "").lower():
            mismatches.append("tr_code")
        try:
            validate_tr_response_payload(payload)
        except ProtocolError as exc:
            mismatches.append(str(exc))
        if mismatches:
            self._audit("TR_RESPONSE_REJECTED", mismatches=mismatches, request_id=pending.get("request_id"))
            self._block("TR response validation failed: " + ",".join(mismatches))
            raise ProtocolError(self.last_error)
        result = payload.get("result")
        request_id = str(pending.get("request_id"))
        if result == "OK":
            recorded = self.budget.record_result(
                request_id=request_id,
                fetch_status="OK",
                comm_rq_return=0,
                repeat_cnt=int(payload.get("repeat_cnt") or 0),
            )
            self._clear_pending_after_tr_result(recorded, request_id)
            return
        if result == "EMPTY":
            recorded = self.budget.record_result(
                request_id=request_id,
                fetch_status="EMPTY",
                comm_rq_return=0,
                repeat_cnt=0,
            )
            self._clear_pending_after_tr_result(recorded, request_id)
            return
        if result == "ERROR":
            self.budget.record_result(
                request_id=request_id,
                fetch_status="FETCH_FAILED",
                comm_rq_return=-1,
                fail_reason=str(payload.get("error") or "HOST_ERROR"),
                repeat_cnt=0,
            )
            self._audit("TR_RESPONSE_ERROR", request_id=request_id, result="ERROR")
            self._block("host returned ERROR; automatic retry is forbidden")
            raise ProtocolError(self.last_error)
        self._block("TR response result is invalid")
        raise ProtocolError(self.last_error)

    def _clear_pending_after_tr_result(self, recorded: Any, request_id: str) -> None:
        if not isinstance(recorded, dict):
            raise ProtocolError("TR_RESULT record is missing")
        if recorded.get("record_type") != "TR_RESULT":
            raise ProtocolError("TR_RESULT record_type is invalid")
        if str(recorded.get("request_id")) != str(request_id):
            raise ProtocolError("TR_RESULT request_id mismatch")
        self.pending_request_id = None
        self.pending_tr = None
        self._reserved_intent = None
        self._reservation_sent = False
        self.state = "MOCK_CONFIRMED"

    def _verified_host_pid(self, reply: Dict[str, Any]) -> int:
        payload = reply.get("payload") if isinstance(reply.get("payload"), dict) else {}
        pid = payload.get("host_pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise HostLaunchError("host pid is missing or invalid")
        return int(pid)

    def _confirm_host_exit(self) -> None:
        pid = self.host_pid
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            self._block("host pid is missing; shutdown cannot be confirmed")
            raise IpcBlockedError(self.last_error)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=2.0)
            except Exception as exc:
                self._block("host exit was not confirmed")
                raise IpcBlockedError(self.last_error) from exc
            if self.proc.poll() is None:
                self._block("host exit was not confirmed")
                raise IpcBlockedError(self.last_error)
        from .host import inspect_process

        deadline = time.monotonic() + 2.0
        while True:
            info = inspect_process(int(pid))
            status = str(info.get("status") or "UNKNOWN")
            if status == "DEAD":
                return
            if status in ("ACCESS_DENIED", "UNKNOWN", "INVALID"):
                self._block(f"host exit inspection {status}")
                raise IpcBlockedError(self.last_error)
            if status != "ALIVE":
                self._block("host exit inspection UNKNOWN")
                raise IpcBlockedError(self.last_error)
            if time.monotonic() >= deadline:
                self._block("host exit was not confirmed")
                raise IpcBlockedError(self.last_error)
            time.sleep(0.05)

    def _has_pending_tr(self) -> bool:
        return (
            self.pending_request_id is not None
            or self.pending_tr is not None
            or self.state in ("TR_PENDING", "TR_INTENT_WRITING")
        )

    def _audit(self, event: str, **fields: Any) -> None:
        record = {"event": event, "state": self.state, **fields}
        with self.audit_log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _block(self, reason: str) -> None:
        self.state = "BLOCKED"
        self.last_error = str(reason)
        self.manual_recovery_required = True
        self._audit("PARENT_BLOCKED", reason=self.last_error)

    def _kill_host(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=2.0)
            except Exception:
                pass
        self._close_host_pipes()

    def _close_host_pipes(self) -> None:
        if self.proc is None:
            return
        for stream in (self.proc.stdout, self.proc.stderr, self.proc.stdin):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
