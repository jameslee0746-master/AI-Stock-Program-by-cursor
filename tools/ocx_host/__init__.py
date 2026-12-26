"""Fake OCX Host process and restricted IPC for Stage3.3D-9.8.

This package never creates QAxWidget, never initializes KHOpenAPI, and never
calls CommConnect, CommRqData, CommTerminate, or SendOrder. Real OCX hosting
requires a separate operator approval that this stage does not grant.
"""

from .parent import FakeHostParent, HostLaunchError, IpcBlockedError
from .protocol import PROTOCOL_VERSION, ProtocolError

__all__ = [
    "PROTOCOL_VERSION",
    "FakeHostParent",
    "HostLaunchError",
    "IpcBlockedError",
    "ProtocolError",
]
