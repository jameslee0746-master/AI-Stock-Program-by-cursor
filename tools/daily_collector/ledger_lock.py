"""Cross-process lock for one call ledger.

The Windows named mutex is the lock. A thread lock in the Budget object is
kept as well. The mutex name is derived from the resolved ledger directory so
every process that opens that ledger waits on the same kernel object.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path

WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
LOCK_TIMEOUT_MS = 10000


class LedgerLockBlocked(RuntimeError):
    """Raised when the cross-process ledger lock cannot be acquired."""


def mutex_name_for_ledger(ledger_dir: Path) -> str:
    resolved = str(Path(ledger_dir).resolve()).lower()
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:32]
    return "Local\\CursorAI_DailyLedger_" + digest


def lock_file_for_ledger(ledger_dir: Path) -> Path:
    return Path(ledger_dir) / "cross_process.lock"


class CrossProcessLedgerLock:
    """Named mutex plus a fixed lock-file path beside the journal."""

    def __init__(self, ledger_dir: Path, timeout_ms: int = LOCK_TIMEOUT_MS) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.mutex_name = mutex_name_for_ledger(self.ledger_dir)
        self.lock_path = lock_file_for_ledger(self.ledger_dir)
        self.timeout_ms = int(timeout_ms)
        self._handle = None
        self.abandoned = False
        self._depth = 0

    def acquire(self) -> None:
        if os.name != "nt":
            raise LedgerLockBlocked("cross-process ledger lock requires Windows")
        kernel32 = ctypes.windll.kernel32
        if self._handle is None:
            handle = kernel32.CreateMutexW(None, False, self.mutex_name)
            if not handle:
                raise LedgerLockBlocked("CreateMutexW failed")
            self._handle = handle
        result = int(kernel32.WaitForSingleObject(self._handle, self.timeout_ms))
        if result == WAIT_TIMEOUT:
            raise LedgerLockBlocked("ledger mutex timeout")
        if result not in (WAIT_OBJECT_0, WAIT_ABANDONED):
            raise LedgerLockBlocked(f"ledger mutex wait failed: {result}")
        self.abandoned = result == WAIT_ABANDONED
        self._depth += 1
        if self._depth == 1:
            try:
                self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                self.lock_path.write_text(str(os.getpid()), encoding="utf-8")
            except OSError as exc:
                self.release()
                raise LedgerLockBlocked(f"ledger lock file unavailable: {exc}") from exc

    def release(self) -> None:
        if self._handle is None or self._depth <= 0:
            raise LedgerLockBlocked("ledger mutex release without ownership")
        self._depth -= 1
        kernel32 = ctypes.windll.kernel32
        if self._depth == 0:
            try:
                if self.lock_path.exists():
                    self.lock_path.unlink()
            except OSError:
                pass
            self.abandoned = False
        if not kernel32.ReleaseMutex(self._handle):
            raise LedgerLockBlocked("ReleaseMutex failed")

    def close(self) -> None:
        if self._handle is not None:
            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = None
