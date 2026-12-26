"""Windows Named Pipe transport for Fake Host IPC.

Uses multiprocessing.connection AF_PIPE. Messages are JSON bytes, never pickle.
Same-user or administrator processes are not fully excluded by this pipe.
"""
from __future__ import annotations

import time
from multiprocessing.connection import Client, Connection, Listener
from typing import Any, Dict, Optional

from .protocol import MAX_MESSAGE_BYTES, ProtocolError, decode_message, encode_message

PIPE_FAMILY = "AF_PIPE"


class IpcError(RuntimeError):
    """Raised when the named pipe cannot send or receive a complete message."""


def make_pipe_address(name: str) -> str:
    text = str(name)
    if text.startswith("\\\\.\\pipe\\"):
        return text
    return "\\\\.\\pipe\\" + text


def listen_pipe(address: str, authkey: bytes) -> Listener:
    return Listener(make_pipe_address(address), family=PIPE_FAMILY, authkey=authkey)


def connect_pipe(address: str, authkey: bytes, timeout_sec: float = 5.0) -> Connection:
    deadline = time.monotonic() + float(timeout_sec)
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            return Client(make_pipe_address(address), family=PIPE_FAMILY, authkey=authkey)
        except Exception as exc:
            last_error = exc
            time.sleep(0.05)
    raise IpcError(f"IPC connection failed: {last_error}")


def send_message(conn: Connection, message: Dict[str, Any]) -> None:
    try:
        conn.send_bytes(encode_message(message))
    except Exception as exc:
        raise IpcError(f"IPC send failed: {exc}") from exc


def recv_message(conn: Connection, timeout_sec: float) -> Dict[str, Any]:
    try:
        ready = conn.poll(float(timeout_sec))
    except Exception as exc:
        raise IpcError(f"IPC poll failed: {exc}") from exc
    if not ready:
        raise IpcError("IPC response delayed or missing")
    try:
        raw = conn.recv_bytes(MAX_MESSAGE_BYTES)
    except Exception as exc:
        raise IpcError(f"IPC receive failed: {exc}") from exc
    try:
        return decode_message(raw)
    except ProtocolError as exc:
        raise IpcError(f"IPC response unclear: {exc}") from exc
