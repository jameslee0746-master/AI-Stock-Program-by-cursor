"""Test-only raw IPC helper for protocol negative tests.

This module is not an operational Parent API. Production Parent code must not
import it. Raw sends here skip Parent correlation and Budget on purpose so
Host-side protocol rejection can still be exercised.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from tools.ocx_host.ipc import IpcError, recv_message, send_message
from tools.ocx_host.parent import FakeHostParent


def send_protocol_probe(
    parent: FakeHostParent,
    message: Dict[str, Any],
    timeout_sec: Optional[float] = None,
) -> Dict[str, Any]:
    if parent.conn is None:
        raise IpcError("IPC is not connected")
    send_message(parent.conn, message)
    wait = parent.timeout_sec if timeout_sec is None else float(timeout_sec)
    return recv_message(parent.conn, wait)
