# REVIEW_BUNDLE_D9

ChatGPT external review bundle. Original files were not modified.
Included files: 65

## tools/daily_collector/__init__.py

Original path: C:\cursorAI_work\tools\daily_collector\__init__.py
File name: __init__.py

"""Standalone Kiwoom OpenAPI+ opt10081 daily-bar collector (Stage3.3D-9).

Isolated from main.py, TradingEngine, order_safety.py, Stage2C Guard, and
realtime collectors. Real OCX login/TR calls require separate explicit approval.
"""

from .config import (
    ALLOWED_ADJUST_FLAGS,
    ALLOWED_TR_CODE,
    DATA_SOURCE_KIWOOM_OPT10081,
    KOA_OUTPUT_FIELDS,
    TRADING_VALUE_UNIT,
    TRADING_VALUE_UNIT_MULTIPLIERS,
    TRADING_VALUE_UNIT_STATUS,
    DailyCollectorConfig,
)

__all__ = [
    "ALLOWED_ADJUST_FLAGS",
    "ALLOWED_TR_CODE",
    "DATA_SOURCE_KIWOOM_OPT10081",
    "KOA_OUTPUT_FIELDS",
    "TRADING_VALUE_UNIT",
    "TRADING_VALUE_UNIT_MULTIPLIERS",
    "TRADING_VALUE_UNIT_STATUS",
    "DailyCollectorConfig",
]

## tools/daily_collector/call_budget.py

Original path: C:\cursorAI_work\tools\daily_collector\call_budget.py
File name: call_budget.py

"""Persistent rolling TR call budget, install anchor, and process exclusion.

The journal is the only call history. The header is rebuilt from the journal.
A missing ledger is never recreated during a normal open. First-time setup is
initialize_install(), which is refused unless the caller passes confirmed=True.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import threading
import time
import uuid
import winreg
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .ledger_lock import CrossProcessLedgerLock, LedgerLockBlocked

OCX_MODULE_NEEDLES = ("khopenapi.ocx", "khopenapi")
KNOWN_OCX_EXE_NAMES = ("opstarter.exe", "nkmini.exe", "khopenapi.exe", "koastudiosa.exe")
QUIET_HOLD_SEC_DEFAULT = 3600.0
WALL_BACKWARD_TOLERANCE_SEC = 1.0
DEFAULT_REGISTRY_KEY = r"Software\CursorAI\DailyCollector"


class BudgetError(RuntimeError):
    """Base error for rate-budget violations."""


class LedgerCorruptError(BudgetError):
    """Raised when the journal cannot be trusted. Calls must halt."""


class LedgerNotInitialized(BudgetError):
    """Raised when no install marker and no journal exist. Nothing is created."""


class LedgerMissingBlocked(BudgetError):
    """Raised when the install marker and the journal do not both exist."""


class AlreadyInitialized(BudgetError):
    """Raised when initialize_install is asked to reset an existing anchor or journal."""


class InstallUnverifiedBlocked(BudgetError):
    """Raised when this PC's install state cannot be verified. Not a new install."""


class ConfirmationRequired(BudgetError):
    """Raised when an explicit confirmation flag was not set."""


class BudgetPoisonedError(BudgetError):
    """Raised when this Budget object must not issue another TR."""


class QuietHoldError(BudgetError):
    """Raised when the 60-minute quiet hold has not finished."""


class ClockAnomalyError(BudgetError):
    """Raised when the wall clock moves backwards. Not cleared automatically."""


class ClockSourceError(BudgetError):
    """Raised when the monotonic clock or boot id cannot be read."""


class RateLimitExceededError(BudgetError):
    """Raised when a rolling window or the per-stock attempt cap is reached."""


class ProcessExclusionError(RuntimeError):
    """Raised when another Kiwoom OCX host is running or the scan is UNKNOWN."""


class Clock:
    """Wall time plus a boot-scoped monotonic millisecond clock."""

    def __call__(self) -> float:
        return self.wall()

    def wall(self) -> float:
        raise NotImplementedError

    def mono_ms(self) -> int:
        raise NotImplementedError

    def boot_id(self) -> str:
        raise NotImplementedError


class SystemClock(Clock):
    """Windows GetTickCount64 when available. Boot id is LastBootUpTime."""

    def __init__(self) -> None:
        self._boot_id = _read_boot_id()

    def wall(self) -> float:
        return time.time()

    def mono_ms(self) -> int:
        if os.name == "nt":
            return int(ctypes.windll.kernel32.GetTickCount64())
        return int(time.monotonic() * 1000)

    def boot_id(self) -> str:
        return self._boot_id


def _read_boot_id() -> str:
    if os.name != "nt":
        return f"non-windows-{int(time.monotonic())}"
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        raise ClockSourceError(f"boot id query failed: {exc}") from exc
    boot = (proc.stdout or "").strip()
    if proc.returncode != 0 or not boot:
        raise ClockSourceError("boot id unavailable; refusing to treat the clock as healthy")
    return boot


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _line_hash(payload: Dict[str, object]) -> str:
    body = {k: v for k, v in payload.items() if k != "line_sha256"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fsync_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _fsync_append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


def _protect(path: Path) -> None:
    """Make casual deletion harder. An administrator can still remove the file."""
    if os.name == "nt":
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x01)
    else:
        os.chmod(path, 0o444)


def _unprotect(path: Path) -> None:
    if not path.exists():
        return
    if os.name == "nt":
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
    else:
        os.chmod(path, 0o644)


def _read_json(path: Path) -> Dict[str, object]:
    _unprotect(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    finally:
        if path.exists():
            _protect(path)
    if not isinstance(data, dict):
        raise LedgerCorruptError(f"JSON object expected: {path}")
    return data


def _write_json_protected(path: Path, payload: Dict[str, object]) -> None:
    _unprotect(path)
    _fsync_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
    _protect(path)


@dataclass
class IntentRecord:
    seq: int
    request_id: str
    stock_code: str
    call_class: str
    attempt_no: int
    wall_ts: float
    mono_ms: int
    boot_id: str
    screen_no: str
    tr_code: str
    base_date: str
    adjust_flag: str
    prev_next: int


def canonical_ledger_path(ledger_dir: Path) -> str:
    return str(Path(ledger_dir).resolve())


def _registry_read(registry_key: str) -> Optional[Dict[str, object]]:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_key) as handle:
            raw, _kind = winreg.QueryValueEx(handle, "InstallRecord")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstallUnverifiedBlocked(f"install registry cannot be read: {exc}") from exc
    try:
        data = json.loads(str(raw))
    except json.JSONDecodeError as exc:
        raise InstallUnverifiedBlocked(f"install registry is damaged: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallUnverifiedBlocked("install registry is not an object")
    return data


def _registry_write(registry_key: str, payload: Dict[str, object]) -> None:
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_key) as handle:
            winreg.SetValueEx(handle, "InstallRecord", 0, winreg.REG_SZ, json.dumps(payload, ensure_ascii=False))
    except OSError as exc:
        raise InstallUnverifiedBlocked(f"install registry cannot be written: {exc}") from exc


def delete_test_registry_key(registry_key: str) -> None:
    """Remove a test-only registry key. Production code does not call this."""
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, registry_key)
    except FileNotFoundError:
        return
    except OSError:
        return


def _stamp_integrity(payload: Dict[str, object]) -> str:
    body = {key: payload[key] for key in sorted(payload) if key != "integrity"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _any_install_trace(ledger_dir: Path, paths: Dict[str, Path], registry_key: str) -> bool:
    if _registry_read(registry_key) is not None:
        return True
    journal = Path(ledger_dir) / PersistentCallBudget.JOURNAL_NAME
    header = Path(ledger_dir) / PersistentCallBudget.HEADER_NAME
    watched = [journal, header, *paths.values()]
    return any(Path(item).exists() for item in watched if Path(item) != paths["root"])


def default_protected_root() -> Path:
    """Install witnesses live outside the project tree. This is not the call journal."""
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        local = str(Path.home() / ".cursorai_daily_collector")
    return Path(local) / "CursorAI_daily_collector"


def witness_paths(protected_root: Path) -> Dict[str, Path]:
    root = Path(protected_root)
    return {
        "root": root,
        "registry": root / "witness_a" / "install_registry.json",
        "marker": root / "witness_a" / "install_marker.json",
        "init_history": root / "witness_a" / "init_history.jsonl",
        "recovery_history": root / "witness_a" / "recovery_history.jsonl",
        "block": root / "witness_a" / "permanent_block.json",
        "stamp": root / "witness_b" / "install_stamp.json",
        "backup": root / "witness_b" / "backup" / "call_journal.jsonl",
        "scan_audit": root / "witness_b" / "scan_audit.jsonl",
    }


def _paths_overlap(left: Path, right: Path) -> bool:
    left_r = left.resolve()
    right_r = right.resolve()
    return left_r == right_r or left_r in right_r.parents or right_r in left_r.parents


def _assert_witness_separated(protected_root: Path, ledger_dir: Path) -> None:
    if _paths_overlap(Path(protected_root), Path(ledger_dir)):
        raise InstallUnverifiedBlocked(
            "install witnesses must not share a directory with the call journal"
        )


def _witness_readable(paths: Dict[str, Path]) -> None:
    """Fail closed when the protected directory cannot be listed."""
    root = paths["root"]
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / f".readable.{os.getpid()}"
        _fsync_write_text(probe, "ok")
        probe.unlink()
    except OSError as exc:
        raise InstallUnverifiedBlocked(f"install witness path is not verifiable: {exc}") from exc


def initialize_install(
    ledger_dir: Path,
    protected_root: Path,
    clock: Clock,
    *,
    confirmed: bool,
    quiet_hold_sec: float = QUIET_HOLD_SEC_DEFAULT,
    registry_key: str = DEFAULT_REGISTRY_KEY,
) -> None:
    """Reinstall is not a supported operation. Missing traces are not a new install."""
    del clock, quiet_hold_sec
    if not confirmed:
        raise ConfirmationRequired("initialize_install requires confirmed=True")
    ledger_dir = Path(ledger_dir)
    protected_root = Path(protected_root)
    _assert_witness_separated(protected_root, ledger_dir)
    paths = witness_paths(protected_root)
    if _registry_read(registry_key) is not None or _any_install_trace(ledger_dir, paths, registry_key):
        raise AlreadyInitialized("existing install traces cannot be replaced with an empty ledger")
    raise InstallUnverifiedBlocked(
        "install state cannot be verified; refusing to treat a blank machine as a new install"
    )


def provision_first_install(
    ledger_dir: Path,
    protected_root: Path,
    clock: Clock,
    *,
    confirmed: bool,
    new_machine: bool,
    quiet_hold_sec: float = QUIET_HOLD_SEC_DEFAULT,
    registry_key: str = DEFAULT_REGISTRY_KEY,
) -> None:
    """Create the first install only when the operator attests a never-installed machine."""
    if not confirmed or not new_machine:
        raise ConfirmationRequired("first install requires confirmed=True and new_machine=True")
    ledger_dir = Path(ledger_dir)
    protected_root = Path(protected_root)
    _assert_witness_separated(protected_root, ledger_dir)
    paths = witness_paths(protected_root)
    _witness_readable(paths)
    if _registry_read(registry_key) is not None or _any_install_trace(ledger_dir, paths, registry_key):
        raise AlreadyInitialized("install traces already exist; empty reinstall is refused")
    now_mono = int(clock.mono_ms())
    install_id = uuid.uuid4().hex
    ledger_resolved = canonical_ledger_path(ledger_dir)
    journal = ledger_dir / PersistentCallBudget.JOURNAL_NAME
    header = ledger_dir / PersistentCallBudget.HEADER_NAME
    ledger_dir.mkdir(parents=True, exist_ok=True)
    _fsync_write_text(journal, "")
    _fsync_write_text(
        header,
        json.dumps({"last_seq": 0, "journal_file": PersistentCallBudget.JOURNAL_NAME}, indent=2),
    )
    _fsync_write_text(paths["backup"], "")
    marker = {
        "created_at_utc": _utc_iso(clock.wall()),
        "install_id": install_id,
        "ledger_path": ledger_resolved,
        "quiet_hold_boot_id": clock.boot_id(),
        "quiet_hold_until_mono_ms": now_mono + int(quiet_hold_sec * 1000),
        "note": "Deleting the witnesses, registry, and journal cannot be distinguished from a new machine.",
    }
    _write_json_protected(paths["marker"], marker)
    registry = {
        "installed_at_utc": _utc_iso(clock.wall()),
        "install_id": install_id,
        "journal_dir": ledger_resolved,
        "ledger_path": ledger_resolved,
        "witness": "witness_a",
    }
    _write_json_protected(paths["registry"], registry)
    stamp = {
        "installed_at_utc": registry["installed_at_utc"],
        "install_id": install_id,
        "ledger_path": ledger_resolved,
        "witness": "witness_b",
    }
    stamp["integrity"] = _stamp_integrity(stamp)
    _write_json_protected(paths["stamp"], stamp)
    _registry_write(
        registry_key,
        {
            "install_id": install_id,
            "ledger_path": ledger_resolved,
            "protected_root": str(protected_root.resolve()),
            "installed_at_utc": registry["installed_at_utc"],
        },
    )
    _fsync_append_line(
        paths["init_history"],
        json.dumps(
            {"event": "INITIAL_INSTALL", "install_id": install_id, "at_utc": registry["installed_at_utc"]},
            ensure_ascii=False,
        ),
    )


def _validate_journal_text(text: str) -> int:
    if text and any(not line.strip() for line in text.splitlines()):
        raise LedgerCorruptError("blank line in journal")
    seq = 0
    for idx, raw in enumerate([line for line in text.splitlines() if line.strip()], start=1):
        try:
            rec = json.loads(raw)
        except Exception as exc:
            raise LedgerCorruptError(f"partial or invalid journal line {idx}: {exc}") from exc
        if not isinstance(rec, dict) or rec.get("seq") != seq + 1:
            raise LedgerCorruptError(f"sequence mismatch at line {idx}")
        if rec.get("line_sha256") != _line_hash(rec):
            raise LedgerCorruptError(f"checksum mismatch at seq {rec.get('seq')}")
        seq = int(rec["seq"])
    return seq


def restore_ledger_from_backup(
    ledger_dir: Path,
    protected_root: Path,
    *,
    confirmed: bool,
) -> int:
    """Replace a missing or damaged journal with the witness backup. Does not reset sequence."""
    if not confirmed:
        raise ConfirmationRequired("restore_ledger_from_backup requires confirmed=True")
    ledger_dir = Path(ledger_dir)
    paths = witness_paths(protected_root)
    _assert_witness_separated(paths["root"], ledger_dir)
    if not paths["registry"].exists() or not paths["stamp"].exists():
        raise InstallUnverifiedBlocked("restore requires both install witnesses")
    if not paths["backup"].exists():
        raise LedgerCorruptError("backup is missing; TR stays blocked")
    text = paths["backup"].read_text(encoding="utf-8")
    last_seq = _validate_journal_text(text)
    _fsync_write_text(ledger_dir / PersistentCallBudget.JOURNAL_NAME, text)
    if paths["block"].exists():
        _unprotect(paths["block"])
        paths["block"].unlink()
    _fsync_append_line(
        paths["recovery_history"],
        json.dumps(
            {"event": "RESTORE_BACKUP", "last_seq": last_seq, "at_utc": _utc_iso(time.time())},
            ensure_ascii=False,
        ),
    )
    return last_seq


class PersistentCallBudget:
    """Append-only journal. There is no reset method."""

    HEADER_NAME = "ledger_header.json"
    JOURNAL_NAME = "call_journal.jsonl"

    def __init__(
        self,
        ledger_dir: Path,
        *,
        protected_root: Path,
        registry_key: str = DEFAULT_REGISTRY_KEY,
        clock: Clock,
        min_interval_sec: float = 1.5,
        max_per_second: int = 1,
        max_per_minute: int = 40,
        max_per_hour: int = 250,
        max_attempts_per_stock: int = 3,
        quiet_hold_sec: float = QUIET_HOLD_SEC_DEFAULT,
    ) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.protected_root = Path(protected_root)
        self.registry_key = str(registry_key)
        self._paths = witness_paths(self.protected_root)
        self._ipc = CrossProcessLedgerLock(self.ledger_dir)
        self.marker_path = self._paths["marker"]
        self.header_path = self.ledger_dir / self.HEADER_NAME
        self.journal_path = self.ledger_dir / self.JOURNAL_NAME
        self.clock = clock
        self._lock = threading.RLock()
        self._lock_depth = 0
        self._lock_owner: Optional[int] = None
        self._lock_enters = 0
        self._lock_exits = 0
        self.min_interval_sec = float(min_interval_sec)
        self.max_per_second = int(max_per_second)
        self.max_per_minute = int(max_per_minute)
        self.max_per_hour = int(max_per_hour)
        self.max_attempts_per_stock = int(max_attempts_per_stock)
        self.quiet_hold_sec = float(quiet_hold_sec)

        self._last_seq = 0
        self._intents: List[IntentRecord] = []
        self._results_by_req: Dict[str, Dict[str, object]] = {}
        self._last_result_mono_ms: Optional[int] = None
        self._poisoned = False
        self._poison_reason = ""
        self._stopped_reason: Optional[str] = None
        self._anomaly_open = False
        self._hold_until_mono_ms = 0
        self._hold_boot_id = ""
        self._load()

    @property
    def poisoned(self) -> bool:
        return self._poisoned

    @property
    def poison_reason(self) -> str:
        return self._poison_reason

    @property
    def stopped_reason(self) -> Optional[str]:
        return self._stopped_reason

    @property
    def last_seq(self) -> int:
        return self._last_seq

    def _poison(self, reason: str) -> None:
        self._poisoned = True
        self._poison_reason = reason

    def _acquire_or_fail(self) -> None:
        if self._lock_owner is not None and self._lock_owner != threading.get_ident():
            if not _thread_is_alive(self._lock_owner):
                self._poison("LOCK_ABANDONED")
                raise BudgetPoisonedError("LOCK_ABANDONED")
        acquired = self._lock.acquire(timeout=5.0)
        if not acquired:
            self._poison("LOCK_TIMEOUT")
            raise BudgetPoisonedError("LOCK_TIMEOUT")
        self._lock_depth += 1
        if self._lock_depth == 1:
            self._lock_owner = threading.get_ident()
            self._lock_enters += 1
            try:
                self._ipc.acquire()
            except LedgerLockBlocked as exc:
                self._lock_depth -= 1
                self._lock_owner = None
                self._lock.release()
                self._poison("LOCK_TIMEOUT")
                raise BudgetPoisonedError(f"LOCK_TIMEOUT:{exc}") from exc
            try:
                self._reload_journal()
            except Exception:
                self._ipc.release()
                self._lock_depth -= 1
                self._lock_owner = None
                self._lock.release()
                raise

    def _release(self) -> None:
        if self._lock_depth <= 0:
            self._poison("LOCK_UNDERFLOW")
            raise BudgetPoisonedError("LOCK_UNDERFLOW")
        self._lock_depth -= 1
        if self._lock_depth == 0:
            try:
                self._ipc.release()
            finally:
                self._lock_owner = None
                self._lock_exits += 1
        self._lock.release()

    def _reload_journal(self) -> None:
        """Replace in-memory budget state with the journal currently on disk."""
        if not self.journal_path.exists():
            raise LedgerMissingBlocked("journal missing during locked reload")
        text = self.journal_path.read_text(encoding="utf-8")
        if text and any(not line.strip() for line in text.splitlines()):
            raise LedgerCorruptError("blank line in journal")
        self._last_seq = 0
        self._intents = []
        self._results_by_req = {}
        self._last_result_mono_ms = None
        self._stopped_reason = None
        self._anomaly_open = False
        seq = 0
        for idx, raw in enumerate([line for line in text.splitlines() if line.strip()], start=1):
            try:
                rec = json.loads(raw)
            except Exception as exc:
                raise LedgerCorruptError(f"partial or invalid journal line {idx}: {exc}") from exc
            if not isinstance(rec, dict) or rec.get("seq") != seq + 1:
                raise LedgerCorruptError(f"sequence mismatch at line {idx}")
            if rec.get("line_sha256") != _line_hash(rec):
                raise LedgerCorruptError(f"checksum mismatch at seq {rec.get('seq')}")
            seq = int(rec["seq"])
            self._ingest(rec)
        self._last_seq = seq
        if self._anomaly_open:
            self._poison("CLOCK_ANOMALY")

    def lock_health(self) -> Dict[str, object]:
        """Report whether the budget lock was left held. A mismatch means fail-closed."""
        return {
            "held": self._lock_depth > 0,
            "owner": self._lock_owner,
            "enters": self._lock_enters,
            "exits": self._lock_exits,
            "balanced": self._lock_enters == self._lock_exits and self._lock_depth == 0,
        }

    def _load(self) -> None:
        _assert_witness_separated(self.protected_root, self.ledger_dir)
        try:
            _witness_readable(self._paths)
        except InstallUnverifiedBlocked:
            raise
        if self._paths["block"].exists():
            raise LedgerMissingBlocked("permanent block is set; restore from backup before any TR")
        registry_exists = self._paths["registry"].exists()
        stamp_exists = self._paths["stamp"].exists()
        journal_exists = self.journal_path.exists()
        if registry_exists != stamp_exists:
            raise LedgerMissingBlocked("install witnesses disagree")
        if not registry_exists and not journal_exists and not self.header_path.exists():
            raise LedgerNotInitialized("no install record and no journal; refusing to create them")
        if not registry_exists:
            raise LedgerMissingBlocked("journal or header exists without an install record")
        if not journal_exists:
            _write_json_protected(
                self._paths["block"],
                {"reason": "JOURNAL_MISSING", "at_utc": _utc_iso(self.clock.wall())},
            )
            raise LedgerMissingBlocked("journal missing after install; permanent block")
        if not self.marker_path.exists():
            raise LedgerMissingBlocked("protection marker missing")
        if not self._paths["stamp"].exists():
            raise LedgerMissingBlocked("install stamp missing")
        try:
            registry_file = _read_json(self._paths["registry"])
            stamp = _read_json(self._paths["stamp"])
        except (OSError, json.JSONDecodeError, LedgerCorruptError) as exc:
            raise LedgerCorruptError(f"install record damaged: {exc}") from exc
        if stamp.get("integrity") != _stamp_integrity(stamp):
            raise LedgerCorruptError("install stamp integrity mismatch")
        recorded = _registry_read(self.registry_key)
        if recorded is None:
            raise InstallUnverifiedBlocked("windows install registry is missing")
        expected_ledger = canonical_ledger_path(self.ledger_dir)
        ids = {
            str(registry_file.get("install_id") or ""),
            str(stamp.get("install_id") or ""),
            str(recorded.get("install_id") or ""),
        }
        if "" in ids or len(ids) != 1:
            raise InstallUnverifiedBlocked("install id mismatch")
        paths = {
            str(registry_file.get("ledger_path") or registry_file.get("journal_dir") or ""),
            str(stamp.get("ledger_path") or ""),
            str(recorded.get("ledger_path") or ""),
            expected_ledger,
        }
        if len(paths) != 1:
            raise InstallUnverifiedBlocked("registered ledger path does not match this ledger")
        marker = _read_json(self.marker_path)
        if str(marker.get("install_id") or "") != next(iter(ids)):
            raise InstallUnverifiedBlocked("install marker id mismatch")
        if str(marker.get("ledger_path") or "") != expected_ledger:
            raise InstallUnverifiedBlocked("install marker ledger path mismatch")
        self._hold_until_mono_ms = int(marker.get("quiet_hold_until_mono_ms") or 0)
        self._hold_boot_id = str(marker.get("quiet_hold_boot_id") or "")

        text = self.journal_path.read_text(encoding="utf-8")
        if text and any(not line.strip() for line in text.splitlines()):
            raise LedgerCorruptError("blank line in journal")
        raw_lines = [line for line in text.splitlines() if line.strip()]
        seq = 0
        for idx, raw in enumerate(raw_lines, start=1):
            try:
                rec = json.loads(raw)
            except Exception as exc:
                raise LedgerCorruptError(f"partial or invalid journal line {idx}: {exc}") from exc
            if not isinstance(rec, dict) or rec.get("seq") != seq + 1:
                raise LedgerCorruptError(f"sequence mismatch at line {idx}")
            if rec.get("line_sha256") != _line_hash(rec):
                raise LedgerCorruptError(f"checksum mismatch at seq {rec.get('seq')}")
            seq = int(rec["seq"])
            self._ingest(rec)
        self._last_seq = seq
        self._rewrite_header()
        self._apply_boot_hold()
        self._apply_loaded_anomaly()

    def _ingest(self, rec: Dict[str, object]) -> None:
        rtype = rec.get("record_type")
        if rtype == "TR_INTENT":
            self._intents.append(
                IntentRecord(
                    seq=int(rec["seq"]),
                    request_id=str(rec["request_id"]),
                    stock_code=str(rec["stock_code"]),
                    call_class=str(rec["call_class"]),
                    attempt_no=int(rec["attempt_no"]),
                    wall_ts=float(rec["started_at_ts"]),
                    mono_ms=int(rec["started_monotonic_ms"]),
                    boot_id=str(rec["boot_id"]),
                    screen_no=str(rec["screen_no"]),
                    tr_code=str(rec["tr_code"]),
                    base_date=str(rec["base_date"]),
                    adjust_flag=str(rec["adjust_flag"]),
                    prev_next=int(rec["prev_next"]),
                )
            )
        elif rtype == "TR_RESULT":
            self._results_by_req[str(rec["request_id"])] = rec
            mono = rec.get("result_monotonic_ms")
            if isinstance(mono, int) and (self._last_result_mono_ms is None or mono > self._last_result_mono_ms):
                self._last_result_mono_ms = mono
        elif rtype == "STOP":
            self._stopped_reason = str(rec.get("stop_reason") or "UNKNOWN")
        elif rtype == "CLOCK_ANOMALY":
            self._anomaly_open = True
        elif rtype == "CLOCK_ANOMALY_ACK":
            self._anomaly_open = False

    def _rewrite_header(self) -> None:
        payload = {
            "last_seq": self._last_seq,
            "journal_file": self.JOURNAL_NAME,
            "rebuilt_from_journal": True,
        }
        _fsync_write_text(self.header_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _write_header_file(self, text: str) -> None:
        _fsync_write_text(self.header_path, text)

    def _apply_boot_hold(self) -> None:
        boot = self.clock.boot_id()
        if self._hold_boot_id == boot:
            return
        if not self._intents and self._hold_boot_id == "":
            return
        now_mono = int(self.clock.mono_ms())
        self._hold_boot_id = boot
        self._hold_until_mono_ms = now_mono + int(self.quiet_hold_sec * 1000)
        marker = _read_json(self.marker_path)
        marker["quiet_hold_boot_id"] = boot
        marker["quiet_hold_until_mono_ms"] = self._hold_until_mono_ms
        marker["reboot_hold_started_at_utc"] = _utc_iso(self.clock.wall())
        _write_json_protected(self.marker_path, marker)

    def _apply_loaded_anomaly(self) -> None:
        if self._anomaly_open:
            self._poison("CLOCK_ANOMALY")
            return
        self._raise_if_clock_anomaly(persist=True)

    def _raise_if_clock_anomaly(self, *, persist: bool) -> None:
        boot = self.clock.boot_id()
        now_mono = int(self.clock.mono_ms())
        now_wall = float(self.clock.wall())
        same_boot = [it for it in self._intents if it.boot_id == boot]
        if same_boot and now_mono < max(it.mono_ms for it in same_boot):
            self._persist_anomaly("monotonic clock moved backwards", persist)
            raise ClockAnomalyError("monotonic clock moved backwards")
        if self._intents and now_wall + WALL_BACKWARD_TOLERANCE_SEC < max(it.wall_ts for it in self._intents):
            self._persist_anomaly("wall clock moved backwards", persist)
            raise ClockAnomalyError("wall clock moved backwards")

    def _persist_anomaly(self, detail: str, persist: bool) -> None:
        self._poison("CLOCK_ANOMALY")
        if not persist or self._anomaly_open:
            self._anomaly_open = True
            return
        self._anomaly_open = True
        try:
            self._append_raw(
                {
                    "record_type": "CLOCK_ANOMALY",
                    "detail": detail,
                    "observed_at_utc": _utc_iso(self.clock.wall()),
                    "observed_monotonic_ms": int(self.clock.mono_ms()),
                    "boot_id": self.clock.boot_id(),
                    "counts_toward_budget": "N",
                }
            )
        except Exception:
            self._poison("CLOCK_ANOMALY")

    def _append_raw(self, payload: Dict[str, object]) -> Dict[str, object]:
        rec = dict(payload)
        rec["seq"] = self._last_seq + 1
        rec["line_sha256"] = _line_hash(rec)
        line = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        try:
            _fsync_append_line(self.journal_path, line)
        except Exception:
            self._poison("JOURNAL_WRITE_FAILED")
            raise
        self._last_seq = int(rec["seq"])
        self._ingest(rec)
        try:
            self._mirror_backup()
        except Exception:
            self._poison("BACKUP_FAILED")
            raise
        try:
            self._write_header_file(
                json.dumps(
                    {"last_seq": self._last_seq, "journal_file": self.JOURNAL_NAME},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except Exception:
            self._poison("HEADER_WRITE_FAILED")
            raise
        return rec

    def _mirror_backup(self) -> None:
        text = self.journal_path.read_text(encoding="utf-8")
        _fsync_write_text(self._paths["backup"], text)

    def rolling_counts(self, now_mono_ms: Optional[int] = None) -> Dict[str, int]:
        now = int(self.clock.mono_ms()) if now_mono_ms is None else int(now_mono_ms)
        boot = self.clock.boot_id()

        def inside(window_ms: int) -> int:
            return sum(
                1
                for it in self._intents
                if it.boot_id == boot and 0 <= now - it.mono_ms < window_ms
            )

        return {"1s": inside(1000), "60s": inside(60_000), "3600s": inside(3_600_000)}

    def attempts_for_stock(self, stock_code: str, base_date: str) -> int:
        return sum(1 for it in self._intents if it.stock_code == stock_code and it.base_date == base_date)

    def missing_result_request_ids(self) -> List[str]:
        return [it.request_id for it in self._intents if it.request_id not in self._results_by_req]

    def quiet_hold_active(self) -> bool:
        return int(self.clock.mono_ms()) < int(self._hold_until_mono_ms) and self.clock.boot_id() == self._hold_boot_id

    def _sync_boot(self) -> None:
        if self.clock.boot_id() != self._hold_boot_id:
            self._apply_boot_hold()

    def required_wait_seconds(self) -> float:
        self._sync_boot()
        now = int(self.clock.mono_ms())
        waits = [0.0]
        if self.quiet_hold_active():
            waits.append(max(0.0, (int(self._hold_until_mono_ms) - now) / 1000.0))
        boot = self.clock.boot_id()
        same = [it for it in self._intents if it.boot_id == boot]
        counts = self.rolling_counts(now)

        def until_drop(window_ms: int) -> float:
            ages = [now - it.mono_ms for it in same if 0 <= now - it.mono_ms < window_ms]
            if not ages:
                return 0.0
            return max(0.0, (window_ms - max(ages)) / 1000.0)

        if counts["1s"] >= self.max_per_second:
            waits.append(until_drop(1000))
        if counts["60s"] >= self.max_per_minute:
            waits.append(until_drop(60_000))
        if counts["3600s"] >= self.max_per_hour:
            waits.append(until_drop(3_600_000))
        if self._last_result_mono_ms is not None:
            gap = self.min_interval_sec - (now - self._last_result_mono_ms) / 1000.0
            if gap > 0:
                waits.append(gap)
        return max(waits)

    def can_issue_now(self, stock_code: str, base_date: str) -> Tuple[bool, str]:
        self._acquire_or_fail()
        try:
            return self._can_issue_now_unlocked(stock_code, base_date)
        finally:
            self._release()

    def _can_issue_now_unlocked(self, stock_code: str, base_date: str) -> Tuple[bool, str]:
        self._sync_boot()
        if self._poisoned:
            return False, f"POISONED:{self._poison_reason}"
        try:
            self._raise_if_clock_anomaly(persist=True)
        except ClockAnomalyError as exc:
            return False, f"CLOCK_ANOMALY:{exc}"
        if self._stopped_reason is not None:
            return False, f"STOPPED:{self._stopped_reason}"
        if self.quiet_hold_active():
            return False, "QUIET_HOLD"
        if self.attempts_for_stock(stock_code, base_date) >= self.max_attempts_per_stock:
            return False, "MAX_ATTEMPTS_REACHED"
        counts = self.rolling_counts()
        if counts["3600s"] >= self.max_per_hour:
            return False, f"HOUR_LIMIT:{counts['3600s']}/{self.max_per_hour}"
        if counts["60s"] >= self.max_per_minute:
            return False, f"MINUTE_LIMIT:{counts['60s']}/{self.max_per_minute}"
        if counts["1s"] >= self.max_per_second:
            return False, f"SECOND_LIMIT:{counts['1s']}/{self.max_per_second}"
        if self._last_result_mono_ms is not None:
            if int(self.clock.mono_ms()) - self._last_result_mono_ms < int(self.min_interval_sec * 1000):
                return False, "MIN_INTERVAL_WAIT"
        return True, "OK"

    def record_intent(
        self,
        *,
        request_id: str,
        stock_code: str,
        base_date: str,
        adjust_flag: str,
        screen_no: str,
        tr_code: str,
        call_class: str,
        prev_next: int = 0,
        parent_request_id: Optional[str] = None,
    ) -> IntentRecord:
        self._acquire_or_fail()
        try:
            return self._record_intent_unlocked(
                request_id=request_id,
                stock_code=stock_code,
                base_date=base_date,
                adjust_flag=adjust_flag,
                screen_no=screen_no,
                tr_code=tr_code,
                call_class=call_class,
                prev_next=prev_next,
                parent_request_id=parent_request_id,
            )
        finally:
            self._release()

    def commit_intent_and_call(self, ocx_call: Callable[[], Any], **intent_kwargs: Any) -> Tuple[IntentRecord, Any]:
        """Hold the budget lock from the intent record through the OCX call."""
        self._acquire_or_fail()
        try:
            record = self._record_intent_unlocked(**intent_kwargs)
            try:
                result = ocx_call()
            except Exception as exc:
                if exc.__class__.__name__ != "DailyGuardViolation":
                    self._poison("OCX_CALL_UNCLEAR")
                raise
            return record, result
        finally:
            self._release()

    def _record_intent_unlocked(
        self,
        *,
        request_id: str,
        stock_code: str,
        base_date: str,
        adjust_flag: str,
        screen_no: str,
        tr_code: str,
        call_class: str,
        prev_next: int = 0,
        parent_request_id: Optional[str] = None,
    ) -> IntentRecord:
        if self._poisoned:
            raise BudgetPoisonedError(self._poison_reason or "POISONED")
        if call_class not in ("INITIAL", "RETRY", "CONTINUATION"):
            raise ValueError(f"Invalid call_class: {call_class}")
        if any(it.request_id == request_id for it in self._intents):
            raise LedgerCorruptError(f"duplicate request_id {request_id}")
        if any(
            it.stock_code == stock_code and it.request_id not in self._results_by_req for it in self._intents
        ):
            raise RateLimitExceededError("INFLIGHT_DUPLICATE")
        ok, reason = self._can_issue_now_unlocked(stock_code, base_date)
        if not ok:
            if reason == "QUIET_HOLD":
                raise QuietHoldError(reason)
            if reason.startswith("CLOCK_ANOMALY") or reason.startswith("POISONED"):
                raise BudgetPoisonedError(reason)
            raise RateLimitExceededError(reason)
        attempt_no = self.attempts_for_stock(stock_code, base_date) + 1
        wall = float(self.clock.wall())
        mono = int(self.clock.mono_ms())
        self._append_raw(
            {
                "record_type": "TR_INTENT",
                "request_id": request_id,
                "parent_request_id": parent_request_id or "",
                "call_class": call_class,
                "stock_code": stock_code,
                "base_date": base_date,
                "adjust_flag": adjust_flag,
                "prev_next": int(prev_next),
                "attempt_no": attempt_no,
                "screen_no": screen_no,
                "tr_code": tr_code,
                "started_at_ts": wall,
                "started_monotonic_ms": mono,
                "boot_id": self.clock.boot_id(),
                "request_started_at_utc": _utc_iso(wall),
                "counts_toward_budget": "Y",
            }
        )
        return self._intents[-1]

    def record_result(
        self,
        *,
        request_id: str,
        fetch_status: str,
        comm_rq_return: Optional[int] = None,
        fail_reason: str = "",
        repeat_cnt: int = 0,
        prev_next_received: str = "0",
        msg_category: str = "",
    ) -> Dict[str, object]:
        self._acquire_or_fail()
        try:
            return self._record_result_unlocked(
                request_id=request_id,
                fetch_status=fetch_status,
                comm_rq_return=comm_rq_return,
                fail_reason=fail_reason,
                repeat_cnt=repeat_cnt,
                prev_next_received=prev_next_received,
                msg_category=msg_category,
            )
        finally:
            self._release()

    def _record_result_unlocked(
        self,
        *,
        request_id: str,
        fetch_status: str,
        comm_rq_return: Optional[int] = None,
        fail_reason: str = "",
        repeat_cnt: int = 0,
        prev_next_received: str = "0",
        msg_category: str = "",
    ) -> Dict[str, object]:
        if self._poisoned and self._poison_reason == "HEADER_WRITE_FAILED":
            raise BudgetPoisonedError(self._poison_reason)
        wall = float(self.clock.wall())
        return self._append_raw(
            {
                "record_type": "TR_RESULT",
                "request_id": request_id,
                "comm_rq_return": comm_rq_return,
                "fetch_status": fetch_status,
                "fail_reason": fail_reason,
                "repeat_cnt": int(repeat_cnt),
                "prev_next_received": str(prev_next_received),
                "msg_category": msg_category,
                "result_recorded_at_ts": wall,
                "result_monotonic_ms": int(self.clock.mono_ms()),
                "result_recorded_at_utc": _utc_iso(wall),
                "counts_toward_budget": "N",
            }
        )

    def record_stop(self, stop_reason: str, process_scan: str = "CLEAN") -> Dict[str, object]:
        self._acquire_or_fail()
        try:
            return self._append_raw(
            {
                "record_type": "STOP",
                "stop_reason": stop_reason,
                "process_scan": process_scan,
                "observed_at_utc": _utc_iso(self.clock.wall()),
                "counts_toward_budget": "N",
            }
        )
        finally:
            self._release()

    def acknowledge_clock_anomaly(self, confirmed: bool) -> None:
        """Explicit operator acknowledgement. Does not delete call history."""
        self._acquire_or_fail()
        try:
            self._acknowledge_clock_anomaly_unlocked(confirmed)
        finally:
            self._release()

    def _acknowledge_clock_anomaly_unlocked(self, confirmed: bool) -> None:
        if not confirmed:
            raise ConfirmationRequired("clock anomaly acknowledgement requires confirmed=True")
        if self._poison_reason != "CLOCK_ANOMALY":
            raise BudgetError("no open clock anomaly")
        self._append_raw(
            {
                "record_type": "CLOCK_ANOMALY_ACK",
                "observed_at_utc": _utc_iso(self.clock.wall()),
                "counts_toward_budget": "N",
            }
        )
        self._poisoned = False
        self._poison_reason = ""
        self._anomaly_open = False


def interpret_open_process(handle: int, err: int) -> bool:
    """Access denied means the PID may still be alive. Do not treat it as dead."""
    if handle:
        return True
    if err == 5:
        return True
    return False


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))
            err = ctypes.get_last_error()
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
            return interpret_open_process(int(handle or 0), int(err))
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class ExclusiveSessionLock:
    """File lock for duplicate collectors. Access-denied on the holder PID does not steal it."""

    def __init__(self, lock_path: Path, pid_alive_fn: Callable[[int], bool] = _pid_is_alive) -> None:
        self.lock_path = Path(lock_path)
        self._pid_alive = pid_alive_fn
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                existing = json.loads(self.lock_path.read_text(encoding="utf-8"))
                old_pid = int(existing.get("pid", 0))
            except Exception as exc:
                raise ProcessExclusionError(f"Lock file exists and is unreadable: {self.lock_path}") from exc
            if old_pid and self._pid_alive(old_pid):
                raise ProcessExclusionError(f"Duplicate collector blocked: lock held by live PID {old_pid}")
            try:
                self.lock_path.unlink()
            except OSError as exc:
                raise ProcessExclusionError(f"Failed to clear stale lock: {exc}") from exc
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(self.lock_path), flags)
        except FileExistsError as exc:
            raise ProcessExclusionError("Duplicate collector blocked (concurrent lock race)") from exc
        try:
            os.write(fd, json.dumps({"pid": os.getpid(), "started_at_utc": _utc_iso(time.time())}).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        self._acquired = True

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            if self.lock_path.exists():
                self.lock_path.unlink()
        finally:
            self._acquired = False

    def __enter__(self) -> "ExclusiveSessionLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


_MODULE_ATTRS = ("ModuleName", "module_name", "name", "filename", "module_path", "path")


def _module_texts(item: object) -> Optional[List[str]]:
    """Extract module identity strings. None means the shape is not evidence."""
    if item is None:
        return None
    if isinstance(item, (str, PurePath)):
        text = str(item).strip()
        return [text] if text else None
    if isinstance(item, dict):
        found = [str(item.get(key)).strip() for key in _MODULE_ATTRS if item.get(key)]
        return found or None
    found = []
    saw_attr = False
    for key in _MODULE_ATTRS:
        if hasattr(item, key):
            saw_attr = True
            value = getattr(item, key)
            if value:
                found.append(str(value).strip())
    if found:
        return found
    if saw_attr:
        return None
    return None


def _normalize_modules(modules: object) -> Optional[List[str]]:
    """Return module name/path strings, or None when the shape is not evidence."""
    if modules is None:
        return None
    if isinstance(modules, (str, PurePath, dict)) or not isinstance(modules, (list, tuple)):
        return _module_texts(modules)
    names: List[str] = []
    for item in modules:
        texts = _module_texts(item)
        if texts is None:
            return None
        names.extend(texts)
    if not any(name.strip() for name in names):
        return None
    return names


def _thread_is_alive(ident: int) -> bool:
    return any(thread.ident == ident and thread.is_alive() for thread in threading.enumerate())


def classify_process_snapshot(
    rows: Sequence[Dict[str, object]],
    self_pid: int,
) -> Tuple[str, List[str], Dict[str, object]]:
    """Classify a process snapshot. Uninspectable rows are UNKNOWN, never CLEAN."""
    unknown: List[str] = []
    hits: List[str] = []
    inspected: List[int] = []
    for row in rows:
        try:
            pid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            unknown.append("unreadable")
            continue
        if pid == self_pid:
            continue
        err = row.get("inspect_error")
        modules = _normalize_modules(row.get("modules"))
        if err or modules is None:
            unknown.append(str(pid))
            continue
        inspected.append(pid)
        name = str(row.get("name") or "").lower()
        path = str(row.get("path") or "").lower()
        cmdline = str(row.get("cmdline") or "").lower()
        module_blob = " ".join(part.lower() for part in modules)
        if any(needle in module_blob or needle in path or needle in name for needle in OCX_MODULE_NEEDLES):
            hits.append("OTHER_OCX")
        if name == "koastudiosa.exe" or path.endswith("\\koastudiosa.exe") or path.endswith("/koastudiosa.exe"):
            hits.append("KOA_STUDIO")
        if "python" in name and "main.py" in cmdline:
            hits.append("MAIN_PY")
        if name in KNOWN_OCX_EXE_NAMES:
            hits.append("OTHER_OCX")
    evidence = {"pids": inspected, "self_pid": self_pid, "unknown_pids": list(unknown)}
    if unknown:
        return "UNKNOWN", ["UNINSPECTABLE:" + ",".join(unknown)], evidence
    if "MAIN_PY" in hits:
        return "MAIN_PY", sorted(set(hits)), evidence
    if "KOA_STUDIO" in hits:
        return "KOA_STUDIO", sorted(set(hits)), evidence
    if "OTHER_OCX" in hits:
        return "OTHER_OCX", sorted(set(hits)), evidence
    basis = f"CLEAN_BASIS:inspected={len(inspected)};self_excluded={self_pid};no_khopenapi"
    return "CLEAN", [basis], evidence


def default_process_scanner(self_pid: Optional[int] = None) -> Tuple[str, List[str]]:
    """List processes and their modules. Any inspection failure returns UNKNOWN."""
    pid = os.getpid() if self_pid is None else int(self_pid)
    if os.name != "nt":
        return "UNKNOWN", ["NON_WINDOWS_UNVERIFIED"]
    script = (
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "$err=$null; $mods=$null; "
        "try { $mods=@(Get-Process -Id $_.ProcessId -Module -ErrorAction Stop | "
        "Select-Object -ExpandProperty ModuleName) } catch { $err=$_.Exception.Message }; "
        "[pscustomobject]@{pid=$_.ProcessId; name=$_.Name; path=$_.ExecutablePath; "
        "cmdline=$_.CommandLine; modules=$mods; inspect_error=$err} } | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        return "UNKNOWN", [f"SCAN_EXCEPTION:{exc}"], {}
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return "UNKNOWN", ["SCAN_FAILED"], {}
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return "UNKNOWN", ["SCAN_PARSE_FAILED"], {}
    if isinstance(data, dict):
        data = [data]
    status, rules, evidence = classify_process_snapshot(data, pid)
    return status, rules, evidence  # type: ignore[return-value]


def _normalize_scan_result(result: object) -> Tuple[str, List[str], Dict[str, object]]:
    if not isinstance(result, tuple) or len(result) < 2:
        return "UNKNOWN", ["SCAN_SHAPE"], {}
    status = str(result[0])
    rules = list(result[1]) if isinstance(result[1], (list, tuple)) else [str(result[1])]
    evidence = result[2] if len(result) > 2 and isinstance(result[2], dict) else {}
    return status, [str(rule) for rule in rules], evidence


def _append_scan_audit(
    audit_path: Optional[Path],
    *,
    stage: str,
    status: str,
    rules: List[str],
    evidence: Dict[str, object],
) -> None:
    if audit_path is None:
        return
    _fsync_append_line(
        Path(audit_path),
        json.dumps(
            {
                "stage": stage,
                "status": status,
                "rules": rules,
                "pids": evidence.get("pids", []),
                "unknown_pids": evidence.get("unknown_pids", []),
                "self_pid": evidence.get("self_pid"),
                "at_utc": _utc_iso(time.time()),
            },
            ensure_ascii=False,
        ),
    )


def ensure_exclusive_environment(
    scanner: Callable[..., object] = default_process_scanner,
    *,
    audit_path: Optional[Path] = None,
    stage: str = "COLLECT",
) -> None:
    """Block unless the scan result is CLEAN and states why."""
    try:
        status, rules, evidence = _normalize_scan_result(scanner())
    except Exception as exc:
        status, rules, evidence = "UNKNOWN", [f"SCAN_EXCEPTION:{exc}"], {}
    if status == "CLEAN" and not any(rule.startswith("CLEAN_BASIS:") for rule in rules):
        status = "UNKNOWN"
        rules = ["MISSING_CLEAN_BASIS", *rules]
    _append_scan_audit(audit_path, stage=stage, status=status, rules=rules, evidence=evidence)
    if status != "CLEAN":
        raise ProcessExclusionError(f"Execution blocked by process exclusion: {status} ({rules})")

## tools/daily_collector/config.py

Original path: C:\cursorAI_work\tools\daily_collector\config.py
File name: config.py

"""Configuration constants for the standalone opt10081 daily-bar collector.

TRADING_VALUE_UNIT is a PROVISIONAL assumption ("KRW") until confirmed by an
official Kiwoom statement or verified response. Original raw strings are never
overwritten, so recalculation only requires changing the unit multiplier.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

DATA_SOURCE_KIWOOM_OPT10081 = "KIWOOM_OCX_OPT10081"

ALLOWED_TR_CODE = "opt10081"
ALLOWED_RQ_NAME = "주식일봉차트조회"
ALLOWED_INPUT_KEYS: Tuple[str, ...] = ("종목코드", "기준일자", "수정주가구분")
ALLOWED_ADJUST_FLAGS: Tuple[str, ...] = ("0", "1")

# KOA Studio multi-data output fields (D8.4 USER_REPORTED_KOA_SCREEN).
# Actual OCX field names remain NOT_VERIFIED until a real response is observed.
KOA_OUTPUT_FIELDS: Tuple[str, ...] = (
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

# Provisional trading-value unit setting (D9 requirement).
# Change TRADING_VALUE_UNIT to "THOUSAND_KRW" or "MILLION_KRW" to recalculate
# trading_value_assumed_krw from preserved trading_value_raw without re-fetching.
TRADING_VALUE_UNIT = "KRW"
TRADING_VALUE_UNIT_STATUS = "PROVISIONAL"
TRADING_VALUE_UNIT_MULTIPLIERS = {
    "KRW": 1,
    "THOUSAND_KRW": 1_000,
    "MILLION_KRW": 1_000_000,
}

# Screen number band reserved away from main.py (0101/0404/9001/9051) and Stage2C (8101/8102).
SCREEN_NO_START = 7101
SCREEN_NO_END = 7150

# D8.2 conservative rolling rate-limit caps.
MIN_INTERVAL_AFTER_RESPONSE_SEC = 1.5
MAX_CALLS_PER_SECOND = 1
MAX_CALLS_PER_MINUTE = 40
MAX_CALLS_PER_HOUR = 250
MAX_ATTEMPTS_PER_STOCK = 3

# Mock server flag returned by GetLoginInfo("GetServerGubun").
MOCK_SERVER_GUBUN = "1"

# Default target stock for Stage3.3D-9 development/testing.
DEFAULT_SINGLE_STOCK_CODE = "005930"
DEFAULT_TARGET_TRADING_DAYS = 20

# Default storage root (under gitignored data/).
DEFAULT_STORAGE_ROOT = Path("data") / "daily_bars"


@dataclass(frozen=True)
class DailyCollectorConfig:
    storage_root: Path = DEFAULT_STORAGE_ROOT
    trading_value_unit: str = TRADING_VALUE_UNIT
    trading_value_unit_status: str = TRADING_VALUE_UNIT_STATUS
    min_interval_sec: float = MIN_INTERVAL_AFTER_RESPONSE_SEC
    max_per_second: int = MAX_CALLS_PER_SECOND
    max_per_minute: int = MAX_CALLS_PER_MINUTE
    max_per_hour: int = MAX_CALLS_PER_HOUR
    max_attempts_per_stock: int = MAX_ATTEMPTS_PER_STOCK
    target_trading_days: int = DEFAULT_TARGET_TRADING_DAYS
    allow_continuation: bool = False
    tr_timeout_sec: float = 15.0
    screen_start: int = SCREEN_NO_START
    screen_end: int = SCREEN_NO_END
    require_mock_server: bool = True
    first_run_quiet_hold_sec: float = 3600.0
    protected_root: Optional[Path] = None
    registry_key: Optional[str] = None

    def resolved_registry_key(self) -> str:
        if self.registry_key:
            return str(self.registry_key)
        return r"Software\CursorAI\DailyCollector"

    @property
    def db_path(self) -> Path:
        return self.storage_root / "daily_bars.db"

    @property
    def raw_dir(self) -> Path:
        return self.storage_root / "raw"

    @property
    def exports_dir(self) -> Path:
        return self.storage_root / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.storage_root / "logs"

    @property
    def state_dir(self) -> Path:
        return self.storage_root / "state"

    def resolved_protected_root(self) -> Path:
        from .call_budget import default_protected_root

        if self.protected_root is not None:
            return Path(self.protected_root)
        return default_protected_root()

    @property
    def install_marker_path(self) -> Path:
        return self.resolved_protected_root() / "witness_a" / "install_marker.json"

    @property
    def scan_audit_path(self) -> Path:
        return self.resolved_protected_root() / "witness_b" / "scan_audit.jsonl"

    @property
    def ledger_dir(self) -> Path:
        return self.state_dir / "rate_ledger"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "openapi_session.lock"

    def unit_multiplier(self) -> int:
        if self.trading_value_unit not in TRADING_VALUE_UNIT_MULTIPLIERS:
            raise ValueError(f"Unsupported trading_value_unit: {self.trading_value_unit}")
        return TRADING_VALUE_UNIT_MULTIPLIERS[self.trading_value_unit]

    def ensure_dirs(self) -> None:
        for d in (
            self.storage_root,
            self.raw_dir,
            self.exports_dir,
            self.logs_dir,
            self.state_dir,
            self.ledger_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

## tools/daily_collector/daily_collector.py

Original path: C:\cursorAI_work\tools\daily_collector\daily_collector.py
File name: daily_collector.py

"""Standalone opt10081 daily-bar collector orchestrating Guard, Budget, Parser, Validator, and Storage.

Works identically with Fake/Mock OCX (unit tests) or a real Kiwoom OCX (only when
explicitly approved and constructed outside this module). Never imports main.py,
TradingEngine, order_safety.py, or Stage2C Guard.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .call_budget import (
    BudgetPoisonedError,
    ExclusiveSessionLock,
    PersistentCallBudget,
    QuietHoldError,
    RateLimitExceededError,
    SystemClock,
    default_process_scanner,
    ensure_exclusive_environment,
)
from .config import (
    ALLOWED_RQ_NAME,
    ALLOWED_TR_CODE,
    DATA_SOURCE_KIWOOM_OPT10081,
    KOA_OUTPUT_FIELDS,
    DailyCollectorConfig,
)
from .daily_guard import DailyBarGuard
from .daily_parser import ParsedDailyBar, parse_opt10081_rows
from .daily_storage import DailyBarStorage
from .daily_validator import ValidationReport, validate_daily_bars

# Error codes that must NOT be retried (D8.2).
NON_RETRYABLE_TR_ERRORS = frozenset({-202, -203, -500})
# Error codes that halt the entire run immediately without auto-restart (D8.2).
HARD_STOP_TR_ERRORS = frozenset({-209})


@dataclass
class StockCollectionResult:
    stock_code: str
    base_date: str
    status: str  # OK | EMPTY | FETCH_FAILED_FINAL | STOPPED_RATE_LIMIT | BUDGET_DEFERRED | PARSE_ERROR
    attempts_used: int
    bars: List[ParsedDailyBar] = field(default_factory=list)
    validation: Optional[ValidationReport] = None
    storage_stats: Dict[str, int] = field(default_factory=dict)
    fail_reason: str = ""
    request_ids: List[str] = field(default_factory=list)


class DailyBarCollector:
    """Independent opt10081 daily-bar collector."""

    def __init__(
        self,
        *,
        gateway: Any,
        config: DailyCollectorConfig,
        allowed_stock_codes: List[str],
        fixed_adjust_flag: str = "1",
        budget: Optional[PersistentCallBudget] = None,
        storage: Optional[DailyBarStorage] = None,
        process_scanner: Callable[[], Tuple[str, List[str]]] = default_process_scanner,
        clock: Any = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        pump_events_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self._fixed_adjust_flag = fixed_adjust_flag
        self._clock = clock or SystemClock()
        self._sleep = sleep_fn
        self._pump_events = pump_events_fn
        self._process_scanner = process_scanner

        ensure_exclusive_environment(
            process_scanner,
            audit_path=self.config.scan_audit_path,
            stage="COLLECTOR_START",
        )
        self.budget = budget or PersistentCallBudget(
            self.config.ledger_dir,
            protected_root=self.config.resolved_protected_root(),
            registry_key=self.config.resolved_registry_key(),
            min_interval_sec=self.config.min_interval_sec,
            max_per_second=self.config.max_per_second,
            max_per_minute=self.config.max_per_minute,
            max_per_hour=self.config.max_per_hour,
            max_attempts_per_stock=self.config.max_attempts_per_stock,
            quiet_hold_sec=self.config.first_run_quiet_hold_sec,
            clock=self._clock,
        )
        self.storage = storage or DailyBarStorage(self.config.storage_root)
        self.guard = DailyBarGuard(
            gateway,
            self.budget,
            allowed_stock_codes,
            fixed_adjust_flag=fixed_adjust_flag,
            allow_continuation=self.config.allow_continuation,
            require_mock_server=self.config.require_mock_server,
            screen_start=self.config.screen_start,
            screen_end=self.config.screen_end,
            process_scanner=process_scanner,
            audit_path=self.config.scan_audit_path,
        )

        self._pending_tr: Optional[Dict[str, Any]] = None
        self._last_msg_category: str = ""
        self.guard.bind_events(self._on_receive_tr_data, self._on_receive_msg)

    def use_process_scanner(self, scanner: Callable[[], Tuple[str, List[str]]]) -> None:
        self._process_scanner = scanner
        self.guard.set_process_scanner(scanner)

    def _on_receive_msg(self, screen_no: str, rq_name: str, tr_code: str, msg: str) -> None:
        # Store category only; never log raw message text (may contain account info).
        text = str(msg or "")
        if "제한" in text or "과부하" in text:
            self._last_msg_category = "RATE_MESSAGE"
        elif "오류" in text or "실패" in text:
            self._last_msg_category = "TR_ERROR_MSG"
        else:
            self._last_msg_category = "INFO_MSG"

    def _on_receive_tr_data(
        self,
        screen_no: str,
        rq_name: str,
        tr_code: str,
        record_name: str,
        prev_next: str,
        *_extra: Any,
    ) -> None:
        if self._pending_tr is None:
            return
        self.guard.enter_tr_response(tr_code)
        try:
            cnt = self.guard.get_repeat_cnt(tr_code, rq_name)
            rows: List[Dict[str, str]] = []
            for i in range(cnt):
                row: Dict[str, str] = {}
                for field_name in KOA_OUTPUT_FIELDS:
                    row[field_name] = self.guard.get_comm_data(tr_code, rq_name, i, field_name)
                rows.append(row)
            self._pending_tr["received"] = True
            self._pending_tr["repeat_cnt"] = cnt
            self._pending_tr["prev_next"] = str(prev_next or "0").strip()
            self._pending_tr["rows"] = rows
        finally:
            self.guard.exit_tr_response()

    def _wait_for_tr_response(self, timeout_sec: float) -> bool:
        deadline = self._clock() + timeout_sec
        while self._pending_tr is not None and not self._pending_tr["received"]:
            if self._clock() >= deadline:
                return False
            if self._pump_events is not None:
                self._pump_events(0.05)
            else:
                self._sleep(0.01)
        return self._pending_tr is not None and bool(self._pending_tr["received"])

    def collect_stock(
        self,
        stock_code: str,
        base_date: str,
        *,
        stock_name: str = "",
        wait_for_budget: bool = False,
        official_trading_calendar: Optional[List[str]] = None,
    ) -> StockCollectionResult:
        """Collect daily bars for one stock under exclusive lock, process scan, Guard, and Budget."""
        ensure_exclusive_environment(
            self._process_scanner,
            audit_path=self.config.scan_audit_path,
            stage="COLLECT",
        )
        with ExclusiveSessionLock(self.config.lock_file):
            return self._collect_stock_locked(
                stock_code=stock_code,
                base_date=base_date,
                stock_name=stock_name,
                wait_for_budget=wait_for_budget,
                official_trading_calendar=official_trading_calendar,
            )

    def _collect_stock_locked(
        self,
        *,
        stock_code: str,
        base_date: str,
        stock_name: str,
        wait_for_budget: bool,
        official_trading_calendar: Optional[List[str]],
    ) -> StockCollectionResult:
        request_ids: List[str] = []
        all_raw_rows: List[Dict[str, str]] = []
        prev_next_arg = 0
        parent_req_id: Optional[str] = None
        call_class = "INITIAL"
        attempts_used = 0

        while True:
            ensure_exclusive_environment(
                self._process_scanner,
                audit_path=self.config.scan_audit_path,
                stage="COLLECT",
            )
            ok, reason = self.budget.can_issue_now(stock_code, base_date)
            if not ok:
                if reason.startswith("STOPPED:") or reason.startswith("POISONED") or reason.startswith("CLOCK_ANOMALY"):
                    status = "CLOCK_ANOMALY" if "CLOCK_ANOMALY" in reason else "STOPPED_RATE_LIMIT"
                    if reason.startswith("POISONED"):
                        status = "POISONED" if "CLOCK_ANOMALY" not in reason else "CLOCK_ANOMALY"
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status=status,
                        attempts_used=attempts_used,
                        fail_reason=reason,
                        request_ids=request_ids,
                    )
                if reason == "QUIET_HOLD" and not wait_for_budget:
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status="QUIET_HOLD",
                        attempts_used=attempts_used,
                        fail_reason=reason,
                        request_ids=request_ids,
                    )
                if reason.startswith("MAX_ATTEMPTS_REACHED"):
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status="FETCH_FAILED_FINAL",
                        attempts_used=attempts_used,
                        fail_reason=reason,
                        request_ids=request_ids,
                    )
                if not wait_for_budget:
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status="BUDGET_DEFERRED",
                        attempts_used=attempts_used,
                        fail_reason=reason,
                        request_ids=request_ids,
                    )
                wait_sec = max(self.budget.required_wait_seconds(), 0.01)
                self._sleep(wait_sec)
                continue

            req_id = f"req-{uuid.uuid4().hex[:12]}"
            request_ids.append(req_id)
            self._last_msg_category = ""
            self._pending_tr = {
                "request_id": req_id,
                "received": False,
                "repeat_cnt": 0,
                "prev_next": "0",
                "rows": [],
            }

            self.guard.set_input_value("종목코드", stock_code)
            self.guard.set_input_value("기준일자", base_date)
            self.guard.set_input_value("수정주가구분", self._fixed_adjust_flag)

            try:
                ret, _screen_no = self.guard.comm_rq_opt10081(
                    request_id=req_id,
                    rq_name=ALLOWED_RQ_NAME,
                    tr_code=ALLOWED_TR_CODE,
                    prev_next=prev_next_arg,
                    call_class=call_class,
                    parent_request_id=parent_req_id,
                )
            except QuietHoldError as exc:
                self._pending_tr = None
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status="QUIET_HOLD",
                    attempts_used=attempts_used,
                    fail_reason=str(exc),
                    request_ids=request_ids,
                )
            except BudgetPoisonedError as exc:
                self._pending_tr = None
                status = "CLOCK_ANOMALY" if "CLOCK_ANOMALY" in str(exc) else "POISONED"
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status=status,
                    attempts_used=attempts_used,
                    fail_reason=str(exc),
                    request_ids=request_ids,
                )
            except RateLimitExceededError as exc:
                self._pending_tr = None
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status="BUDGET_DEFERRED",
                    attempts_used=attempts_used,
                    fail_reason=str(exc),
                    request_ids=request_ids,
                )

            attempts_used += 1

            # Check CommRqData return value (0 = accepted; negative = error).
            if ret in HARD_STOP_TR_ERRORS or self._last_msg_category == "RATE_MESSAGE":
                self.budget.record_result(
                    request_id=req_id,
                    fetch_status="QUERY_RESTRICTED",
                    comm_rq_return=ret,
                    fail_reason=f"TR_RETURN_{ret}",
                    msg_category=self._last_msg_category or "RATE_MESSAGE",
                )
                self.budget.record_stop("RATE_MESSAGE")
                self._pending_tr = None
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status="STOPPED_RATE_LIMIT",
                    attempts_used=attempts_used,
                    fail_reason=f"TR_RETURN_{ret}",
                    request_ids=request_ids,
                )

            if ret in NON_RETRYABLE_TR_ERRORS:
                status = "EMPTY" if ret == -203 else "FETCH_FAILED_FINAL"
                self.budget.record_result(
                    request_id=req_id,
                    fetch_status=status,
                    comm_rq_return=ret,
                    fail_reason=f"TR_RETURN_{ret}",
                    msg_category=self._last_msg_category,
                )
                self._pending_tr = None
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status=status,
                    attempts_used=attempts_used,
                    fail_reason=f"TR_RETURN_{ret}",
                    request_ids=request_ids,
                )

            if ret < 0:
                self.budget.record_result(
                    request_id=req_id,
                    fetch_status="RATE_LIMITED" if ret == -200 else "TR_ERROR",
                    comm_rq_return=ret,
                    fail_reason=f"TR_RETURN_{ret}",
                    msg_category=self._last_msg_category,
                )
                self._pending_tr = None
                parent_req_id = req_id
                call_class = "RETRY"
                if self.budget.attempts_for_stock(stock_code, base_date) >= self.config.max_attempts_per_stock:
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status="FETCH_FAILED_FINAL",
                        attempts_used=attempts_used,
                        fail_reason=f"TR_RETURN_{ret}",
                        request_ids=request_ids,
                    )
                if wait_for_budget:
                    self._sleep(max(self.budget.required_wait_seconds(), 0.01))
                continue

            received = self._wait_for_tr_response(self.config.tr_timeout_sec)
            if not received:
                self.budget.record_result(
                    request_id=req_id,
                    fetch_status="TIMEOUT",
                    comm_rq_return=ret,
                    fail_reason="TR_TIMEOUT",
                    msg_category=self._last_msg_category,
                )
                self._pending_tr = None
                parent_req_id = req_id
                call_class = "RETRY"
                if self.budget.attempts_for_stock(stock_code, base_date) >= self.config.max_attempts_per_stock:
                    return StockCollectionResult(
                        stock_code=stock_code,
                        base_date=base_date,
                        status="FETCH_FAILED_FINAL",
                        attempts_used=attempts_used,
                        fail_reason="TR_TIMEOUT",
                        request_ids=request_ids,
                    )
                if wait_for_budget:
                    self._sleep(max(self.budget.required_wait_seconds(), 0.01))
                continue

            payload = self._pending_tr
            self._pending_tr = None
            rows = list(payload["rows"])
            repeat_cnt = int(payload["repeat_cnt"])
            prev_next_recv = str(payload["prev_next"])
            fetch_ts = datetime.fromtimestamp(self._clock(), tz=timezone.utc).isoformat()

            self.storage.append_raw_response(
                request_id=req_id,
                source=DATA_SOURCE_KIWOOM_OPT10081,
                stock_code=stock_code,
                base_date=base_date,
                adjusted_price_flag=self._fixed_adjust_flag,
                fetch_timestamp=fetch_ts,
                repeat_cnt=repeat_cnt,
                prev_next=prev_next_recv,
                raw_rows=rows,
            )

            self.budget.record_result(
                request_id=req_id,
                fetch_status="OK" if repeat_cnt > 0 else "EMPTY",
                comm_rq_return=ret,
                repeat_cnt=repeat_cnt,
                prev_next_received=prev_next_recv,
                msg_category=self._last_msg_category,
            )

            if repeat_cnt == 0:
                return StockCollectionResult(
                    stock_code=stock_code,
                    base_date=base_date,
                    status="EMPTY",
                    attempts_used=attempts_used,
                    fail_reason="EMPTY_REPEAT_CNT",
                    request_ids=request_ids,
                )

            all_raw_rows.extend(rows)

            # Continuation (prev_next == "2") only if explicitly enabled and budget remains.
            if prev_next_recv == "2" and self.config.allow_continuation:
                prev_next_arg = 2
                parent_req_id = req_id
                call_class = "CONTINUATION"
                if wait_for_budget:
                    self._sleep(max(self.budget.required_wait_seconds(), 0.01))
                continue

            raw_dates_before_sort = [r.get("일자", "").strip() or None for r in all_raw_rows]
            parsed_bars = parse_opt10081_rows(
                all_raw_rows,
                requested_stock_code=stock_code,
                stock_name=stock_name,
                adjusted_price_flag=self._fixed_adjust_flag,
                fetch_timestamp=fetch_ts,
                request_id=req_id,
                trading_value_unit=self.config.trading_value_unit,
                trading_value_unit_status=self.config.trading_value_unit_status,
            )
            validation = validate_daily_bars(
                parsed_bars,
                expected_stock_code=stock_code,
                target_trading_days=self.config.target_trading_days,
                official_trading_calendar=official_trading_calendar,
                raw_trade_dates_before_sort=raw_dates_before_sort,
            )
            storage_stats = self.storage.save_bars(parsed_bars)
            return StockCollectionResult(
                stock_code=stock_code,
                base_date=base_date,
                status="OK" if validation.is_valid else "PARSE_ERROR",
                attempts_used=attempts_used,
                bars=parsed_bars,
                validation=validation,
                storage_stats=storage_stats,
                fail_reason="" if validation.is_valid else ";".join(validation.errors[:5]),
                request_ids=request_ids,
            )

    def shutdown(self) -> None:
        self.guard.shutdown()

## tools/daily_collector/daily_guard.py

Original path: C:\cursorAI_work\tools\daily_collector\daily_guard.py
File name: daily_guard.py

"""Dedicated opt10081-only OCX Guard.

The raw OCX lives only in a process vault keyed by an opaque token. Collector,
Guard, and the public gateway store the token, not the widget. Every dynamicCall
goes through one vault function after the gateway checks login state, the
allow-list, the process scan, and the call budget.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any, Dict, Iterable, Optional, Set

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

_VAULT: Dict[str, Any] = {}


class DailyGuardViolation(SecurityError if hasattr(__builtins__, "SecurityError") else RuntimeError):
    """Raised whenever a disallowed OCX call or argument is attempted."""


def _method_name_from_sig(signature: str) -> str:
    return signature.split("(", 1)[0].strip()


def seal_ocx(raw: Any) -> str:
    """Store the widget in the vault and return a token. The widget is not returned."""
    token = secrets.token_hex(16)
    _VAULT[token] = raw
    return token


def _vault_dynamic(token: str, signature: str, args: tuple) -> Any:
    raw = _VAULT.get(token)
    if raw is None:
        raise DailyGuardViolation("OCX vault token is not valid")
    return raw.dynamicCall(signature, *args)


def _vault_bind(token: str, signal_name: str, slot: Any) -> None:
    raw = _VAULT.get(token)
    if raw is None:
        raise DailyGuardViolation("OCX vault token is not valid")
    signal = getattr(raw, signal_name, None)
    if signal is not None and hasattr(signal, "connect"):
        signal.connect(slot)


def _enforce_allow_list(signature: str, args: tuple) -> str:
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
    return method


class OcxGateway:
    """Restricted OCX interface. The widget is not an attribute, closure, or return value."""

    def __init__(
        self,
        token: str,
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
        self._token = token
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
        _vault_bind(token, "OnEventConnect", self._on_event_connect)

    def _on_event_connect(self, err_code: Any) -> None:
        self._login_event_ok = int(err_code) == 0

    @property
    def state(self) -> str:
        return self._state

    def _scan(self, stage: str) -> None:
        if self._process_scanner is None:
            raise DailyGuardViolation(f"{stage}: process scanner is not configured")
        ensure_exclusive_environment(self._process_scanner, audit_path=self._audit_path, stage=stage)

    def _require_tr_ready(self) -> None:
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        if self._state != "TR_ALLOWED" or not self._server_verified_mock or not self._login_event_ok:
            raise DailyGuardViolation(
                f"TR blocked until LOGIN_SUCCESS, MOCK_SERVER_CONFIRMED, and TR_ALLOWED (state={self._state})"
            )

    def invoke(self, signature: str, args: tuple = ()) -> Any:
        """Public call gate. CommRqData is never accepted here; reservation happens inside issue_opt10081."""
        method = _enforce_allow_list(signature, args)
        if self._closed:
            raise DailyGuardViolation("guard is closed")
        if method == "CommConnect":
            if self._state != "USER_CONFIRMED_MOCK" or self._connect_called:
                raise DailyGuardViolation("CommConnect requires explicit mock-server confirmation")
            self._scan("BEFORE_CONNECT")
            self._connect_called = True
            self._state = "LOGIN_PENDING"
            return _vault_dynamic(self._token, "CommConnect()", ())
        if method == "GetConnectState":
            return _vault_dynamic(self._token, "GetConnectState()", ())
        if method == "GetLoginInfo":
            if self._state not in ("SERVER_TYPE_CHECK", "MOCK_SERVER_CONFIRMED", "TR_ALLOWED"):
                raise DailyGuardViolation("GetServerGubun is only allowed during server type check")
            return _vault_dynamic(self._token, "GetLoginInfo(QString)", ("GetServerGubun",))
        if method == "SetInputValue":
            if len(args) != 2:
                raise DailyGuardViolation("SetInputValue requires (key, value)")
            return self.set_input_value(str(args[0]), str(args[1]))
        if method == "CommRqData":
            self._require_tr_ready()
            raise DailyGuardViolation("CommRqData requires gateway budget reservation; direct invoke is refused")
        if method in ("GetRepeatCnt", "GetCommData"):
            if self._active_tr_response != ALLOWED_TR_CODE:
                raise DailyGuardViolation(f"{method} only allowed inside active opt10081 response")
            return _vault_dynamic(self._token, signature, args)
        raise DailyGuardViolation(f"Guard blocked {method}: unhandled method")

    def bind_signal(self, signal_name: str, slot: Any) -> None:
        if signal_name not in ("OnReceiveTrData", "OnReceiveMsg", "OnEventConnect"):
            raise DailyGuardViolation(f"Guard blocked signal {signal_name}")
        _vault_bind(self._token, signal_name, slot)

    def confirm_user_selected_mock(self) -> None:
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
        self.confirm_user_selected_mock()
        self.connect()
        self.mark_login_success()
        self.begin_server_type_check()
        self.confirm_mock_server()
        self.allow_tr()

    def set_input_value(self, key: str, value: str) -> None:
        if self._closed:
            raise DailyGuardViolation("guard is closed")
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
        self._staged_inputs[key] = val
        return _vault_dynamic(self._token, "SetInputValue(QString, QString)", (key, val))

    def allocate_screen_no(self) -> str:
        for _ in range(self._screen_end - self._screen_start + 1):
            candidate = f"{self._next_screen_num:04d}"
            self._next_screen_num += 1
            if self._next_screen_num > self._screen_end:
                self._next_screen_num = self._screen_start
            if candidate != self._last_screen_no:
                return candidate
        raise DailyGuardViolation("no distinct screen number available")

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
        chosen = screen_no or self.allocate_screen_no()
        if not chosen.isdigit() or not (self._screen_start <= int(chosen) <= self._screen_end):
            raise DailyGuardViolation(f"screen_no {chosen!r} outside allowed range")
        if chosen == self._last_screen_no:
            raise DailyGuardViolation(f"consecutive screen_no reuse forbidden: {chosen}")

        def _send() -> Any:
            self._scan("BEFORE_COMM_RQ")
            self._require_tr_ready()
            self._last_screen_no = chosen
            self._reservation_open = True
            try:
                return _vault_dynamic(
                    self._token,
                    "CommRqData(QString, QString, int, QString)",
                    (rq_name, ALLOWED_TR_CODE, prev_next_int, chosen),
                )
            finally:
                self._reservation_open = False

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
        return int(ret), chosen

    def enter_tr_response(self, tr_code: str) -> None:
        if str(tr_code).lower() != ALLOWED_TR_CODE:
            raise DailyGuardViolation(f"unexpected tr_code {tr_code!r}")
        self._active_tr_response = ALLOWED_TR_CODE

    def exit_tr_response(self) -> None:
        self._active_tr_response = None

    def shutdown(self) -> None:
        self._active_tr_response = None
        self._staged_inputs.clear()
        self._closed = True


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

    def enter_tr_response(self, tr_code: str) -> None:
        self._gateway.enter_tr_response(tr_code)

    def exit_tr_response(self) -> None:
        self._gateway.exit_tr_response()

    def get_repeat_cnt(self, tr_code: str, rq_name: str) -> int:
        return int(self.dynamic_call("GetRepeatCnt(QString, QString)", tr_code, rq_name) or 0)

    def get_comm_data(self, tr_code: str, rq_name: str, index: int, field_name: str) -> str:
        val = self.dynamic_call("GetCommData(QString, QString, int, QString)", tr_code, rq_name, index, field_name)
        return "" if val is None else str(val)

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
    """Seal the widget and return only the restricted gateway."""
    token = seal_ocx(raw)
    return OcxGateway(token, budget, allowed_stock_codes, **kwargs)

## tools/daily_collector/daily_parser.py

Original path: C:\cursorAI_work\tools\daily_collector\daily_parser.py
File name: daily_parser.py

"""Parser for Kiwoom opt10081 multi-data daily bar responses.

Key safety rules:
- Uses KOA Studio Korean field names (D8.4 USER_REPORTED_KOA_SCREEN) via DailyBarGuard.
- Never substitutes 0 for missing/blank/unparseable fields: stores None + explicit error flags.
- Preserves trading_value_raw verbatim; calculates trading_value_assumed_krw using the
  configured PROVISIONAL unit multiplier so future unit changes only recalculate from raw.
- Does NOT assume response rows are chronologically ordered; sorts explicitly by trade_date.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .config import (
    DATA_SOURCE_KIWOOM_OPT10081,
    KOA_OUTPUT_FIELDS,
    TRADING_VALUE_UNIT,
    TRADING_VALUE_UNIT_MULTIPLIERS,
    TRADING_VALUE_UNIT_STATUS,
)

_YYYYMMDD_RE = re.compile(r"^\d{8}$")
_PRICE_INT_RE = re.compile(r"^[+-]{0,2}\d+$")
_NONNEG_INT_RE = re.compile(r"^\+?\d+$")


@dataclass
class ParsedDailyBar:
    source: str
    stock_code: str
    stock_name: str
    trade_date: Optional[str]
    open_price: Optional[int]
    high_price: Optional[int]
    low_price: Optional[int]
    close_price: Optional[int]
    volume: Optional[int]
    trading_value_raw: Optional[str]
    trading_value_assumed_krw: Optional[int]
    trading_value_unit_status: str
    adjusted_price_flag: str
    fetch_timestamp: str
    fetch_status: str
    request_id: str
    row_index: int = 0
    raw_fields: Dict[str, str] = field(default_factory=dict)
    parse_errors: List[str] = field(default_factory=list)


def _clean_numeric_str(raw: str) -> str:
    return raw.strip().replace(",", "")


def parse_price_field(raw: str, field_name: str, errors: List[str]) -> Optional[int]:
    """Parse Kiwoom price string (may carry up to two leading +/- signs per koa_devguide FAQ)."""
    s = _clean_numeric_str(raw)
    if not s:
        errors.append(f"MISSING_{field_name}")
        return None
    if not _PRICE_INT_RE.match(s):
        errors.append(f"INVALID_{field_name}:{raw!r}")
        return None
    # Strip up to two leading sign symbols (HTS color + direction) only after format check.
    digits = s.lstrip("+-")
    if not digits:
        errors.append(f"INVALID_{field_name}:{raw!r}")
        return None
    return int(digits)


def parse_volume_field(raw: str, errors: List[str]) -> Optional[int]:
    """Parse volume strictly without substituting 0 for empty or negative strings."""
    s = _clean_numeric_str(raw)
    if not s:
        errors.append("MISSING_VOLUME")
        return None
    if not _NONNEG_INT_RE.match(s):
        errors.append(f"INVALID_VOLUME:{raw!r}")
        return None
    return int(s)


def compute_assumed_krw(
    trading_value_raw: Optional[str],
    unit: str = TRADING_VALUE_UNIT,
) -> Tuple[Optional[int], Optional[str]]:
    """Compute provisional KRW value from preserved raw string using unit multiplier.

    Returns (assumed_krw_or_None, error_code_or_None).
    """
    if unit not in TRADING_VALUE_UNIT_MULTIPLIERS:
        return None, f"UNSUPPORTED_UNIT:{unit}"
    if trading_value_raw is None or not trading_value_raw.strip():
        return None, "MISSING_TRADING_VALUE"
    s = _clean_numeric_str(trading_value_raw)
    if not _NONNEG_INT_RE.match(s):
        return None, f"INVALID_TRADING_VALUE:{trading_value_raw!r}"
    return int(s) * TRADING_VALUE_UNIT_MULTIPLIERS[unit], None


def parse_trade_date(raw: str, errors: List[str]) -> Optional[str]:
    s = raw.strip()
    if not s:
        errors.append("MISSING_TRADE_DATE")
        return None
    if not _YYYYMMDD_RE.match(s):
        errors.append(f"INVALID_TRADE_DATE_FORMAT:{raw!r}")
        return None
    try:
        datetime.strptime(s, "%Y%m%d")
    except ValueError:
        errors.append(f"INVALID_CALENDAR_DATE:{raw!r}")
        return None
    return s


def parse_opt10081_rows(
    raw_rows: List[Dict[str, str]],
    *,
    requested_stock_code: str,
    stock_name: str = "",
    adjusted_price_flag: str = "1",
    fetch_timestamp: str,
    request_id: str,
    trading_value_unit: str = TRADING_VALUE_UNIT,
    trading_value_unit_status: str = TRADING_VALUE_UNIT_STATUS,
) -> List[ParsedDailyBar]:
    """Parse raw KOA-field dicts into ParsedDailyBar list sorted ascending by trade_date."""
    parsed: List[ParsedDailyBar] = []
    for idx, row in enumerate(raw_rows):
        errors: List[str] = []
        raw_copy = {k: ("" if row.get(k) is None else str(row.get(k))) for k in KOA_OUTPUT_FIELDS}
        # Preserve any extra keys from OCX verbatim as well.
        for k, v in row.items():
            if k not in raw_copy:
                raw_copy[k] = "" if v is None else str(v)

        trade_date = parse_trade_date(raw_copy.get("일자", ""), errors)
        open_p = parse_price_field(raw_copy.get("시가", ""), "OPEN", errors)
        high_p = parse_price_field(raw_copy.get("고가", ""), "HIGH", errors)
        low_p = parse_price_field(raw_copy.get("저가", ""), "LOW", errors)
        close_p = parse_price_field(raw_copy.get("현재가", ""), "CLOSE", errors)
        volume = parse_volume_field(raw_copy.get("거래량", ""), errors)

        tv_raw_val = raw_copy.get("거래대금", "")
        tv_raw: Optional[str] = tv_raw_val if tv_raw_val.strip() != "" else None
        tv_krw, tv_err = compute_assumed_krw(tv_raw, unit=trading_value_unit)
        if tv_err:
            errors.append(tv_err)

        fetch_status = "OK" if not errors else "PARSE_ERROR"
        parsed.append(
            ParsedDailyBar(
                source=DATA_SOURCE_KIWOOM_OPT10081,
                stock_code=requested_stock_code,
                stock_name=stock_name,
                trade_date=trade_date,
                open_price=open_p,
                high_price=high_p,
                low_price=low_p,
                close_price=close_p,
                volume=volume,
                trading_value_raw=tv_raw,
                trading_value_assumed_krw=tv_krw,
                trading_value_unit_status=trading_value_unit_status,
                adjusted_price_flag=adjusted_price_flag,
                fetch_timestamp=fetch_timestamp,
                fetch_status=fetch_status,
                request_id=request_id,
                row_index=idx,
                raw_fields=raw_copy,
                parse_errors=errors,
            )
        )

    # Sort explicitly by trade_date ascending; rows with missing/invalid trade_date go last.
    parsed.sort(key=lambda b: (b.trade_date is None, b.trade_date or "99999999", b.row_index))
    return parsed

## tools/daily_collector/daily_storage.py

Original path: C:\cursorAI_work\tools\daily_collector\daily_storage.py
File name: daily_storage.py

"""SQLite + append-only raw JSONL storage for standalone opt10081 daily bars.

Guarantees:
- Raw responses are appended to raw/opt10081_raw.jsonl and raw_responses SQLite table (never overwritten).
- Re-collecting the same (source, stock_code, trade_date, adjusted_price_flag) does NOT overwrite
  the existing daily_bars row:
    * Identical values -> recorded as unchanged/duplicate observation.
    * Changed values -> original row preserved verbatim; new observation recorded in daily_bars_history.
- Recalculating trading_value_assumed_krw for a new unit reads trading_value_raw without modifying raw.
- CSV export writes to exports/ for downstream analysis.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .config import TRADING_VALUE_UNIT, TRADING_VALUE_UNIT_STATUS
from .daily_parser import ParsedDailyBar, compute_assumed_krw

VALUE_COMPARE_FIELDS = (
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "volume",
    "trading_value_raw",
    "fetch_status",
)

EXPORT_COLUMNS = (
    "source",
    "stock_code",
    "stock_name",
    "trade_date",
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "volume",
    "trading_value_raw",
    "trading_value_assumed_krw",
    "trading_value_unit_status",
    "adjusted_price_flag",
    "fetch_timestamp",
    "fetch_status",
    "request_id",
)


class DailyBarStorage:
    """SQLite primary store + append-only raw JSONL + CSV exporter."""

    def __init__(self, storage_root: Path) -> None:
        self.storage_root = Path(storage_root)
        self.db_path = self.storage_root / "daily_bars.db"
        self.raw_dir = self.storage_root / "raw"
        self.exports_dir = self.storage_root / "exports"
        self.raw_jsonl_path = self.raw_dir / "opt10081_raw.jsonl"
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS raw_responses (
                    raw_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    base_date TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    repeat_cnt INTEGER NOT NULL,
                    prev_next TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_bars (
                    bar_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open_price INTEGER,
                    high_price INTEGER,
                    low_price INTEGER,
                    close_price INTEGER,
                    volume INTEGER,
                    trading_value_raw TEXT,
                    trading_value_assumed_krw INTEGER,
                    trading_value_unit_status TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    fetch_status TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    UNIQUE(source, stock_code, trade_date, adjusted_price_flag)
                );

                CREATE TABLE IF NOT EXISTS daily_bars_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open_price INTEGER,
                    high_price INTEGER,
                    low_price INTEGER,
                    close_price INTEGER,
                    volume INTEGER,
                    trading_value_raw TEXT,
                    trading_value_assumed_krw INTEGER,
                    trading_value_unit_status TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    fetch_status TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    change_type TEXT NOT NULL,
                    changed_fields_json TEXT NOT NULL
                );
                """
            )

    def append_raw_response(
        self,
        *,
        request_id: str,
        source: str,
        stock_code: str,
        base_date: str,
        adjusted_price_flag: str,
        fetch_timestamp: str,
        repeat_cnt: int,
        prev_next: str,
        raw_rows: List[Dict[str, str]],
    ) -> None:
        record = {
            "request_id": request_id,
            "source": source,
            "stock_code": stock_code,
            "base_date": base_date,
            "adjusted_price_flag": adjusted_price_flag,
            "fetch_timestamp": fetch_timestamp,
            "repeat_cnt": repeat_cnt,
            "prev_next": prev_next,
            "rows": raw_rows,
        }
        payload_json = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with open(self.raw_jsonl_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(payload_json + "\n")
            f.flush()
            os.fsync(f.fileno())

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO raw_responses (
                    request_id, source, stock_code, base_date, adjusted_price_flag,
                    fetch_timestamp, repeat_cnt, prev_next, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    source,
                    stock_code,
                    base_date,
                    adjusted_price_flag,
                    fetch_timestamp,
                    int(repeat_cnt),
                    str(prev_next),
                    payload_json,
                ),
            )

    def save_bars(self, bars: Sequence[ParsedDailyBar]) -> Dict[str, int]:
        """Insert new bars without ever overwriting existing rows.

        Duplicate keys with identical values -> counted as unchanged.
        Duplicate keys with different values -> original row kept intact, new row logged in history.
        Rows with missing trade_date -> logged in history with change_type='MISSING_TRADE_DATE'.
        """
        stats = {"inserted": 0, "unchanged": 0, "history_changed": 0, "invalid_date_history": 0}
        with self._connect() as conn:
            for b in bars:
                if not b.trade_date:
                    conn.execute(
                        """
                        INSERT INTO daily_bars_history (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id,
                            change_type, changed_fields_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, "",
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                            "MISSING_TRADE_DATE", json.dumps(b.parse_errors, ensure_ascii=False),
                        ),
                    )
                    stats["invalid_date_history"] += 1
                    continue

                existing = conn.execute(
                    """
                    SELECT * FROM daily_bars
                    WHERE source = ? AND stock_code = ? AND trade_date = ? AND adjusted_price_flag = ?
                    """,
                    (b.source, b.stock_code, b.trade_date, b.adjusted_price_flag),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO daily_bars (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, b.trade_date,
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                        ),
                    )
                    stats["inserted"] += 1
                    continue

                changed: Dict[str, Dict[str, object]] = {}
                for col in VALUE_COMPARE_FIELDS:
                    old_val = existing[col]
                    new_val = getattr(b, col)
                    if old_val != new_val:
                        changed[col] = {"old": old_val, "new": new_val}

                if not changed:
                    stats["unchanged"] += 1
                else:
                    # Preserve original daily_bars row verbatim; record change in daily_bars_history.
                    conn.execute(
                        """
                        INSERT INTO daily_bars_history (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id,
                            change_type, changed_fields_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, b.trade_date,
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                            "VALUE_CHANGED", json.dumps(changed, ensure_ascii=False),
                        ),
                    )
                    stats["history_changed"] += 1
        return stats

    def recalculate_assumed_krw(
        self,
        *,
        new_unit: str = TRADING_VALUE_UNIT,
        new_status: str = TRADING_VALUE_UNIT_STATUS,
    ) -> int:
        """Recalculate trading_value_assumed_krw from preserved trading_value_raw without touching raw."""
        if not str(new_status).startswith("PROVISIONAL"):
            raise ValueError("trading_value_unit_status must stay PROVISIONAL")
        updated = 0
        with self._connect() as conn:
            rows = conn.execute("SELECT bar_id, trading_value_raw FROM daily_bars").fetchall()
            for row in rows:
                krw, _ = compute_assumed_krw(row["trading_value_raw"], unit=new_unit)
                conn.execute(
                    """
                    UPDATE daily_bars
                    SET trading_value_assumed_krw = ?, trading_value_unit_status = ?
                    WHERE bar_id = ?
                    """,
                    (krw, new_status, row["bar_id"]),
                )
                updated += 1
        return updated

    def fetch_bars(self, stock_code: Optional[str] = None) -> List[Dict[str, object]]:
        with self._connect() as conn:
            if stock_code:
                rows = conn.execute(
                    "SELECT * FROM daily_bars WHERE stock_code = ? ORDER BY trade_date ASC",
                    (stock_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_bars ORDER BY stock_code ASC, trade_date ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def fetch_history(self, stock_code: Optional[str] = None) -> List[Dict[str, object]]:
        with self._connect() as conn:
            if stock_code:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_history WHERE stock_code = ? ORDER BY history_id ASC",
                    (stock_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_history ORDER BY history_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def count_raw_responses(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0])

    def export_csv(self, filename: str, stock_code: Optional[str] = None) -> Path:
        out_path = self.exports_dir / filename
        rows = self.fetch_bars(stock_code=stock_code)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        return out_path

## tools/daily_collector/daily_validator.py

Original path: C:\cursorAI_work\tools\daily_collector\daily_validator.py
File name: daily_validator.py

"""Validation rules for parsed opt10081 daily bars.

Covers all Stage3.3D-9 required checks:
- stock_code validation
- trade_date format & calendar validation
- OHLC numeric validation & high >= low check
- volume missing check
- trading_value missing check
- duplicate trade_date check
- trade_date ordering check (both raw order observation & sorted order check)
- row count & 20-trading-day completeness check
- Distinguishes weekends and known/unknown non-trading gaps from confirmed missing
  trading days when no official exchange calendar is available.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Sequence, Set

from .daily_parser import ParsedDailyBar

_STOCK_CODE_RE = re.compile(r"^\d{6}$")
_YYYYMMDD_RE = re.compile(r"^\d{8}$")


@dataclass
class ValidationReport:
    stock_code: str
    is_valid: bool
    row_count: int
    unique_trade_dates: int
    has_20_trading_days: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    duplicate_dates: List[str] = field(default_factory=list)
    weekend_dates_in_gaps: List[str] = field(default_factory=list)
    weekday_gaps_unverified_holiday: List[str] = field(default_factory=list)
    confirmed_missing_trading_days: List[str] = field(default_factory=list)


def validate_daily_bars(
    bars: Sequence[ParsedDailyBar],
    *,
    expected_stock_code: str,
    target_trading_days: int = 20,
    official_trading_calendar: Optional[Iterable[str]] = None,
    raw_trade_dates_before_sort: Optional[Sequence[Optional[str]]] = None,
) -> ValidationReport:
    """Validate parsed daily bars and return a structured ValidationReport."""
    errors: List[str] = []
    warnings: List[str] = []
    duplicate_dates: List[str] = []

    if not _STOCK_CODE_RE.match(expected_stock_code):
        errors.append(f"INVALID_EXPECTED_STOCK_CODE:{expected_stock_code!r}")

    if not bars:
        errors.append("EMPTY_BARS")
        return ValidationReport(
            stock_code=expected_stock_code,
            is_valid=False,
            row_count=0,
            unique_trade_dates=0,
            has_20_trading_days=False,
            errors=errors,
        )

    seen_dates: Set[str] = set()
    valid_dates: List[str] = []

    for i, b in enumerate(bars):
        if b.stock_code != expected_stock_code or not _STOCK_CODE_RE.match(b.stock_code):
            errors.append(f"ROW_{i}:STOCK_CODE_MISMATCH:{b.stock_code!r}")

        if b.trade_date is None or not _YYYYMMDD_RE.match(b.trade_date):
            errors.append(f"ROW_{i}:INVALID_TRADE_DATE:{b.trade_date!r}")
        else:
            try:
                datetime.strptime(b.trade_date, "%Y%m%d")
                if b.trade_date in seen_dates:
                    duplicate_dates.append(b.trade_date)
                    errors.append(f"ROW_{i}:DUPLICATE_TRADE_DATE:{b.trade_date}")
                else:
                    seen_dates.add(b.trade_date)
                    valid_dates.append(b.trade_date)
            except ValueError:
                errors.append(f"ROW_{i}:INVALID_CALENDAR_DATE:{b.trade_date!r}")

        # OHLC numeric checks
        for name, val in (
            ("OPEN", b.open_price),
            ("HIGH", b.high_price),
            ("LOW", b.low_price),
            ("CLOSE", b.close_price),
        ):
            if val is None or not isinstance(val, int) or val <= 0:
                errors.append(f"ROW_{i}:INVALID_{name}:{val!r}")

        if (
            isinstance(b.high_price, int)
            and isinstance(b.low_price, int)
            and b.high_price < b.low_price
        ):
            errors.append(f"ROW_{i}:HIGH_LT_LOW:{b.high_price}<{b.low_price}")

        if (
            isinstance(b.high_price, int)
            and isinstance(b.open_price, int)
            and b.high_price < b.open_price
        ):
            errors.append(f"ROW_{i}:HIGH_LT_OPEN:{b.high_price}<{b.open_price}")

        if (
            isinstance(b.low_price, int)
            and isinstance(b.close_price, int)
            and b.low_price > b.close_price
        ):
            errors.append(f"ROW_{i}:LOW_GT_CLOSE:{b.low_price}>{b.close_price}")

        if b.volume is None:
            errors.append(f"ROW_{i}:MISSING_VOLUME")
        elif b.volume < 0:
            errors.append(f"ROW_{i}:NEGATIVE_VOLUME:{b.volume}")

        if b.trading_value_raw is None or not b.trading_value_raw.strip():
            errors.append(f"ROW_{i}:MISSING_TRADING_VALUE")
        elif b.trading_value_assumed_krw is None:
            errors.append(f"ROW_{i}:UNPARSEABLE_TRADING_VALUE:{b.trading_value_raw!r}")

        for perr in b.parse_errors:
            tag = f"ROW_{i}:PARSE:{perr}"
            if tag not in errors:
                errors.append(tag)

    # Check ascending order on sorted bars
    if valid_dates != sorted(valid_dates):
        errors.append("TRADE_DATE_NOT_SORTED")

    # Note if raw response was reverse-ordered (informational warning, not an error)
    if raw_trade_dates_before_sort:
        raw_clean = [d for d in raw_trade_dates_before_sort if d]
        if len(raw_clean) >= 2 and raw_clean == sorted(raw_clean, reverse=True) and raw_clean != sorted(raw_clean):
            warnings.append("RAW_RESPONSE_WAS_DESCENDING_SORTED_BY_TRADE_DATE")

    # Calendar gap classification: distinguish weekends & potential holidays from confirmed missing days
    weekend_gaps: List[str] = []
    weekday_unverified: List[str] = []
    confirmed_missing: List[str] = []

    if len(valid_dates) >= 2:
        sorted_unique = sorted(seen_dates)
        start_dt = datetime.strptime(sorted_unique[0], "%Y%m%d")
        end_dt = datetime.strptime(sorted_unique[-1], "%Y%m%d")
        official_set: Optional[Set[str]] = (
            set(official_trading_calendar) if official_trading_calendar is not None else None
        )
        cur = start_dt
        while cur <= end_dt:
            ds = cur.strftime("%Y%m%d")
            if ds not in seen_dates:
                if cur.weekday() >= 5:
                    weekend_gaps.append(ds)
                elif official_set is not None:
                    if ds in official_set:
                        confirmed_missing.append(ds)
                        errors.append(f"MISSING_OFFICIAL_TRADING_DAY:{ds}")
                else:
                    # No official exchange calendar available: do NOT mark as missing trading day
                    weekday_unverified.append(ds)
            cur += timedelta(days=1)

        if weekday_unverified:
            warnings.append(
                f"WEEKDAY_GAPS_UNVERIFIED_HOLIDAY_NO_OFFICIAL_CALENDAR:{len(weekday_unverified)}"
            )

    has_20 = len(seen_dates) >= target_trading_days
    if not has_20:
        warnings.append(f"INSUFFICIENT_TRADING_DAYS:{len(seen_dates)}<{target_trading_days}")

    return ValidationReport(
        stock_code=expected_stock_code,
        is_valid=len(errors) == 0,
        row_count=len(bars),
        unique_trade_dates=len(seen_dates),
        has_20_trading_days=has_20,
        errors=errors,
        warnings=warnings,
        duplicate_dates=sorted(set(duplicate_dates)),
        weekend_dates_in_gaps=weekend_gaps,
        weekday_gaps_unverified_holiday=weekday_unverified,
        confirmed_missing_trading_days=confirmed_missing,
    )

## tools/daily_collector/ledger_lock.py

Original path: C:\cursorAI_work\tools\daily_collector\ledger_lock.py
File name: ledger_lock.py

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

## tools/daily_collector/run_daily_collection.py

Original path: C:\cursorAI_work\tools\daily_collector\run_daily_collection.py
File name: run_daily_collection.py

"""Standalone CLI runner for the opt10081 daily-bar collector.

Safety gate:
- Default mode is --dry-run (no OCX initialization, no login, no TR calls).
- Real OCX execution is REFUSED unless BOTH --live-ocx AND --user-approved-single-tr
  are explicitly supplied by the operator. Even then, mock server (GetServerGubun == "1")
  is strictly enforced and real-server failover is never implemented.
- Never imports main.py, TradingEngine, order_safety.py, or Stage2C Guard.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .call_budget import (
    InstallUnverifiedBlocked,
    LedgerMissingBlocked,
    LedgerNotInitialized,
    PersistentCallBudget,
    SystemClock,
    ensure_exclusive_environment,
    provision_first_install,
    witness_paths,
)
from .config import (
    ALLOWED_ADJUST_FLAGS,
    DEFAULT_SINGLE_STOCK_CODE,
    DEFAULT_STORAGE_ROOT,
    TRADING_VALUE_UNIT,
    DailyCollectorConfig,
)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Standalone Kiwoom OpenAPI+ opt10081 daily-bar collector (independent of main.py)."
    )
    p.add_argument("--stock-code", default=DEFAULT_SINGLE_STOCK_CODE, help="6-digit KRX stock code")
    p.add_argument("--base-date", required=True, help="Query base date YYYYMMDD")
    p.add_argument("--adjust-flag", default="1", choices=list(ALLOWED_ADJUST_FLAGS))
    p.add_argument("--storage-root", default=str(DEFAULT_STORAGE_ROOT))
    p.add_argument("--trading-value-unit", default=TRADING_VALUE_UNIT)
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate config, lock, process exclusion, and ledger without initializing OCX (default).",
    )
    p.add_argument(
        "--live-ocx",
        action="store_true",
        default=False,
        help="Attempt real OCX initialization (blocked unless --user-approved-single-tr is also set).",
    )
    p.add_argument(
        "--user-approved-single-tr",
        action="store_true",
        default=False,
        help="Explicit operator acknowledgement for a single approved mock-server TR test.",
    )
    p.add_argument(
        "--initialize-install",
        action="store_true",
        default=False,
        help="Create the install marker and an empty call journal. Does not connect or send a TR.",
    )
    p.add_argument(
        "--confirm-first-install",
        action="store_true",
        default=False,
        help="Required with --initialize-install. Refuses to reset an existing journal.",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = DailyCollectorConfig(
        storage_root=Path(args.storage_root),
        trading_value_unit=args.trading_value_unit,
    )

    if args.live_ocx and not args.user_approved_single_tr:
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "reason": "Real OCX execution requires explicit --user-approved-single-tr approval.",
                },
                ensure_ascii=False,
            )
        )
        return 2

    if args.initialize_install:
        if not args.confirm_first_install:
            print(
                json.dumps(
                    {
                        "status": "BLOCKED",
                        "reason": "First install requires --confirm-first-install. A normal run does not create a ledger.",
                    },
                    ensure_ascii=False,
                )
            )
            return 5
        provision_first_install(
            cfg.ledger_dir,
            cfg.resolved_protected_root(),
            SystemClock(),
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=cfg.first_run_quiet_hold_sec,
            registry_key=cfg.resolved_registry_key(),
        )
        print(
            json.dumps(
                {
                    "status": "INSTALL_INITIALIZED",
                    "ocx_initialized": False,
                    "tr_called": False,
                    "quiet_hold_sec": cfg.first_run_quiet_hold_sec,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if not args.live_ocx:
        journal = cfg.ledger_dir / PersistentCallBudget.JOURNAL_NAME
        registry = witness_paths(cfg.resolved_protected_root())["registry"]
        try:
            ensure_exclusive_environment(audit_path=cfg.scan_audit_path, stage="DRY_RUN")
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "status": "BLOCKED",
                        "reason": str(exc),
                        "ocx_initialized": False,
                        "tr_called": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 4
        if not registry.exists() or not journal.exists():
            print(
                json.dumps(
                    {
                        "status": "NOT_INITIALIZED",
                        "reason": "Install marker or call journal is missing. Refusing to create a new ledger.",
                        "ocx_initialized": False,
                        "tr_called": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 4
        try:
            budget = PersistentCallBudget(
                cfg.ledger_dir,
                protected_root=cfg.resolved_protected_root(),
                registry_key=cfg.resolved_registry_key(),
                min_interval_sec=cfg.min_interval_sec,
                max_per_second=cfg.max_per_second,
                max_per_minute=cfg.max_per_minute,
                max_per_hour=cfg.max_per_hour,
                max_attempts_per_stock=cfg.max_attempts_per_stock,
                quiet_hold_sec=cfg.first_run_quiet_hold_sec,
                clock=SystemClock(),
            )
        except (LedgerNotInitialized, LedgerMissingBlocked, InstallUnverifiedBlocked) as exc:
            print(
                json.dumps(
                    {"status": "BLOCKED", "reason": str(exc), "ocx_initialized": False, "tr_called": False},
                    ensure_ascii=False,
                )
            )
            return 4
        print(
            json.dumps(
                {
                    "status": "DRY_RUN_OK",
                    "ocx_initialized": False,
                    "tr_called": False,
                    "stock_code": args.stock_code,
                    "base_date": args.base_date,
                    "adjust_flag": args.adjust_flag,
                    "trading_value_unit": cfg.trading_value_unit,
                    "trading_value_unit_status": cfg.trading_value_unit_status,
                    "rolling_counts": budget.rolling_counts(),
                    "quiet_hold": budget.quiet_hold_active(),
                },
                ensure_ascii=False,
            )
        )
        return 0

    # Live OCX path is intentionally not wired to auto-run during Stage3.3D-9.
    print(
        json.dumps(
            {
                "status": "BLOCKED",
                "reason": "Live OCX execution is disabled in Stage3.3D-9; separate TR test approval required.",
            },
            ensure_ascii=False,
        )
    )
    return 3


if __name__ == "__main__":
    sys.exit(main())

## tests/test_daily_collector.py

Original path: C:\cursorAI_work\tests\test_daily_collector.py
File name: test_daily_collector.py

"""Fake/Mock OCX test suite for the standalone opt10081 daily-bar collector (Stage3.3D-9).

Covers every required scenario without initializing any real Kiwoom OCX, without
logging in, and without importing main.py / TradingEngine / order_safety / Stage2C Guard.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from tools.daily_collector.call_budget import (
    AlreadyInitialized,
    BudgetPoisonedError,
    ClockAnomalyError,
    ExclusiveSessionLock,
    InstallUnverifiedBlocked,
    LedgerCorruptError,
    LedgerMissingBlocked,
    LedgerNotInitialized,
    PersistentCallBudget,
    ProcessExclusionError,
    QuietHoldError,
    _line_hash,
    classify_process_snapshot,
    delete_test_registry_key,
    initialize_install,
    provision_first_install,
    interpret_open_process,
    restore_ledger_from_backup,
    witness_paths,
)
from tools.daily_collector.config import DailyCollectorConfig
from tools.daily_collector.daily_collector import DailyBarCollector
from tools.daily_collector.daily_guard import DailyBarGuard, DailyGuardViolation, build_gateway
from tools.daily_collector.daily_parser import compute_assumed_krw
from tools.daily_collector.daily_storage import DailyBarStorage
from tools.daily_collector.daily_validator import validate_daily_bars
from tools.daily_collector.run_daily_collection import main as cli_main


class FakeSignal:
    def __init__(self) -> None:
        self._slots: List[Callable[..., Any]] = []

    def connect(self, fn: Callable[..., Any]) -> None:
        self._slots.append(fn)

    def emit(self, *args: Any) -> None:
        for fn in list(self._slots):
            fn(*args)


class FakeKiwoomOCX:
    """In-memory Fake OCX implementing only the dynamicCall + signal surface."""

    def __init__(
        self,
        *,
        connected: int = 1,
        server_gubun: str = "1",
        scripted_responses: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.connected = connected
        self.server_gubun = server_gubun
        self.scripted_responses = list(scripted_responses or [])
        self.inputs: Dict[str, str] = {}
        self.calls: List[Tuple[str, Tuple[Any, ...]]] = []
        self._current_rows: List[Dict[str, str]] = []
        self.OnReceiveTrData = FakeSignal()
        self.OnReceiveMsg = FakeSignal()
        self.OnEventConnect = FakeSignal()

    def dynamicCall(self, signature: str, *args: Any) -> Any:
        self.calls.append((signature, args))
        name = signature.split("(", 1)[0].strip()
        if name == "CommConnect":
            self.connected = 1
            self.OnEventConnect.emit(0)
            return 0
        if name == "GetConnectState":
            return self.connected
        if name == "GetLoginInfo":
            if args and args[0] == "GetServerGubun":
                return self.server_gubun
            return "SHOULD_NEVER_BE_REACHED"
        if name == "SetInputValue":
            self.inputs[str(args[0])] = str(args[1])
            return 0
        if name == "CommRqData":
            rq_name, tr_code, prev_next, screen_no = args
            step = self.scripted_responses.pop(0) if self.scripted_responses else {"ret": 0, "rows": []}
            ret = int(step.get("ret", 0))
            if "msg" in step:
                self.OnReceiveMsg.emit(screen_no, rq_name, tr_code, step["msg"])
            if ret == 0 and not step.get("timeout", False):
                self._current_rows = list(step.get("rows", []))
                pnext = str(step.get("prev_next", "0"))
                self.OnReceiveTrData.emit(screen_no, rq_name, tr_code, "주식일봉차트조회", pnext)
            return ret
        if name == "GetRepeatCnt":
            return len(self._current_rows)
        if name == "GetCommData":
            _tr, _rq, idx, field = args
            return self._current_rows[int(idx)].get(str(field), "")
        raise AssertionError(f"Unexpected dynamicCall reached FakeOCX: {signature}")


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0, mono_ms: int = 10_000_000) -> None:
        self.now = start
        self._mono = int(mono_ms)
        self._boot = "boot-test-1"

    def __call__(self) -> float:
        return self.wall()

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot

    def advance(self, sec: float) -> None:
        self.now += sec
        self._mono += int(round(sec * 1000.0))

    def advance_wall_only(self, sec: float) -> None:
        self.now += sec

    def set_boot(self, boot_id: str) -> None:
        self._boot = boot_id


def _make_row(
    trade_date: str,
    *,
    code: str = "005930",
    open_p: str = "70000",
    high_p: str = "71000",
    low_p: str = "69500",
    close_p: str = "+70500",
    volume: str = "12345678",
    trading_value: str = "870000000000",
) -> Dict[str, str]:
    return {
        "종목코드": code,
        "현재가": close_p,
        "거래량": volume,
        "거래대금": trading_value,
        "일자": trade_date,
        "시가": open_p,
        "고가": high_p,
        "저가": low_p,
        "수정주가구분": "0",
        "수정비율": "",
        "대업종구분": "1",
        "소업종구분": "2",
        "종목정보": "",
        "수정주가이벤트": "",
        "전일종가": "70000",
    }


def _generate_trading_dates(count: int, end_date: str = "20261218") -> List[str]:
    """Generate `count` weekday YYYYMMDD dates ending on or before end_date (newest first)."""
    cur = datetime.strptime(end_date, "%Y%m%d")
    out: List[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur -= timedelta(days=1)
    return out


def _clean_scanner() -> Tuple[str, List[str]]:
    return "CLEAN", ["CLEAN_BASIS:unit_test"]


class _CollectorFixture:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()

    def tearDown(self) -> None:
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        delete_test_registry_key(self.registry_key)
        delete_test_registry_key(self.registry_key + "_other")
        self._tmp.cleanup()

    def _guard(
        self,
        ocx: FakeKiwoomOCX,
        budget: Optional[PersistentCallBudget] = None,
        scanner: Callable[[], Tuple[str, List[str]]] = _clean_scanner,
    ) -> DailyBarGuard:
        bud = budget or self._open_budget()
        gateway = build_gateway(
            ocx,
            bud,
            ["005930"],
            process_scanner=scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
        return DailyBarGuard(gateway, bud, ["005930"])

    def _provision(self, ledger: Path, protected: Path, quiet_hold_sec: float = 0.0) -> None:
        provision_first_install(
            ledger,
            protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=quiet_hold_sec,
            registry_key=self.registry_key,
        )

    def _open_budget(self, quiet_hold_sec: float = 0.0, **budget_kw: Any) -> PersistentCallBudget:
        ledger = self.root / "state" / "rate_ledger"
        journal = ledger / PersistentCallBudget.JOURNAL_NAME
        registry = witness_paths(self.protected)["registry"]
        if not registry.exists() and not journal.exists():
            self._provision(ledger, self.protected, quiet_hold_sec=quiet_hold_sec)
        return PersistentCallBudget(
            ledger,
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=quiet_hold_sec,
            **budget_kw,
        )

    def _make_collector(
        self,
        ocx: FakeKiwoomOCX,
        *,
        codes: Optional[List[str]] = None,
        allow_continuation: bool = False,
        max_per_minute: int = 40,
        max_per_hour: int = 250,
        min_interval_sec: float = 1.5,
        tr_timeout_sec: float = 0.05,
        process_scanner: Callable[[], Tuple[str, List[str]]] = _clean_scanner,
    ) -> DailyBarCollector:
        cfg = DailyCollectorConfig(
            storage_root=self.root,
            protected_root=self.protected,
            registry_key=self.registry_key,
            allow_continuation=allow_continuation,
            max_per_minute=max_per_minute,
            max_per_hour=max_per_hour,
            min_interval_sec=min_interval_sec,
            tr_timeout_sec=tr_timeout_sec,
        )
        if not witness_paths(self.protected)["registry"].exists():
            self._provision(cfg.ledger_dir, self.protected, quiet_hold_sec=cfg.first_run_quiet_hold_sec)
            self.clock.advance(cfg.first_run_quiet_hold_sec + 1.0)
        budget = PersistentCallBudget(
            cfg.ledger_dir,
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            min_interval_sec=cfg.min_interval_sec,
            max_per_second=cfg.max_per_second,
            max_per_minute=cfg.max_per_minute,
            max_per_hour=cfg.max_per_hour,
            max_attempts_per_stock=cfg.max_attempts_per_stock,
            quiet_hold_sec=cfg.first_run_quiet_hold_sec,
        )
        hostile = process_scanner is not _clean_scanner
        gateway = build_gateway(
            ocx,
            budget,
            codes or ["005930"],
            fixed_adjust_flag="1",
            allow_continuation=allow_continuation,
            process_scanner=_clean_scanner if hostile else process_scanner,
            audit_path=cfg.scan_audit_path,
        )
        collector = DailyBarCollector(
            gateway=gateway,
            config=cfg,
            allowed_stock_codes=codes or ["005930"],
            fixed_adjust_flag="1",
            budget=budget,
            process_scanner=_clean_scanner if hostile else process_scanner,
            clock=self.clock,
            sleep_fn=self.clock.advance,
        )
        collector.guard.arm_mock_session()
        if hostile:
            collector.use_process_scanner(process_scanner)
        return collector


class DailyCollectorFakeOCXTests(_CollectorFixture, unittest.TestCase):
    def test_01_normal_response_and_trading_value_parsing(self) -> None:
        rows = [_make_row("20261218", trading_value="870,000,000,000")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218", stock_name="삼성전자")
        self.assertEqual(res.status, "OK")
        self.assertEqual(len(res.bars), 1)
        b = res.bars[0]
        self.assertEqual(b.trade_date, "20261218")
        self.assertEqual(b.close_price, 70500)
        self.assertEqual(b.volume, 12345678)
        self.assertEqual(b.trading_value_raw, "870,000,000,000")
        self.assertEqual(b.trading_value_assumed_krw, 870_000_000_000)
        self.assertEqual(b.trading_value_unit_status, "PROVISIONAL")
        # Recalculate assuming THOUSAND_KRW without modifying raw
        updated = col.storage.recalculate_assumed_krw(new_unit="THOUSAND_KRW", new_status="PROVISIONAL_TEST")
        self.assertEqual(updated, 1)
        stored = col.storage.fetch_bars("005930")[0]
        self.assertEqual(stored["trading_value_raw"], "870,000,000,000")
        self.assertEqual(stored["trading_value_assumed_krw"], 870_000_000_000 * 1000)
        csv_path = col.storage.export_csv("005930_test.csv", stock_code="005930")
        self.assertTrue(csv_path.is_file())

    def test_02_empty_trading_value_not_replaced_with_zero(self) -> None:
        rows = [_make_row("20261218", trading_value="")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "PARSE_ERROR")
        self.assertIsNone(res.bars[0].trading_value_raw)
        self.assertIsNone(res.bars[0].trading_value_assumed_krw)
        self.assertTrue(any("MISSING_TRADING_VALUE" in e for e in res.validation.errors))

    def test_03_empty_volume_not_replaced_with_zero(self) -> None:
        rows = [_make_row("20261218", volume="   ")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "PARSE_ERROR")
        self.assertIsNone(res.bars[0].volume)
        self.assertTrue(any("MISSING_VOLUME" in e for e in res.validation.errors))

    def test_04_twenty_trading_days_and_reverse_order_sorting(self) -> None:
        dates_desc = _generate_trading_dates(20, "20261218")
        rows = [_make_row(d) for d in dates_desc]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertTrue(res.validation.has_20_trading_days)
        self.assertEqual(res.validation.unique_trade_dates, 20)
        parsed_dates = [b.trade_date for b in res.bars]
        self.assertEqual(parsed_dates, sorted(dates_desc))
        self.assertIn("RAW_RESPONSE_WAS_DESCENDING_SORTED_BY_TRADE_DATE", res.validation.warnings)

    def test_05_600_rows_response(self) -> None:
        dates_desc = _generate_trading_dates(600, "20261218")
        rows = [_make_row(d) for d in dates_desc]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.validation.row_count, 600)
        self.assertEqual(res.validation.unique_trade_dates, 600)

    def test_06_duplicate_trade_date_detected(self) -> None:
        rows = [_make_row("20261218"), _make_row("20261218")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "PARSE_ERROR")
        self.assertIn("20261218", res.validation.duplicate_dates)

    def test_07_invalid_price_high_lt_low(self) -> None:
        rows = [_make_row("20261218", open_p="70000", high_p="69000", low_p="71000", close_p="70000")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "PARSE_ERROR")
        self.assertTrue(any("HIGH_LT_LOW" in e for e in res.validation.errors))

    def test_08_tr_return_error_non_retryable_and_hard_stop(self) -> None:
        ocx_202 = FakeKiwoomOCX(scripted_responses=[{"ret": -202}])
        col = self._make_collector(ocx_202)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "FETCH_FAILED_FINAL")
        self.assertEqual(res.attempts_used, 1)

        self.clock.advance(2.0)
        ocx_209 = FakeKiwoomOCX(scripted_responses=[{"ret": -209, "msg": "시세조회제한"}])
        col2 = self._make_collector(ocx_209, codes=["000660"])
        res2 = col2.collect_stock("000660", "20261218")
        self.assertEqual(res2.status, "STOPPED_RATE_LIMIT")
        self.assertEqual(col2.budget.stopped_reason, "RATE_MESSAGE")

    def test_09_tr_timeout_and_retry_up_to_3_attempts(self) -> None:
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "timeout": True},
                {"ret": 0, "timeout": True},
                {"ret": 0, "rows": [_make_row("20261218")]},
            ]
        )
        col = self._make_collector(ocx, tr_timeout_sec=0.05)
        res = col.collect_stock("005930", "20261218", wait_for_budget=True)
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.attempts_used, 3)
        self.assertEqual(col.budget.rolling_counts()["3600s"], 3)

    def test_10_budget_exceeded_defers_without_calling_ocx(self) -> None:
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "rows": [_make_row("20261218")]},
                {"ret": 0, "rows": [_make_row("20261218")]},
            ]
        )
        col = self._make_collector(ocx, codes=["005930", "000660"], max_per_hour=1)
        res1 = col.collect_stock("005930", "20261218")
        self.assertEqual(res1.status, "OK")
        self.clock.advance(2.0)
        res2 = col.collect_stock("000660", "20261218", wait_for_budget=False)
        self.assertEqual(res2.status, "BUDGET_DEFERRED")
        self.assertIn("HOUR_LIMIT", res2.fail_reason)

    def test_11_counter_survives_restart_and_crash_intent_counts(self) -> None:
        b1 = self._open_budget()
        b1.record_intent(
            request_id="req-crash-1",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        # Simulate abrupt process crash before TR_RESULT is written.
        b2 = self._open_budget()
        self.assertEqual(b2.rolling_counts()["3600s"], 1)
        self.assertEqual(b2.attempts_for_stock("005930", "20261218"), 1)
        self.assertEqual(b2.missing_result_request_ids(), ["req-crash-1"])

    def test_12_corrupt_ledger_halts_calls(self) -> None:
        b1 = self._open_budget()
        b1.record_intent(
            request_id="req-1",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        # Tamper with journal line hash
        jpath = self.root / "state" / "rate_ledger" / PersistentCallBudget.JOURNAL_NAME
        jpath.write_text(jpath.read_text(encoding="utf-8").replace("005930", "999999"), encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_13_duplicate_collector_and_process_exclusion_blocked(self) -> None:
        lock_path = self.root / "state" / "openapi_session.lock"
        lock1 = ExclusiveSessionLock(lock_path, pid_alive_fn=lambda pid: True)
        lock2 = ExclusiveSessionLock(lock_path, pid_alive_fn=lambda pid: True)
        lock1.acquire()
        try:
            with self.assertRaises(ProcessExclusionError):
                lock2.acquire()
        finally:
            lock1.release()

        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col_main = self._make_collector(ocx, process_scanner=lambda: ("MAIN_PY", ["MAIN_PY"]))
        with self.assertRaises(ProcessExclusionError):
            col_main.collect_stock("005930", "20261218")

        col_unk = self._make_collector(ocx, process_scanner=lambda: ("UNKNOWN", ["SCAN_FAILED"]))
        with self.assertRaises(ProcessExclusionError):
            col_unk.collect_stock("005930", "20261218")

    def test_14_guard_blocks_sendorder_disallowed_tr_account_and_commterminate(self) -> None:
        ocx = FakeKiwoomOCX()
        budget = self._open_budget()
        guard = self._guard(ocx, budget)

        for sig, args in [
            ("SendOrder(QString, QString, QString, int, QString, int, int, QString, QString)", ("rq", "0101", "acc", 1, "005930", 1, 0, "03", "")),
            ("CommTerminate()", ()),
            ("SetRealReg(QString, QString, QString, QString)", ("8101", "005930", "10", "0")),
            ("GetLoginInfo(QString)", ("ACCNO",)),
            ("GetLoginInfo(QString)", ("USER_ID",)),
        ]:
            with self.assertRaises(DailyGuardViolation):
                guard.dynamic_call(sig, *args)

        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-bad-tr",
                rq_name="계좌평가",
                tr_code="opw00018",
                prev_next=0,
                call_class="INITIAL",
            )
        # Ensure none of the blocked calls reached FakeOCX
        reached_names = [sig.split("(", 1)[0] for sig, _ in ocx.calls]
        self.assertNotIn("SendOrder", reached_names)
        self.assertNotIn("CommTerminate", reached_names)
        self.assertNotIn("SetRealReg", reached_names)
        self.assertNotIn("CommRqData", reached_names)

    def test_15_raw_immutability_and_change_history(self) -> None:
        rows_v1 = [_make_row("20261218", close_p="70500", trading_value="870000000000")]
        rows_v2 = [_make_row("20261218", close_p="70600", trading_value="880000000000")]
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "rows": rows_v1},
                {"ret": 0, "rows": rows_v2},
            ]
        )
        col = self._make_collector(ocx)
        r1 = col.collect_stock("005930", "20261218")
        self.assertEqual(r1.storage_stats["inserted"], 1)
        self.clock.advance(2.0)
        r2 = col.collect_stock("005930", "20261218")
        self.assertEqual(r2.storage_stats["history_changed"], 1)

        # Original daily_bars row must remain unchanged (70500 / 870000000000)
        bars = col.storage.fetch_bars("005930")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["close_price"], 70500)
        self.assertEqual(bars[0]["trading_value_raw"], "870000000000")

        # Change recorded in history; both raw responses preserved append-only
        hist = col.storage.fetch_history("005930")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["change_type"], "VALUE_CHANGED")
        self.assertEqual(col.storage.count_raw_responses(), 2)
        raw_lines = col.storage.raw_jsonl_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), 2)

    def test_16_continuation_counted_as_separate_call_and_cli_blocks_live_ocx(self) -> None:
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "prev_next": "2", "rows": [_make_row("20261218")]},
                {"ret": 0, "prev_next": "0", "rows": [_make_row("20261217")]},
            ]
        )
        col = self._make_collector(ocx, allow_continuation=True)
        res = col.collect_stock("005930", "20261218", wait_for_budget=True)
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.attempts_used, 2)
        self.assertEqual(col.budget.rolling_counts()["3600s"], 2)

        # CLI blocks --live-ocx without approval
        rc = cli_main(["--base-date", "20261218", "--storage-root", str(self.root), "--live-ocx"])
        self.assertEqual(rc, 2)

    def test_17_static_isolation_no_main_or_engine_imports(self) -> None:
        import ast

        pkg_dir = Path(__file__).resolve().parent.parent / "tools" / "daily_collector"
        forbidden_modules = {"main", "order_safety", "stage2c_safe_runner", "tools.stage2c_safe_runner"}
        for py in pkg_dir.glob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name, forbidden_modules, f"Forbidden import {alias.name} in {py.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertNotIn(mod, forbidden_modules, f"Forbidden from-import {mod} in {py.name}")


class _HeaderFailBudget(PersistentCallBudget):
    def _write_header_file(self, text: str) -> None:
        raise OSError("header write failed")


class DailyCollectorD92Tests(_CollectorFixture, unittest.TestCase):
    def _guard(self, ocx: FakeKiwoomOCX, budget: Optional[PersistentCallBudget] = None) -> DailyBarGuard:
        bud = budget or self._open_budget()
        gateway = build_gateway(
            ocx,
            bud,
            ["005930"],
            process_scanner=_clean_scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
        return DailyBarGuard(gateway, bud, ["005930"])

    def _stage(self, guard: DailyBarGuard) -> None:
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")

    def test_d92_python_with_ocx_module_is_not_clean(self) -> None:
        status, hits, _evidence = classify_process_snapshot(
            [
                {
                    "pid": 50,
                    "name": "python.exe",
                    "path": r"C:\Python39-32\python.exe",
                    "cmdline": "tools\\run_something.py",
                    "modules": ["KHOpenAPI.ocx", "python39.dll"],
                    "inspect_error": None,
                }
            ],
            self_pid=10,
        )
        self.assertEqual(status, "OTHER_OCX")
        self.assertIn("OTHER_OCX", hits)
        clean, _rules, _evidence = classify_process_snapshot(
            [
                {
                    "pid": 10,
                    "name": "python.exe",
                    "path": r"C:\Python39-32\python.exe",
                    "cmdline": "collector.py",
                    "modules": ["KHOpenAPI.ocx"],
                    "inspect_error": None,
                },
                {
                    "pid": 11,
                    "name": "notepad.exe",
                    "path": r"C:\Windows\notepad.exe",
                    "cmdline": "",
                    "modules": ["notepad.exe"],
                    "inspect_error": None,
                },
            ],
            self_pid=10,
        )
        self.assertEqual(clean, "CLEAN")

    def test_d92_module_inspect_error_is_unknown(self) -> None:
        status, hits, _evidence = classify_process_snapshot(
            [
                {
                    "pid": 4,
                    "name": "System",
                    "path": "",
                    "cmdline": "",
                    "modules": None,
                    "inspect_error": "Access is denied",
                }
            ],
            self_pid=10,
        )
        self.assertEqual(status, "UNKNOWN")
        self.assertTrue(any(item.startswith("UNINSPECTABLE:") for item in hits))
        self.assertIn("4", hits[0])

    def test_d92_unknown_blocks_collection(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col = self._make_collector(ocx, process_scanner=lambda: ("UNKNOWN", ["UNINSPECTABLE:4"]))
        with self.assertRaises(ProcessExclusionError):
            col.collect_stock("005930", "20261218")
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d92_marker_ledger_mismatch_blocks_without_recreate(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-keep",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        journal = self.root / "state" / "rate_ledger" / PersistentCallBudget.JOURNAL_NAME
        journal.unlink()
        with self.assertRaises(LedgerMissingBlocked):
            self._open_budget()
        self.assertFalse(journal.exists())
        other_ledger = Path(self._tmp.name) / "other_ledger"
        other_protected = Path(self._tmp.name) / "other_protected"
        provision_first_install(
            other_ledger,
            other_protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=0.0,
            registry_key=self.registry_key + "_other",
        )
        marker = witness_paths(other_protected)["marker"]
        journal_only = other_ledger / PersistentCallBudget.JOURNAL_NAME
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.SetFileAttributesW(str(marker), 0x80)
        marker.unlink()
        with self.assertRaises(LedgerMissingBlocked):
            PersistentCallBudget(
                other_ledger,
                protected_root=other_protected,
                registry_key=self.registry_key + "_other",
                clock=self.clock,
            )
        self.assertTrue(journal_only.exists())

        fresh_ledger = Path(self._tmp.name) / "empty_ledger"
        fresh_protected = Path(self._tmp.name) / "empty_protected"
        with self.assertRaises(LedgerNotInitialized):
            PersistentCallBudget(
                fresh_ledger,
                protected_root=fresh_protected,
                registry_key=self.registry_key + "_fresh",
                clock=self.clock,
            )
        self.assertFalse((fresh_ledger / PersistentCallBudget.JOURNAL_NAME).exists())

    def test_d92_first_run_quiet_hold_blocks_tr(self) -> None:
        budget = self._open_budget(quiet_hold_sec=3600.0)
        self.assertTrue(budget.quiet_hold_active())
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        self._stage(guard)
        with self.assertRaises(QuietHoldError):
            guard.comm_rq_opt10081(
                request_id="req-hold",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        self.clock.advance(3601.0)
        self.assertFalse(budget.quiet_hold_active())

    def test_d92_header_failure_poisons_and_blocks_next_tr(self) -> None:
        ready = self._open_budget()
        poisoned = _HeaderFailBudget(
            ready.ledger_dir,
            protected_root=ready.protected_root,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=0.0,
        )
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx, poisoned)
        guard.arm_mock_session()
        self._stage(guard)
        with self.assertRaises(OSError):
            guard.comm_rq_opt10081(
                request_id="req-poison",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertTrue(poisoned.poisoned)
        self.assertEqual(poisoned.poison_reason, "HEADER_WRITE_FAILED")
        with self.assertRaises(BudgetPoisonedError):
            guard.comm_rq_opt10081(
                request_id="req-poison-2",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        self.assertEqual(poisoned.rolling_counts()["3600s"], 1)

    def test_d92_partial_journal_and_sequence_mismatch_fail_closed(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-partial",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        journal = budget.journal_path
        original = journal.read_text(encoding="utf-8")
        with open(journal, "a", encoding="utf-8", newline="\n") as handle:
            handle.write('{"seq":2,"record_type":"TR_INTENT"')
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()
        journal.write_text(original, encoding="utf-8")
        gap = {
            "record_type": "TR_INTENT",
            "request_id": "req-gap",
            "parent_request_id": "",
            "call_class": "INITIAL",
            "stock_code": "005930",
            "base_date": "20261218",
            "adjust_flag": "1",
            "prev_next": 0,
            "attempt_no": 2,
            "screen_no": "7102",
            "tr_code": "opt10081",
            "started_at_ts": self.clock.wall(),
            "started_monotonic_ms": self.clock.mono_ms(),
            "boot_id": self.clock.boot_id(),
            "request_started_at_utc": "2026-12-18T00:00:00+00:00",
            "counts_toward_budget": "Y",
            "seq": 3,
        }
        gap["line_sha256"] = _line_hash(gap)
        with open(journal, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(gap, sort_keys=True, separators=(",", ":")) + "\n")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_d92_restart_and_monotonic_recovery_ignore_wall_jump(self) -> None:
        budget = self._open_budget(max_per_hour=1)
        budget.record_intent(
            request_id="req-mono",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.clock.advance_wall_only(3600.0)
        restarted = self._open_budget(max_per_hour=1)
        self.assertEqual(restarted.rolling_counts()["3600s"], 1)
        self.assertEqual(restarted.missing_result_request_ids(), ["req-mono"])
        ok, reason = restarted.can_issue_now("000660", "20261218")
        self.assertFalse(ok)
        self.assertIn("HOUR_LIMIT", reason)

    def test_d92_wall_clock_backward_is_clock_anomaly(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-back",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.clock.advance_wall_only(-7200.0)
        with self.assertRaises(BudgetPoisonedError) as ctx:
            budget.record_intent(
                request_id="req-back-2",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7102",
                tr_code="opt10081",
                call_class="INITIAL",
            )
        self.assertIn("CLOCK_ANOMALY", str(ctx.exception))
        self.assertTrue(budget.poisoned)
        reopened = self._open_budget()
        self.assertTrue(reopened.poisoned)
        self.assertEqual(reopened.poison_reason, "CLOCK_ANOMALY")
        with self.assertRaises(BudgetPoisonedError):
            reopened.record_intent(
                request_id="req-back-3",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7103",
                tr_code="opt10081",
                call_class="INITIAL",
            )

    def test_d92_reboot_starts_quiet_hold_without_deleting_history(self) -> None:
        budget = self._open_budget(quiet_hold_sec=3600.0)
        self.clock.advance(3601.0)
        budget = self._open_budget(quiet_hold_sec=3600.0)
        budget.record_intent(
            request_id="req-before-reboot",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.clock.set_boot("boot-after-reboot")
        rebooted = self._open_budget(quiet_hold_sec=3600.0)
        self.assertTrue(rebooted.quiet_hold_active())
        self.assertEqual(rebooted.attempts_for_stock("005930", "20261218"), 1)
        self.assertEqual(rebooted.rolling_counts()["3600s"], 0)
        with self.assertRaises(QuietHoldError):
            rebooted.record_intent(
                request_id="req-after-reboot",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7102",
                tr_code="opt10081",
                call_class="INITIAL",
            )

    def test_d92_login_state_machine_blocks_until_mock_confirmed(self) -> None:
        ocx = FakeKiwoomOCX(server_gubun="1")
        guard = self._guard(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard.connect()
        self.assertNotIn("CommConnect", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

        guard.confirm_user_selected_mock()
        self._stage(guard)
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-before-login",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        guard.connect()
        guard.mark_login_success()
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-before-gubun",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

        real = FakeKiwoomOCX(server_gubun="0")
        real_guard = self._guard(real)
        real_guard.confirm_user_selected_mock()
        real_guard.connect()
        real_guard.mark_login_success()
        real_guard.begin_server_type_check()
        with self.assertRaises(DailyGuardViolation):
            real_guard.confirm_mock_server()
        self.assertEqual(real_guard.state, "BLOCKED")
        with self.assertRaises(DailyGuardViolation):
            real_guard.connect()
        self.assertEqual(sum(1 for sig, _ in real.calls if sig.startswith("CommConnect")), 1)
        self._stage(real_guard)
        with self.assertRaises(DailyGuardViolation):
            real_guard.comm_rq_opt10081(
                request_id="req-real",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )

        allowed = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        allowed_guard = self._guard(allowed)
        allowed_guard.arm_mock_session()
        self.assertEqual(allowed_guard.state, "TR_ALLOWED")
        self._stage(allowed_guard)
        ret, _screen = allowed_guard.comm_rq_opt10081(
            request_id="req-mock-ok",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        self.assertEqual(ret, 0)
        self.assertIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in allowed.calls])
        with self.assertRaises(DailyGuardViolation):
            allowed_guard.dynamic_call(
                "SendOrder(QString, QString, QString, int, QString, int, int, QString, QString)",
                "rq",
                "0101",
                "acc",
                1,
                "005930",
                1,
                0,
                "03",
                "",
            )
        self.assertNotIn("SendOrder", [sig.split("(", 1)[0] for sig, _ in allowed.calls])

    def test_d92_access_denied_pid_is_not_treated_as_dead(self) -> None:
        self.assertTrue(interpret_open_process(0, 5))
        self.assertFalse(interpret_open_process(0, 87))
        self.assertTrue(interpret_open_process(1, 0))

    def test_d92_monotonic_backward_is_clock_anomaly(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-mono-back",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.clock._mono -= 10_000
        with self.assertRaises((BudgetPoisonedError, ClockAnomalyError)):
            budget.record_intent(
                request_id="req-mono-back-2",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7102",
                tr_code="opt10081",
                call_class="INITIAL",
            )
        self.assertEqual(budget.poison_reason, "CLOCK_ANOMALY")


class DailyCollectorD94Tests(_CollectorFixture, unittest.TestCase):
    def _guard(
        self,
        ocx: FakeKiwoomOCX,
        budget: Optional[PersistentCallBudget] = None,
        scanner: Callable[[], Tuple[str, List[str]]] = _clean_scanner,
    ) -> DailyBarGuard:
        bud = budget or self._open_budget()
        gateway = build_gateway(
            ocx,
            bud,
            ["005930"],
            process_scanner=scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
        return DailyBarGuard(gateway, bud, ["005930"])

    def _holds_raw(self, obj: Any, target: Any, seen: Optional[set] = None) -> bool:
        if seen is None:
            seen = set()
        if id(obj) in seen:
            return False
        seen.add(id(obj))
        if obj is target:
            return True
        if isinstance(obj, (str, bytes, int, float, type(None), bool)):
            return False
        if isinstance(obj, dict):
            return any(self._holds_raw(value, target, seen) for value in obj.values())
        if isinstance(obj, (list, tuple, set)):
            return any(self._holds_raw(value, target, seen) for value in obj)
        attributes = getattr(obj, "__dict__", None)
        if isinstance(attributes, dict):
            return any(self._holds_raw(value, target, seen) for value in attributes.values())
        return False

    def test_d94_t01_collector_does_not_store_raw_ocx(self) -> None:
        ocx = FakeKiwoomOCX()
        collector = self._make_collector(ocx)
        self.assertFalse(self._holds_raw(collector, ocx))
        self.assertFalse(hasattr(collector, "_ocx"))
        self.assertFalse(hasattr(collector, "ocx"))

    def test_d94_t02_dynamiccall_only_inside_gateway(self) -> None:
        import ast

        root = Path(__file__).resolve().parent.parent / "tools" / "daily_collector"
        collector_tree = ast.parse((root / "daily_collector.py").read_text(encoding="utf-8"))
        self.assertFalse(any(isinstance(node, ast.Attribute) and node.attr == "dynamicCall" for node in ast.walk(collector_tree)))
        guard_tree = ast.parse((root / "daily_guard.py").read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(guard_tree) if isinstance(node, ast.Attribute) and node.attr == "dynamicCall"]
        self.assertEqual(len(calls), 1)

    def test_d94_t03_external_dynamiccall_blocked(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard.dynamic_call("SendOrder(QString)", "x")
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke("CommTerminate()")
        self.assertNotIn("SendOrder", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        self.assertNotIn("CommTerminate", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d94_t04_no_ocx_accessor(self) -> None:
        ocx = FakeKiwoomOCX()
        collector = self._make_collector(ocx)
        for obj in (collector, collector.guard):
            names = [name.lower() for name in dir(obj)]
            self.assertFalse(any(name in names for name in ("get_ocx", "raw_ocx", "ocx", "_ocx")))

    def test_d94_t05_deleted_journal_stays_blocked(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-del",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        budget.journal_path.unlink()
        with self.assertRaises(LedgerMissingBlocked):
            self._open_budget()
        with self.assertRaises(AlreadyInitialized):
            initialize_install(budget.ledger_dir, self.protected, self.clock, confirmed=True, quiet_hold_sec=0.0)
        self.assertFalse(budget.journal_path.exists())

    def test_d94_t06_marker_mismatch_blocked(self) -> None:
        budget = self._open_budget()
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.SetFileAttributesW(str(budget.marker_path), 0x80)
        budget.marker_path.unlink()
        with self.assertRaises(LedgerMissingBlocked):
            self._open_budget()

    def test_d94_t07_damaged_registry_blocked(self) -> None:
        self._open_budget()
        registry = witness_paths(self.protected)["registry"]
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.SetFileAttributesW(str(registry), 0x80)
        registry.write_text("{damaged", encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_d94_t08_backup_restore_keeps_sequence(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-a",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.clock.advance(2)
        budget.record_intent(
            request_id="req-b",
            stock_code="000660",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7102",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        budget.journal_path.write_text(budget.journal_path.read_text(encoding="utf-8") + "{partial", encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()
        last = restore_ledger_from_backup(budget.ledger_dir, self.protected, confirmed=True)
        self.assertEqual(last, 2)
        self.clock.advance(2)
        restored = self._open_budget(max_per_second=5)
        self.assertEqual(restored.last_seq, 2)
        nxt = restored.record_intent(
            request_id="req-c",
            stock_code="035420",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7103",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        self.assertEqual(nxt.seq, 3)
        history = witness_paths(self.protected)["recovery_history"].read_text(encoding="utf-8")
        self.assertIn("RESTORE_BACKUP", history)

    def test_d94_t09_t10_concurrent_intents_have_unique_sequences(self) -> None:
        import threading

        budget = self._open_budget(max_per_second=5)
        barrier = threading.Barrier(2)
        found = []
        errors = []

        def worker(stock: str, request_id: str) -> None:
            barrier.wait()
            try:
                record = budget.record_intent(
                    request_id=request_id,
                    stock_code=stock,
                    base_date="20261218",
                    adjust_flag="1",
                    screen_no="7101",
                    tr_code="opt10081",
                    call_class="INITIAL",
                )
                found.append(record.seq)
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("005930", "req-t1")),
            threading.Thread(target=worker, args=("000660", "req-t2")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(found), [1, 2])
        self.assertTrue(budget.lock_health()["balanced"])

    def test_d94_t11_same_stock_concurrent_request_blocked(self) -> None:
        import threading

        budget = self._open_budget()
        barrier = threading.Barrier(2)
        ok = []
        blocked = []

        def worker(request_id: str) -> None:
            barrier.wait()
            try:
                budget.record_intent(
                    request_id=request_id,
                    stock_code="005930",
                    base_date="20261218",
                    adjust_flag="1",
                    screen_no="7101",
                    tr_code="opt10081",
                    call_class="INITIAL",
                )
                ok.append(request_id)
            except Exception as exc:
                blocked.append(exc)

        threads = [threading.Thread(target=worker, args=(f"req-same-{i}",)) for i in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(blocked), 1)
        self.assertIn("INFLIGHT_DUPLICATE", str(blocked[0]))

    def test_d94_t12_lock_exception_is_fail_closed(self) -> None:
        class BoomBackup(PersistentCallBudget):
            def _mirror_backup(self) -> None:
                raise OSError("backup failed")

        ready = self._open_budget()
        budget = BoomBackup(
            ready.ledger_dir,
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=0.0,
        )
        with self.assertRaises(OSError):
            budget.record_intent(
                request_id="req-lock",
                stock_code="005930",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7101",
                tr_code="opt10081",
                call_class="INITIAL",
            )
        self.assertTrue(budget.poisoned)
        self.assertTrue(budget.lock_health()["balanced"])
        with self.assertRaises(BudgetPoisonedError):
            budget.record_intent(
                request_id="req-lock-2",
                stock_code="000660",
                base_date="20261218",
                adjust_flag="1",
                screen_no="7102",
                tr_code="opt10081",
                call_class="INITIAL",
            )

    def test_d94_t13_t14_string_and_path_modules_detect_ocx(self) -> None:
        status, _hits, _evidence = classify_process_snapshot(
            [
                {
                    "pid": 50,
                    "name": "python.exe",
                    "path": r"C:\Python39-32\python.exe",
                    "cmdline": "tool.py",
                    "modules": "KHOpenAPI.ocx",
                    "inspect_error": None,
                }
            ],
            self_pid=10,
        )
        self.assertEqual(status, "OTHER_OCX")
        path_status, _path_hits, _path_evidence = classify_process_snapshot(
            [
                {
                    "pid": 51,
                    "name": "host.exe",
                    "path": r"C:\OpenAPI\khopenapi.ocx",
                    "cmdline": "",
                    "modules": [{"path": r"C:\OpenAPI\KHOpenAPI.ocx"}],
                    "inspect_error": None,
                }
            ],
            self_pid=10,
        )
        self.assertEqual(path_status, "OTHER_OCX")

    def test_d94_t15_scan_before_connect(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx, scanner=lambda: ("UNKNOWN", ["UNINSPECTABLE:4"]))
        guard.confirm_user_selected_mock()
        with self.assertRaises(ProcessExclusionError):
            guard.connect()
        self.assertNotIn("CommConnect", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d94_t16_t17_rescan_before_comm_rq_blocks_tr(self) -> None:
        calls = {"n": 0}

        def scanner() -> Tuple[str, List[str]]:
            calls["n"] += 1
            if calls["n"] == 1:
                return "CLEAN", ["CLEAN_BASIS:before_connect"]
            return "UNKNOWN", ["UNINSPECTABLE:9"]

        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx, scanner=scanner)
        guard.arm_mock_session()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(ProcessExclusionError):
            guard.comm_rq_opt10081(
                request_id="req-rescan",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d94_t18_scan_audit_records_status_and_pids(self) -> None:
        def scanner() -> tuple:
            return ("CLEAN", ["CLEAN_BASIS:audited"], {"pids": [11, 12], "self_pid": 10, "unknown_pids": []})

        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx, scanner=scanner)
        guard.confirm_user_selected_mock()
        guard.connect()
        text = witness_paths(self.protected)["scan_audit"].read_text(encoding="utf-8")
        self.assertIn("BEFORE_CONNECT", text)
        self.assertIn("CLEAN", text)
        self.assertIn("11", text)

    def test_d94_t19_sendorder_still_blocked_after_tr_allowed(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        guard.arm_mock_session()
        self.assertEqual(guard.state, "TR_ALLOWED")
        with self.assertRaises(DailyGuardViolation):
            guard.dynamic_call(
                "SendOrder(QString, QString, QString, int, QString, int, int, QString, QString)",
                "rq",
                "0101",
                "acc",
                1,
                "005930",
                1,
                0,
                "03",
                "",
            )
        self.assertNotIn("SendOrder", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d94_t20_restart_reloads_journal_and_marker(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-restart",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        reopened = self._open_budget()
        self.assertTrue(reopened.marker_path.exists())
        self.assertTrue(witness_paths(self.protected)["registry"].exists())
        self.assertEqual(reopened.last_seq, 1)
        self.assertEqual(reopened.rolling_counts()["3600s"], 1)


class DailyCollectorD96Tests(_CollectorFixture, unittest.TestCase):
    def _worker_script(self) -> Path:
        path = Path(self._tmp.name) / "d96_worker.py"
        path.write_text(
            "\n".join(
                [
                    "import json, sys, time",
                    "from pathlib import Path",
                    r"sys.path.insert(0, r'C:\cursorAI_work')",
                    "from tests.test_daily_collector import FakeClock, FakeKiwoomOCX, _clean_scanner, _make_row",
                    "from tools.daily_collector.call_budget import PersistentCallBudget, RateLimitExceededError",
                    "from tools.daily_collector.daily_guard import DailyGuardViolation, build_gateway",
                    "ledger, protected, registry, stock, result_path, ready_path, go_path, hour = sys.argv[1:9]",
                    "clock = FakeClock()",
                    "budget = PersistentCallBudget(Path(ledger), protected_root=Path(protected), registry_key=registry, clock=clock, quiet_hold_sec=0.0, max_per_hour=int(hour), max_per_second=5, min_interval_sec=0.0)",
                    "ocx = FakeKiwoomOCX(scripted_responses=[{'ret': 0, 'rows': [_make_row('20261218', code=stock)]}])",
                    "gateway = build_gateway(ocx, budget, [stock], process_scanner=_clean_scanner)",
                    "gateway.arm_mock_session()",
                    "gateway.set_input_value('종목코드', stock)",
                    "gateway.set_input_value('기준일자', '20261218')",
                    "gateway.set_input_value('수정주가구분', '1')",
                    "Path(ready_path).write_text('1', encoding='utf-8')",
                    "deadline = time.time() + 20",
                    "while not Path(go_path).exists():",
                    "    if time.time() > deadline:",
                    "        raise SystemExit('go timeout')",
                    "    time.sleep(0.01)",
                    "payload = {'ok': False, 'error': '', 'commrq': 0, 'seq': None}",
                    "try:",
                    "    gateway.issue_opt10081(request_id='req-' + stock + '-' + str(Path(result_path).name), rq_name='주식일봉차트조회', tr_code='opt10081', prev_next=0, call_class='INITIAL')",
                    "    payload['ok'] = True",
                    "    payload['seq'] = budget.last_seq",
                    "except Exception as exc:",
                    "    payload['error'] = type(exc).__name__ + ':' + str(exc)",
                    "payload['commrq'] = sum(1 for sig, _args in ocx.calls if sig.startswith('CommRqData'))",
                    "Path(result_path).write_text(json.dumps(payload), encoding='utf-8')",
                ]
            ),
            encoding="utf-8",
        )
        return path

    def _run_two_workers(self, stocks: Tuple[str, str], hour: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, object]]]:
        import subprocess
        import time

        ledger = self.root / "state" / "rate_ledger"
        self._provision(ledger, self.protected, quiet_hold_sec=0.0)
        worker = self._worker_script()
        go = Path(self._tmp.name) / "go"
        procs = []
        results = []
        readies = []
        for idx, stock in enumerate(stocks):
            result = Path(self._tmp.name) / f"result{idx}.json"
            ready = Path(self._tmp.name) / f"ready{idx}"
            results.append(result)
            readies.append(ready)
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-X",
                        "utf8",
                        str(worker),
                        str(ledger),
                        str(self.protected),
                        self.registry_key,
                        stock,
                        str(result),
                        str(ready),
                        str(go),
                        str(hour),
                    ],
                    cwd=r"C:\cursorAI_work",
                )
            )
        deadline = time.time() + 25
        while not all(path.exists() for path in readies):
            if time.time() > deadline:
                for proc in procs:
                    proc.kill()
                self.fail("workers did not become ready")
            time.sleep(0.02)
        go.write_text("1", encoding="utf-8")
        for proc in procs:
            self.assertEqual(proc.wait(timeout=25), 0)
        payloads = [json.loads(path.read_text(encoding="utf-8")) for path in results]
        lines = [
            json.loads(line)
            for line in (ledger / "call_journal.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return payloads, lines

    def test_d96_t01_t02_t03_two_processes_one_reservation(self) -> None:
        payloads, lines = self._run_two_workers(("005930", "000660"), hour=1)
        successes = [item for item in payloads if item["ok"]]
        failures = [item for item in payloads if not item["ok"]]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIn("HOUR_LIMIT", failures[0]["error"])
        self.assertEqual(sum(item["commrq"] for item in payloads), 1)
        intents = [line for line in lines if line.get("record_type") == "TR_INTENT"]
        self.assertEqual(len(intents), 1)
        seqs = [line["seq"] for line in lines]
        self.assertEqual(len(seqs), len(set(seqs)))

    def test_d96_t04_same_stock_two_processes_blocked(self) -> None:
        payloads, lines = self._run_two_workers(("005930", "005930"), hour=5)
        self.assertEqual(sum(1 for item in payloads if item["ok"]), 1)
        self.assertEqual(sum(item["commrq"] for item in payloads), 1)
        intents = [line for line in lines if line.get("record_type") == "TR_INTENT"]
        self.assertEqual(len(intents), 1)

    def test_d96_t05_killed_lock_holder_releases_mutex(self) -> None:
        import subprocess
        import time

        from tools.daily_collector.ledger_lock import CrossProcessLedgerLock

        ledger = self.root / "state" / "rate_ledger"
        self._provision(ledger, self.protected, quiet_hold_sec=0.0)
        holder = Path(self._tmp.name) / "hold_lock.py"
        ready = Path(self._tmp.name) / "held"
        holder.write_text(
            "\n".join(
                [
                    "import sys, time",
                    "from pathlib import Path",
                    r"sys.path.insert(0, r'C:\cursorAI_work')",
                    "from tools.daily_collector.ledger_lock import CrossProcessLedgerLock",
                    "lock = CrossProcessLedgerLock(Path(sys.argv[1]))",
                    "lock.acquire()",
                    "Path(sys.argv[2]).write_text('1', encoding='utf-8')",
                    "time.sleep(30)",
                ]
            ),
            encoding="utf-8",
        )
        proc = subprocess.Popen([sys.executable, "-X", "utf8", str(holder), str(ledger), str(ready)])
        deadline = time.time() + 15
        while not ready.exists():
            if time.time() > deadline:
                proc.kill()
                self.fail("lock holder did not start")
            time.sleep(0.02)
        proc.kill()
        proc.wait(timeout=10)
        lock = CrossProcessLedgerLock(ledger, timeout_ms=5000)
        lock.acquire()
        try:
            budget = self._open_budget()
            self.assertEqual(budget.last_seq, 0)
            self.assertTrue(budget.journal_path.exists())
        finally:
            lock.release()

    def test_d96_t06_two_process_journal_stays_valid(self) -> None:
        _payloads, lines = self._run_two_workers(("005930", "000660"), hour=1)
        seq = 0
        for line in lines:
            self.assertEqual(line["seq"], seq + 1)
            self.assertEqual(line["line_sha256"], _line_hash(line))
            seq = line["seq"]
        reopened = self._open_budget()
        self.assertEqual(reopened.last_seq, seq)

    def test_d96_t07_damaged_stamp_blocked(self) -> None:
        self._open_budget()
        stamp = witness_paths(self.protected)["stamp"]
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.SetFileAttributesW(str(stamp), 0x80)
        stamp.write_text("{damaged", encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_d96_t08_registry_ledger_path_tamper_blocked(self) -> None:
        import winreg

        self._open_budget()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.registry_key, 0, winreg.KEY_READ | winreg.KEY_WRITE) as handle:
            raw, _kind = winreg.QueryValueEx(handle, "InstallRecord")
            payload = json.loads(raw)
            payload["ledger_path"] = str(Path(self._tmp.name) / "other_ledger")
            winreg.SetValueEx(handle, "InstallRecord", 0, winreg.REG_SZ, json.dumps(payload))
        with self.assertRaises(InstallUnverifiedBlocked):
            self._open_budget()

    def test_d96_t09_deleted_traces_cannot_reinitialize(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-old",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        import shutil

        shutil.rmtree(self.protected, ignore_errors=True)
        shutil.rmtree(budget.ledger_dir, ignore_errors=True)
        delete_test_registry_key(self.registry_key)
        with self.assertRaises(InstallUnverifiedBlocked):
            initialize_install(
                budget.ledger_dir,
                self.protected,
                self.clock,
                confirmed=True,
                quiet_hold_sec=0.0,
                registry_key=self.registry_key,
            )
        self.assertFalse((budget.ledger_dir / "call_journal.jsonl").exists())

    def test_d96_t10_backup_restore_keeps_sequence(self) -> None:
        budget = self._open_budget()
        budget.record_intent(
            request_id="req-restore",
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )
        budget.journal_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()
        last = restore_ledger_from_backup(budget.ledger_dir, self.protected, confirmed=True)
        self.assertEqual(last, 1)
        restored = self._open_budget()
        self.assertEqual(restored.last_seq, 1)
        self.assertEqual(restored.attempts_for_stock("005930", "20261218"), 1)

    def test_d96_t11_t15_gateway_direct_commrq_checks_state(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "CommRqData(QString, QString, int, QString)",
                ("주식일봉차트조회", "opt10081", 0, "7101"),
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        self.assertEqual(guard._budget.journal_path.read_text(encoding="utf-8").strip(), "")
        guard.arm_mock_session()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "CommRqData(QString, QString, int, QString)",
                ("주식일봉차트조회", "opt10081", 0, "7101"),
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d96_t12_tr_blocked_before_login_success(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        guard.confirm_user_selected_mock()
        guard.connect()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-before-login",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d96_t13_tr_blocked_before_server_check(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        guard.confirm_user_selected_mock()
        guard.connect()
        guard.mark_login_success()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-before-gubun",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d96_t14_non_mock_server_blocks_tr(self) -> None:
        ocx = FakeKiwoomOCX(server_gubun="0")
        guard = self._guard(ocx)
        guard.confirm_user_selected_mock()
        guard.connect()
        guard.mark_login_success()
        guard.begin_server_type_check()
        with self.assertRaises(DailyGuardViolation):
            guard.confirm_mock_server()
        self.assertEqual(guard.state, "BLOCKED")
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-real",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def _walk_public(self, obj: Any, target: Any, seen: Optional[set] = None) -> bool:
        if seen is None:
            seen = set()
        if id(obj) in seen:
            return False
        seen.add(id(obj))
        if obj is target:
            return True
        if isinstance(obj, (str, bytes, int, float, bool, type(None))):
            return False
        closure = getattr(obj, "__closure__", None)
        if closure:
            for cell in closure:
                try:
                    if self._walk_public(cell.cell_contents, target, seen):
                        return True
                except ValueError:
                    continue
        bound = getattr(obj, "__self__", None)
        if bound is not None and bound is not obj and self._walk_public(bound, target, seen):
            return True
        if isinstance(obj, dict):
            return any(self._walk_public(value, target, seen) for value in obj.values())
        if isinstance(obj, (list, tuple, set)):
            return any(self._walk_public(value, target, seen) for value in obj)
        attributes = getattr(obj, "__dict__", None)
        if isinstance(attributes, dict) and self._walk_public(attributes, target, seen):
            return True
        return False

    def test_d96_t16_t17_public_graph_has_no_raw_ocx(self) -> None:
        ocx = FakeKiwoomOCX()
        collector = self._make_collector(ocx)
        self.assertFalse(self._walk_public(collector, ocx))
        self.assertFalse(self._walk_public(collector.guard, ocx))
        self.assertFalse(self._walk_public(collector.guard._gateway, ocx))
        self.assertFalse(hasattr(collector, "ocx"))
        self.assertFalse(hasattr(collector.guard, "ocx"))

    def test_d96_t18_sendorder_blocked_on_every_public_path(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        guard.arm_mock_session()
        for caller in (guard.dynamic_call, lambda sig, *args: guard._gateway.invoke(sig, args)):
            with self.assertRaises(DailyGuardViolation):
                caller("SendOrder(QString)", "x")
        self.assertNotIn("SendOrder", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d96_t19_module_object_path_detected(self) -> None:
        class Module:
            filename = r"C:\OpenAPI\KHOpenAPI.ocx"

            def __str__(self) -> str:
                return "<module object>"

        status, _rules, _evidence = classify_process_snapshot(
            [{"pid": 44, "name": "host.exe", "path": r"C:\host.exe", "cmdline": "", "modules": [Module()], "inspect_error": None}],
            self_pid=1,
        )
        self.assertEqual(status, "OTHER_OCX")

    def test_d96_t20_pathlib_module_detected(self) -> None:
        status, _rules, _evidence = classify_process_snapshot(
            [
                {
                    "pid": 45,
                    "name": "host.exe",
                    "path": r"C:\host.exe",
                    "cmdline": "",
                    "modules": [Path(r"C:\OpenAPI\khopenapi.ocx")],
                    "inspect_error": None,
                }
            ],
            self_pid=1,
        )
        self.assertEqual(status, "OTHER_OCX")

    def test_d96_t21_permission_error_is_unknown(self) -> None:
        status, rules, _evidence = classify_process_snapshot(
            [{"pid": 8, "name": "System", "path": "", "cmdline": "", "modules": None, "inspect_error": "Access is denied"}],
            self_pid=1,
        )
        self.assertEqual(status, "UNKNOWN")
        self.assertTrue(any(rule.startswith("UNINSPECTABLE:") for rule in rules))

    def test_d96_t22_unknown_blocks_tr(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx, scanner=lambda: ("UNKNOWN", ["UNINSPECTABLE:4"]))
        guard.confirm_user_selected_mock()
        with self.assertRaises(ProcessExclusionError):
            guard.connect()
        self.assertNotIn("CommConnect", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d96_t23_scan_before_connect(self) -> None:
        self.test_d96_t22_unknown_blocks_tr()

    def test_d96_t24_scan_immediately_before_commrq(self) -> None:
        calls = {"n": 0}

        def scanner() -> Tuple[str, List[str]]:
            calls["n"] += 1
            if calls["n"] == 1:
                return "CLEAN", ["CLEAN_BASIS:before_connect"]
            return "UNKNOWN", ["UNINSPECTABLE:9"]

        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx, scanner=scanner)
        guard.arm_mock_session()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        with self.assertRaises(ProcessExclusionError):
            guard.comm_rq_opt10081(
                request_id="req-rescan",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertGreaterEqual(calls["n"], 2)
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])


if __name__ == "__main__":
    unittest.main()

## data/scalp/analysis/stage33d_universe/D9_1_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_DECISION_REGISTER.md
File name: D9_1_DECISION_REGISTER.md

# D9.1 결정 장부

| 항목 | 결정 |
| --- | --- |
| 감사 판정 | `NEEDS_FIXES` |
| 의미 | 실제 OCX 시험 전에 고칠 보안·장부 구멍이 있다 |
| 구현 승인 | 하지 않음 |
| 실제 TR 시험 승인 | 하지 않음 |
| 코드 수정 | 하지 않음 |
| OCX, 로그인, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder` | 실행하지 않음 |

## 닫힌 질문

| 질문 | 결론 |
| --- | --- |
| 현재 수집 경로의 `dynamicCall`이 Guard를 지나는가 | 패키지 안에서는 그렇다. OCX 객체 참조는 Guard 밖에 남아 있다 |
| `SendOrder`, 계좌 조회, 다른 TR, `CommTerminate`가 막히는가 | Guard를 통하는 호출은 막힌다 |
| 모의서버가 아니면 TR이 나가는가 | 나가지 않는다. `CommConnect` 자체는 그 확인보다 먼저다 |
| 프로세스 검사 실패를 허용하는가 | `UNKNOWN`과 예외는 거부한다. 성공한 검사에서 모르는 프로세스를 `CLEAN`으로 두는 분기가 있다 |
| 거래대금 잠정치로 종목을 고르는가 | 그 경로는 없다 |
| 재수집이 원본 행을 덮는가 | `daily_bars`와 raw JSONL은 덮지 않는다. 파생 원화 열만 재계산 `UPDATE`가 있다 |
| 17개 테스트가 Guard와 장부를 쓰는가 | 쓴다. 기본 스캐너, 첫 실행 대기, 헤더 실패 재시도, 시계 점프는 빠져 있다 |

## 보호 파일

D8 해시와 같은 파일: `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py`. 이번 작업의 수정 대상이 아니었다.

## data/scalp/analysis/stage33d_universe/D9_1_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_FILE_HASHES.csv
File name: D9_1_FILE_HASHES.csv

role,file,bytes,sha256
d9_1_output,D9_1_INDEPENDENT_CODE_AUDIT.md,5938,1dd1f5edc370797ebc91659ee50c9ff964bf45fabbb90740956da4f8d9e76197
d9_1_output,D9_1_SECURITY_FINDINGS.csv,3186,1cebbb387b2a2f82da7193fb31802abd73a62e9024dfc1a3385d77167e91dc59
d9_1_output,D9_1_RATE_LIMIT_AUDIT.md,3062,785719bd0005d3382c1fa916a1045c2bd90603506a0135ce6106f1d225a4181c
d9_1_output,D9_1_STORAGE_INTEGRITY_REVIEW.md,2945,fe26fcb1d24f34fe7f30b83ec6995688c728ec0cf73f2a04c6901d1efac7d591
d9_1_output,D9_1_TEST_COVERAGE_REVIEW.md,2806,c1fb486dadff03f61e395058e8b2774ac390569a4d4043fcce5b63db14eeb295
d9_1_output,D9_1_FIX_PRIORITY.md,1395,6219b20b919ee70e674b065f85ac5e63818b7d26b74a012aa16489ece3139f4a
d9_1_output,D9_1_DECISION_REGISTER.md,1552,0595039421bd10323635c817721a84cad052f385014ad4f4cb13c24cdb101de9
d9_1_output,D9_1_RUN_LOG.jsonl,916,e72d3cec9ed1598eb449f4db3423e2d70e59d80f8829b997b2e2b1cfe5884809
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_1_FIX_PRIORITY.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_FIX_PRIORITY.md
File name: D9_1_FIX_PRIORITY.md

# D9.1 수정 우선순위

이번 문서는 수정 지시가 아니다. 실제 TR 시험 전에 막을 순서를 적는다. 코드는 고치지 않았다.

| 순서 | ID | 이유 |
| --- | --- | --- |
| 1 | `F-SCAN-FALSE-CLEAN` | 목록에 없는 키움 프로세스가 떠 있어도 수집기가 시작한다 |
| 2 | `F-QUIET-HOLD-UNUSED` | 장부 두 파일을 지우면 카운터 없이 바로 요청할 수 있다 |
| 3 | `F-HEADER-FAIL-RETRY` | 기록 실패를 잡은 같은 프로세스가 다음 요청에서 OCX까지 갈 수 있다 |
| 4 | `F-BUDGET-WITHOUT-LOCK` | 잠금 없는 장부 호출은 한도 검사를 원자적으로 만들지 못한다 |
| 5 | `F-CLOCK-FORWARD` | 벽시계를 앞으로 옮기면 60분 250건이 비워질 수 있다 |
| 6 | `F-CONNECT-BEFORE-MOCK-CHECK` | 실서버 로그인은 TR 전에 열릴 수 있다. TR은 이후 막힌다 |
| 7 | `F-RAW-OCX-HANDLE` | Guard 밖 `dynamicCall`을 언어 수준에서 막지 않는다 |
| 8 | `F-PID-ACCESS-DENIED` | PID를 열지 못하면 살아 있는 잠금을 지울 수 있다 |
| 9 | `F-DUP-REQUEST-ID` | 같은 요청 ID가 결과 한 건으로 합쳐진다 |
| 10 | `F-RECALC-STATUS` | 재계산 인자로 상태 문자를 바꿀 수 있다 |

1~3이 닫히기 전에는 실제 `opt10081` 시험을 열 이유가 되지 않는다. 이번 감사는 그 시험을 승인하지 않는다.

## data/scalp/analysis/stage33d_universe/D9_1_INDEPENDENT_CODE_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_INDEPENDENT_CODE_AUDIT.md
File name: D9_1_INDEPENDENT_CODE_AUDIT.md

# D9.1 독립 코드 감사

읽기 전용이다. `tools/daily_collector/`, `tests/test_daily_collector.py`, D9 보고서는 수정하지 않았다. `main.py`, OCX, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, 로그인, 시세 조회는 실행하지 않았다.

## 판정

**NEEDS_FIXES**

Fake OCX 테스트가 통과한 구현이다. 현재 패키지 안에서 `SendOrder`와 `opt10081` 이외 TR은 Guard가 막는다. 거래대금 원본을 확정 값으로 순위에 쓰는 경로는 없다.

실제 OCX 시험 전과 고쳐야 하는 구멍이 있다. 프로세스 검사가 모르는 OCX를 깨끗하다고 보고, 장부가 없을 때의 60분 대기가 코드에 없으며, 같은 프로세스에서 장부 헤더 기록이 실패한 뒤 다시 호출하면 OCX까지 갈 수 있다. 이번 판정은 그 수정을 요구한다. 구현 승인도, 실제 TR 승인도 아니다.

## 1. Guard

`dynamicCall`은 `daily_guard.py`에만 있다. `daily_collector.py`는 Guard 메서드만 호출한다.

| 검사 | 결과 |
| --- | --- |
| `opt10081` 이외 `CommRqData` | `comm_rq_opt10081`이 TR 이름을 검사하고, `dynamic_call`의 `CommRqData`는 직접 호출을 거부한다 |
| 허용 목록 밖 종목 | `SetInputValue("종목코드")`가 6자리와 허용 집합을 검사한다 |
| `SendOrder`로 시작하는 이름 | OCX 호출 전에 예외 |
| `GetLoginInfo` | 인자가 `GetServerGubun`일 때만 OCX로 간다. 계좌번호·사용자 ID는 거부 |
| 잔고·미체결·그 밖의 TR | 허용 표에 없어 거부 |
| `CommTerminate` | 허용 표에 없다. `shutdown()`은 플래그만 닫고 이 함수를 부르지 않는다. 한도를 지우는 종료 경로는 없다 |
| `GetServerGubun`이 `"1"`이 아니거나 빈 값 | `verify_mock_connection`이 `CommRqData` 전에 예외를 낸다 |
| 실서버 자동 전환 | 코드에 없다 |

남아 있는 구멍:

- `CommConnect`는 서버를 확인하기 전에 1회 허용된다. 로그인 창에서 실서버를 고르면 접속 자체는 열릴 수 있다. 그 뒤 `opt10081`은 모의서버가 아니면 나가지 않는다.
- `DailyBarCollector._ocx`와 `DailyBarGuard._ocx`에 OCX 객체가 그대로 있다. 지금 호출 경로는 Guard를 지나지만, 같은 객체의 `dynamicCall`을 Guard 밖에서 부르는 코드는 막히지 않는다.

## 2. 호출 장부

맞는 부분: 요청 전 `TR_INTENT` fsync, 롤링 1초 1건·60초 40건·3600초 250건, 응답 시각 기준 1.5초, 종목·기준일당 의도 3회, 재시도와 연속조회가 각각 1건, 재시작 시 파일을 다시 읽음, 순번 공백·해시 불일치·헤더와 저널이 한쪽만 있으면 다음 시작이 `LedgerCorruptError`로 멈춤, 리셋 함수 없음.

고칠 부분:

- `DailyCollectorConfig.first_run_quiet_hold_sec`는 어디에서도 읽히지 않고 기본값이 0이다. 헤더와 저널이 둘 다 없으면 빈 장부를 만들고 바로 요청할 수 있다. D8.2의 60분 대기가 빠져 있다. 두 파일을 지우면 카운터가 새로 시작된다.
- `_append_record`는 저널을 쓴 다음 헤더를 덮어쓴다. 헤더 쓰기가 실패하면 예외로 OCX까지는 가지 않는다. 같은 객체는 `_last_seq`를 올리지 않으므로, 호출자가 다시 `record_intent`를 하면 같은 순번을 한 번 더 쓰고 그때는 OCX 호출까지 진행할 수 있다. 기록 실패 뒤에도 그 프로세스의 다음 시도가 막히지는 않는다.
- 창 계산은 `time.time()`이다. 시계를 앞으로 3600초 이상 옮기면 기존 의도가 창 밖으로 빠진다.
- `request_id` 중복은 거부하지 않는다. 두 의도는 모두 건수에 들어가고, 결과 딕셔너리는 같은 키를 하나면 덮는다.
- 장부 객체 자체에는 프로세스 잠금이 없다. `DailyBarCollector.collect_stock`이 잠금을 잡은 뒤에만 장부를 쓴다. 잠금 없이 장부 API를 부르면 두 쓰기가 겹칠 수 있다.

## 3. 프로세스

`ensure_exclusive_environment`는 상태가 `CLEAN`이 아니면 예외를 낸다. 검사 예외와 `UNKNOWN`은 실행 허용이 아니다.

다만 검사가 성공했는데 이름이 `KOAStudioSA.exe`, 명령줄의 `main.py`, `opstarter.exe`, `nkmini.exe`, `khopenapi.exe`에 없으면 `CLEAN`을 반환한다. D8.2는 확인하지 못한 OCX를 시작 거부로 두었다. 이 목록에 없는 키움 프로세스는 지금 코드에서 깨끗하다고 처리된다.

수집기가 이미 요청을 보낸 뒤 `main.py`가 켜지면, 다음 루프 검사 전에 그 1건은 돌아간다. 잠금 파일은 죽은 PID면 다음 시작이 이어받는다. `OpenProcess`가 거절되면 PID를 죽은 것으로 보아 잠금을 지울 수 있다.

## 4. 거래대금

`trading_value_raw`는 받은 문자열이다. 빈 문자열은 `None`이고 0이 아니다. `trading_value_assumed_krw`는 설정 배수로 만든 잠정 정수다. `trading_value_unit_status`의 기본값은 `PROVISIONAL`이다. 순위, 종목 선정, 유동성 그룹으로 이 값을 쓰는 함수는 이 패키지에 없다.

`recalculate_assumed_krw`는 원본 문자열을 바꾸지 않는다. 상태 문자열은 인자로 받을 수 있어, 호출자가 다른 단어를 넣으면 `PROVISIONAL`이 아닌 값으로 기록될 수 있다. 현재 수집 경로는 그렇게 부르지 않는다.

## 5. 저장

`raw_responses`와 `raw/opt10081_raw.jsonl`은 추가만 한다. `daily_bars`는 같은 출처·종목·거래일·수정주가구분 키를 다시 넣지 않는다. 값이 다르면 `daily_bars_history`에만 남긴다. CSV는 `exports/`로 내보낸다. 원본 테이블을 지우는 경로는 없다.

## 6. 보호 파일

D8이 기록한 `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py` 해시는 이번 재계산과 같다. 이번 감사가 그 파일을 실행하거나 고치지 않았다.

## data/scalp/analysis/stage33d_universe/D9_1_RATE_LIMIT_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_RATE_LIMIT_AUDIT.md
File name: D9_1_RATE_LIMIT_AUDIT.md

# D9.1 호출 한도 감사

코드를 실행하지 않고 `call_budget.py`와 `daily_guard.py`의 호출 순서를 따라 확인했다.

## 1. 맞는 제한

| 기준 | 코드 | 판정 |
| --- | --- | --- |
| 최근 1초 1건 | `can_issue_now`가 `rolling_counts`의 1초 창을 본다 | 맞다 |
| 최근 60초 40건 | 같은 함수의 60초 창 | 맞다 |
| 최근 60분 250건 | 3600초 창. 정각에 0으로 되돌리는 코드는 없다 | 맞다 |
| 응답 후 1.5초 | 마지막 `TR_RESULT`의 `result_recorded_at_ts` 기준 | 수집기가 응답을 기다린 뒤에 다음 의도를 쓰는 경로에서는 맞다 |
| 종목·기준일 3회 | 의도 줄 개수. 예산 거절로 OCX에 나가지 않은 시도는 줄이 없으므로 세지 않는다 | 맞다 |
| 재시도와 연속조회 | `call_class`가 `RETRY` 또는 `CONTINUATION`이어도 `record_intent` 1회 | 맞다 |
| 요청 전 기록 | `comm_rq_opt10081`이 `record_intent` 성공 뒤에만 `dynamicCall("CommRqData...")` | 맞다 |
| 재시작 복구 | 새 `PersistentCallBudget`이 저널을 다시 읽고 해시를 검사한다 | 맞다 |
| 손상된 파일을 다음 프로세스에서 열 때 | 헤더만 있음, 저널만 있음, 순번 공백, 해시 불일치는 `LedgerCorruptError` | 맞다 |
| 리셋 | 장부를 0으로 만드는 메서드와 CLI 옵션이 없다 | 맞다 |

창 경계는 `경과 < 창`이다. 정확히 1초, 60초, 3600초가 지난 의도는 빠진다.

## 2. 막히지 않는 경우

1. 헤더와 저널이 둘 다 없으면 빈 장부를 만들고 대기 없이 첫 의도를 허용한다. `first_run_quiet_hold_sec`는 설정에만 있다.
2. 저널 fsync 뒤 헤더 fsync가 실패하면 그 호출의 OCX는 나가지 않는다. 같은 객체가 예외를 삼키고 다시 `record_intent`를 하면 `_last_seq`가 그대로라 다음 의도가 기록되고, Guard는 그 다음 `CommRqData`로 진행할 수 있다.
3. 벽시계가 앞으로 점프하면 `(지금 - started_at_ts)`가 커져 250건 창이 비었다. 시계가 뒤로 가면 오래된 의도가 창 안에 남으므로 더 막힌다.
4. 결과가 한 건도 없는 동안에는 1.5초 검사가 동작하지 않는다. 1초 창이 그 공백을 막는다. 두 스레드가 동시에 `can_issue_now`를 통과하면 1초 창 검사도 원자적이지 않다. 수집기 루프는 한 스레드이고 파일 잠금을 잡지만, 장부 클래스는 그 잠금을 스스로 요구하지 않는다.

## 3. 강제 종료

| 시점 | 디스크 | 다음 시작 |
| --- | --- | --- |
| 저널 한 줄이 끝나기 전 | 깨진 JSON 또는 잘린 줄 | 호출 중단 |
| 저널은 끝나고 헤더 갱신 전 | 헤더 순번과 저널 순번이 다름 | 호출 중단 |
| 헤더까지 끝나고 OCX 호출 전 | 결과 없는 의도 | 1건으로 남음 |
| OCX 호출 뒤 결과 기록 전 | 결과 없는 의도 | 1건으로 남음 |

같은 프로세스가 헤더 실패를 잡고 재시도하는 경우만 위 표의 "다음 시작" 보호 밖에 있다.

## data/scalp/analysis/stage33d_universe/D9_1_RUN_LOG.jsonl

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_RUN_LOG.jsonl
File name: D9_1_RUN_LOG.jsonl

{"stage": "Stage3.3D-9.1", "event": "start", "date": "2026-12-18", "scope": "read-only audit of tools/daily_collector and tests/test_daily_collector.py", "verdict": "NEEDS_FIXES", "implementation_approved": false, "tr_call_approved": false, "safety": {"existing_code_modified": false, "existing_docs_modified": false, "main_py_run": false, "ocx_initialized": false, "commconnect_called": false, "commrqdata_called": false, "commterminate_called": false, "sendorder_called": false, "login_attempted": false, "market_data_queried": false}}
{"stage": "Stage3.3D-9.1", "event": "protected_hash_recheck", "files": {"main.py": true, "tools/stage2c_safe_runner.py": true, "order_safety.py": true}, "all_match": true}
{"stage": "Stage3.3D-9.1", "event": "findings", "open_high": ["F-SCAN-FALSE-CLEAN", "F-QUIET-HOLD-UNUSED", "F-HEADER-FAIL-RETRY"], "provisional_used_for_ranking": false, "tests_executed_this_audit": false}

## data/scalp/analysis/stage33d_universe/D9_1_SECURITY_FINDINGS.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_SECURITY_FINDINGS.csv
File name: D9_1_SECURITY_FINDINGS.csv

finding_id,severity,area,status,evidence,required_change
F-SCAN-FALSE-CLEAN,high,process,OPEN,"call_budget.py default_process_scanner returns CLEAN when the scan succeeds and the process is not KOAStudioSA.exe, a python command line containing main.py, opstarter.exe, nkmini.exe, or khopenapi.exe",다른 OCX 호스트를 확인하지 못하면 CLEAN이 아니라 UNKNOWN으로 두고 시작을 막는다
F-QUIET-HOLD-UNUSED,high,rate_ledger,OPEN,"config.py first_run_quiet_hold_sec defaults to 0 and has no reader. call_budget.py _load_and_verify creates an empty ledger when both files are absent and then allows intents",두 파일이 없을 때 D8.2의 60분 TR_INTENT 0건 대기를 실제로 수행한다. 파일을 지우고 바로 호출하는 경로를 없앤다
F-HEADER-FAIL-RETRY,high,rate_ledger,OPEN,"call_budget.py _append_record writes the journal first and the header second. On header failure _last_seq stays unchanged, so a later record_intent in the same object can append another line and daily_guard.comm_rq_opt10081 can reach dynamicCall",헤더 기록 실패 또는 순번 불일치가 생기면 그 프로세스에서도 다음 OCX 호출 전에 중단 상태로 고정한다
F-CLOCK-FORWARD,medium,rate_ledger,OPEN,"rolling_counts uses time.time via started_at_ts. A forward jump of 3600 seconds drops every prior intent out of the hour window",롤링 창은 단조 시계와 저장된 벽시계를 함께 보거나, 시계 역행·점프를 감지하면 호출을 멈춘다
F-CONNECT-BEFORE-MOCK-CHECK,medium,guard,OPEN,"daily_guard.dynamic_call allows CommConnect once before GetServerGubun is checked. comm_rq_opt10081 blocks non-mock TR calls afterwards",접속 호출 자체를 모의서버로 고정할 수 없으면, 실서버 로그인 가능성이 있음을 실행 전 차단 조건으로 유지한다. 자동 실서버 재시도는 계속 없어야 한다
F-RAW-OCX-HANDLE,medium,guard,OPEN,"DailyBarGuard._ocx and DailyBarCollector._ocx keep the live object. Current methods call dynamicCall only inside daily_guard.py",패키지 밖에서 같은 객체의 dynamicCall을 부르지 못하도록 생성 위치를 Guard 안으로 한정한다
F-BUDGET-WITHOUT-LOCK,medium,concurrency,OPEN,"PersistentCallBudget has no lock. ExclusiveSessionLock is taken by DailyBarCollector.collect_stock and the dry-run CLI only",장부 추가와 한도 검사를 같은 파일 잠금 안에서만 수행하게 하고, 잠금 없는 호출은 거부한다
F-DUP-REQUEST-ID,low,rate_ledger,OPEN,"record_intent does not reject a repeated request_id. _results_by_req keeps one row per id",같은 request_id의 두 번째 의도는 기록 전에 거부한다
F-RECALC-STATUS,low,trading_value,OPEN,"DailyBarStorage.recalculate_assumed_krw accepts any new_status string. Collector path does not pass a confirmed status",재계산 상태 값은 PROVISIONAL 계열만 허용한다. 순위와 종목 선정 API는 만들지 않는다
F-PID-ACCESS-DENIED,low,process,OPEN,"_pid_is_alive returns False when OpenProcess fails, and ExclusiveSessionLock then deletes the lock",권한 때문에 PID를 열지 못하면 잠금을 빼앗지 말고 시작을 거부한다

## data/scalp/analysis/stage33d_universe/D9_1_STORAGE_INTEGRITY_REVIEW.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_STORAGE_INTEGRITY_REVIEW.md
File name: D9_1_STORAGE_INTEGRITY_REVIEW.md

# D9.1 저장 무결성 검토

`daily_storage.py`, `daily_parser.py`, `daily_validator.py`만 읽었다. 데이터베이스 파일은 만들지 않았다.

## 1. 세 값의 분리

| 필드 | 기록 | 확정 값으로 쓰이는가 |
| --- | --- | --- |
| `trading_value_raw` | 수신 문자열. 공백뿐이면 `None` | 아니오. 숫자로 바꾸기 전에 원문을 보존한다 |
| `trading_value_assumed_krw` | 쉼표를 뺀 정수에 `KRW=1`, `THOUSAND_KRW=1000`, `MILLION_KRW=1000000`을 곱한 값 | 아니오. 컬럼 이름이 가정치이고, 수집기는 이 값으로 순위를 매기지 않는다 |
| `trading_value_unit_status` | 기본 `PROVISIONAL` | 상태 문자일 뿐이며 단위가 확정되었다는 뜻은 아니다 |

빈 거래량과 빈 거래대금은 0으로 바꾸지 않는다. 검증기는 그 행을 오류로 남긴다.

파서가 가격의 앞쪽 `+`와 `-`를 최대 두 개 제거하는 것은 거래대금이 아니라 시가·고가·저가·현재가에만 적용된다. 거래대금은 부호가 있으면 `INVALID_TRADING_VALUE`로 두고 값을 만들지 않는다.

## 2. 덮어쓰기

`save_bars`는 같은 `(source, stock_code, trade_date, adjusted_price_flag)`가 있으면 `UPDATE`하지 않는다. 같으면 건수만 세고, 다르면 `daily_bars_history`에 `VALUE_CHANGED`로 추가한다. 날짜가 없는 행도 본 테이블에 넣지 않고 이력에만 남긴다.

`append_raw_response`는 SQLite `raw_responses`와 `raw/opt10081_raw.jsonl`에 각각 한 줄씩 추가한다. 기존 줄을 교체하지 않는다.

`recalculate_assumed_krw`의 `UPDATE`는 `trading_value_assumed_krw`와 `trading_value_unit_status`만 바꾼다. `trading_value_raw`는 `SET`에 없다. 단위가 나중에 바뀌면 원본에서 다시 계산할 수 있다. 이 함수가 상태 문자열을 제한하지 않는 점은 `D9_1_SECURITY_FINDINGS.csv`의 `F-RECALC-STATUS`다.

## 3. 트랜잭션과 중단

한 `with self._connect()` 블록 안의 `save_bars`는 성공하면 커밋되고, 예외면 그 블록의 삽입이 롤백된다. 원본 JSONL 추가는 그 블록보다 먼저 별도로 fsync된다. 프로세스가 JSONL 뒤에, SQLite 커밋 앞에 죽으면 원본 줄은 남고 일봉 행은 없을 수 있다. 다시 수집하면 원본이 한 줄 더 추가되고, 본 테이블은 처음 성공한 행을 유지한다. 기존 원본을 덮어쓰지는 않는다.

CSV `export_csv`는 `exports/`에 새 파일을 쓴다. `daily_bars`를 변경하지 않는다.

## 4. 검증기가 하지 않는 일

주말 공백은 누락 거래일로 세지 않는다. 공식 달력이 없으면 평일 공백은 `weekday_gaps_unverified_holiday` 경고이고 오류가 아니다. 공식 달력이 있고 그 날짜가 빠져 있을 때만 `MISSING_OFFICIAL_TRADING_DAY` 오류다. 20거래일보다 적으면 경고이며, 그 경고만으로 행을 삭제하지 않는다.

## data/scalp/analysis/stage33d_universe/D9_1_TEST_COVERAGE_REVIEW.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_1_TEST_COVERAGE_REVIEW.md
File name: D9_1_TEST_COVERAGE_REVIEW.md

# D9.1 테스트 범위 검토

`tests/test_daily_collector.py` 17개를 코드와 대조했다. 테스트를 수정하거나 다시 실행하지 않았다. D9 기록은 17개 통과, 전체 408개 통과다.

## 1. 테스트가 실제로 지나는 코드

Fake OCX는 `dynamicCall`과 두 시그널만 흉내 낸다. 수집기는 그 객체를 `DailyBarGuard`에 넘긴다. 정상 응답, 빈 거래대금, 빈 거래량, 20일, 600건, 역순 정렬, 중복 날짜, 고가·저가 오류, `-202`, `-209`, 타임아웃 3회, 시간당 1건 초과, 재시작 후 의도 유지, 저널 변조, 잠금 충돌, `SendOrder`·`CommTerminate`·`SetRealReg`·계정 `GetLoginInfo`·`opw00018`, 원본 불변, 연속조회 2건, CLI `--live-ocx` 거부, AST import 금지는 모두 실제 Guard 또는 실제 `PersistentCallBudget`을 탄다.

Mock이 파서와 장부를 대신하지는 않는다.

## 2. 숨기는 부분

| 구멍 | 이유 |
| --- | --- |
| 기본 프로세스 검사 | 테스트는 `lambda: ("CLEAN", [])` 또는 `MAIN_PY`/`UNKNOWN`을 주입한다. `default_process_scanner`의 이름 목록이 다른 OCX를 `CLEAN`으로 두는지는 검사하지 않는다 |
| 60분 첫 실행 대기 | 설정 필드가 호출되지 않는데, 이를 실패로 보는 테스트가 없다 |
| 헤더 기록 실패 뒤 재시도 | 저널 해시 변조 후 새 객체가 예외를 내는 경우만 있다. 같은 객체가 헤더 실패를 잡고 다시 호출하는 경우는 없다 |
| 시계 점프 | `FakeClock`은 테스트가 시간을 앞으로 옮기지만, 그 이동으로 한도가 사라지는 경우를 실패로 보지 않는다 |
| 두 스레드의 장부 추가 | 잠금 두 개의 순차 획득만 본다 |
| 디스크 가득 참 | 없다 |
| `GetServerGubun`이 `"1"`이 아닌 실서버 | 없다 |
| Guard 밖에 있는 `_ocx.dynamicCall` | 테스트는 Guard 메서드로만 `SendOrder`를 보낸다 |

강제 종료는 "결과 줄을 쓰지 않고 새 장부 객체를 연다"로 흉내 낸다. 파일 쓰기가 중간에 잘리는 경우는 아니다.

## 3. 추가할 테스트 (이번 단계에서 작성하지 않음)

1. 스캔 결과가 목록 밖 프로세스면 `CLEAN`이 아니어야 한다.
2. 빈 디렉터리의 첫 `record_intent`는 대기 설정이 끝나기 전에 실패해야 한다.
3. 헤더 쓰기가 예외를 낸 뒤 같은 객체의 다음 `record_intent`도 실패하고, Fake OCX의 `CommRqData` 호출 수는 늘지 않아야 한다.
4. 시계를 3600초 앞으로 옮기면 기존 의도가 사라지지 않거나, 호출이 멈춰야 한다.
5. `GetServerGubun`이 `"0"`이면 `CommRqData` 호출 수가 0이어야 한다.
6. 잠금을 잡지 않은 두 번의 겹친 `record_intent`는 둘 중 하나가 실패해야 한다.

## data/scalp/analysis/stage33d_universe/D9_2_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_DECISION_REGISTER.md
File name: D9_2_DECISION_REGISTER.md

# D9.2 결정 장부

| 항목 | 결정 |
| --- | --- |
| 판정 | `REQUESTED_FIXES_CLOSED` |
| 의미 | 이번 단계에서 지정한 결함과 Fake 테스트를 닫았다 |
| 실제 TR 시험 | 승인하지 않음 |
| 실계좌 사용 | 승인하지 않음 |
| D10 또는 그 다음 구현 | 승인하지 않음 |
| 실제 OCX, 로그인, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, KOA Studio | 실행하지 않음 |
| 거래대금 단위 | `PROVISIONAL` 유지. 순위와 유동성 그룹을 만들지 않음 |
| 기존 D1~D9.1 보고서 | 수정하지 않음 |

## 이번 단계에서 닫은 결정

| 질문 | 결론 |
| --- | --- |
| 목록에 없는 프로세스를 `CLEAN`으로 둘 것인가 | 아니다. 모듈을 못 읽으면 `UNKNOWN`이고 수집을 막는다 |
| 장부가 없을 때 새로 만들 것인가 | 아니다. 명시적 최초 설치만 만들고, 불일치와 손상은 막는다 |
| 헤더 실패 뒤 같은 객체가 다시 TR할 수 있는가 | 없다 |
| 벽시계를 앞으로 옮기면 한도가 비는가 | monotonic 창은 비우지 않는다 |
| 시계가 뒤로 가면 자동으로 복구할 것인가 | 아니다. `CLOCK_ANOMALY`로 남긴다 |
| 재부팅 뒤 바로 TR할 것인가 | 아니다. 이력은 유지하고 60분 quiet hold를 새로 시작한다 |
| 사용자 확인 전에 `CommConnect`할 것인가 | 아니다 |
| `GetServerGubun`이 `"1"`이 아니면 실서버로 다시 로그인할 것인가 | 아니다 |
| `CommConnect`가 모의서버 로그인을 보장하는가 | 보장하지 않는다 |

## 남긴 제한

| 항목 | 상태 |
| --- | --- |
| 관리자가 마커와 저널을 함께 삭제 | 막지 못함. 삭제한 이력은 복구하지 못하고, 프로그램은 새 장부를 만들지 않음 |
| 일반 권한의 Windows 모듈 검사 | 많은 PID가 `UNKNOWN`이 되어 기본 검사가 수집을 막을 수 있음. `CLEAN`으로 낮추지 않음 |
| 장부 객체 내부 잠금 | 남아 있음. 수집 진입의 세션 잠금과는 별개다 |
| Guard 밖 OCX 참조 | 남아 있음. 지원 호출 경로는 Guard다 |
| 시스템 `GetTickCount64`와 실제 재부팅 | 코드에 연결해 두었고, 이번 검증은 FakeClock이다 |
| 모의서버 `opt10081` 실제 응답 | `NOT_VERIFIED` |
| 단일 TR 시험 사전조건 | `BLOCKED` 유지 |

## data/scalp/analysis/stage33d_universe/D9_2_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_FILE_HASHES.csv
File name: D9_2_FILE_HASHES.csv

role,file,bytes,sha256
d9_2_output,D9_2_FIX_REPORT.md,2510,16790128f77168a286a308db6fdc033b2556a1552975f675267677c2eafff32d
d9_2_output,D9_2_SECURITY_TEST_RESULTS.md,2220,e25032401e610149f26d8b1c0664d6dd45ee909d59a4aa3de92ea24ff110d2ee
d9_2_output,D9_2_RATE_LIMIT_RECOVERY.md,3361,cd4a305d5eb8b905ed21e46bbe119e24e68c346a43409a15f7c09ca81d0350d2
d9_2_output,D9_2_PROCESS_DETECTION_REPORT.md,1643,c7e5ad4daf79d75e3d1675d805d871e5f97e43bb87f57c423f5644d07ce36865
d9_2_output,D9_2_LOGIN_STATE_MACHINE.md,1612,adede27218507aee1778ff49a9ca1bc7e633f7336d7c91458596fc5fa347e1e2
d9_2_output,D9_2_DECISION_REGISTER.md,2375,39287e799dc7c65b6e1f581fcdeed00e59cffd0ecbc4f0a43e624dd4538a8b84
d9_2_code,tools/daily_collector/call_budget.py,30908,6e9ad64d223438327b768deb02b5e23e071feff3775040e89183efe74b37be54
d9_2_code,tools/daily_collector/config.py,4471,d609a047ea8ee95c7e3c1f10954ff80577bbfebd13e88b94dbf37696bf0b336b
d9_2_code,tools/daily_collector/daily_guard.py,14854,6f6f441da663bdf92ef9938b5953ba3d8fa2f527d46574e9d0da12112cfcacb2
d9_2_code,tools/daily_collector/daily_collector.py,19874,f001f23f22f8d0395c338834984d4fc572d564c34faddf2d5878f85c676f9242
d9_2_code,tools/daily_collector/daily_storage.py,14908,37c0cf518623c0d1e87325786b911197227d024029cea16b7287f3954078befa
d9_2_code,tools/daily_collector/run_daily_collection.py,6923,a64cbc5daf3b2b1c654c9237ee3286d0733de257287322c77776f897e1f71500
d9_2_code,tests/test_daily_collector.py,39850,1f9efc79c5781e0eece86728602d9162482eef870ec8bceb73844fcd250781b5
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_2_FIX_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_FIX_REPORT.md
File name: D9_2_FIX_REPORT.md

# D9.2 수정 보고

판정: `REQUESTED_FIXES_CLOSED`

실제 TR 시험과 실계좌 사용은 승인하지 않는다.

D9.1의 높은 결함 세 가지와, 이번 단계에서 지정한 시계·로그인 위험을 닫았다. Fake OCX 테스트 30건과 전체 회귀 421건이 통과했다. 이 중 408건은 D9 이후 회귀이고, 13건은 이번 단계에서 추가했다. 실제 OCX 초기화, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, 로그인, KOA Studio, 시세 조회는 실행하지 않았다.

## 닫은 항목

| D9.1 | 이번 수정 |
| --- | --- |
| 프로세스 이름이 목록에 없으면 `CLEAN` | 이름, 경로, 명령줄, 로드된 모듈을 본다. 검사하지 못한 프로세스는 `UNKNOWN`이고 수집을 막는다 |
| 장부 두 파일이 없으면 빈 장부를 만들고 바로 요청 | 최초 설치와 일반 실행을 분리했다. 마커와 저널이 어긋나면 `BLOCKED`이고 저널을 다시 만들지 않는다 |
| 헤더 기록 실패 뒤 같은 객체가 다시 요청 | 저널 fsync가 호출 이력이다. 헤더 실패는 그 객체를 `POISONED`로 두고 다음 TR을 막는다 |
| 벽시계를 앞으로 옮기면 한도가 비워짐 | 1초, 60초, 60분 창은 같은 부팅의 monotonic 시각으로 센다 |
| 모의서버 확인 전에 `CommConnect` | 상태 머신이 사용자 확인 전에는 `CommConnect`를, 서버 구분 확인 전에는 TR을 막는다 |

## 그대로 둔 잔여

`PersistentCallBudget` 안에 스레드 잠금은 없다. 수집 한 번의 진입은 기존처럼 세션 잠금을 잡는다. 같은 프로세스의 다른 경로가 장부 객체를 동시에 부르면 한도 검사가 원자적이지 않다.

Guard 밖에 OCX 객체 참조가 남아 있다. 지원 경로는 Guard다. 언어 수준에서 `dynamicCall`을 없애지는 않았다.

관리자 권한으로 설치 마커와 호출 저널을 둘 다 지우면, 프로그램은 새 장부를 만들지 않을 뿐 지워진 이력을 복원하지 못한다. 그 삭제를 막을 수 있다고 보지 않는다.

거래대금 단위는 `PROVISIONAL`이다. `trading_value_raw`, `trading_value_assumed_krw`, `trading_value_unit_status` 세 필드를 유지한다. 잠정값으로 순위나 유동성 그룹을 만들지 않는다. 원본 일봉 행과 raw JSONL은 덮어쓰지 않는다.

## 보호 파일

`main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py`의 SHA256은 D8 스냅샷과 같다. 불일치 0건.

## data/scalp/analysis/stage33d_universe/D9_2_LOGIN_STATE_MACHINE.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_LOGIN_STATE_MACHINE.md
File name: D9_2_LOGIN_STATE_MACHINE.md

# D9.2 로그인 상태 머신

`CommConnect`가 모의서버를 선택해 준다고 보지 않는다. 사용자가 모의서버를 골랐다는 확인과, 로그인 뒤 `GetServerGubun == "1"` 확인이 따로 있다.

```
DISCONNECTED
→ USER_CONFIRMED_MOCK
→ LOGIN_PENDING
→ LOGIN_SUCCESS
→ SERVER_TYPE_CHECK
→ MOCK_SERVER_CONFIRMED
→ TR_ALLOWED
```

실패하면 `BLOCKED`다. `BLOCKED`에서 다시 `CommConnect`하지 않는다.

| 상태 | 허용 | 거부 |
| --- | --- | --- |
| `DISCONNECTED` | 사용자의 모의서버 선택 확인 | `CommConnect`, TR |
| `USER_CONFIRMED_MOCK` | `connect()` 한 번 | 확인 없는 `CommConnect`, TR |
| `LOGIN_PENDING` | `GetConnectState == 1`이면 로그인 성공 | 연결이 아니면 `BLOCKED`, TR |
| `LOGIN_SUCCESS` | 서버 구분 검사 시작 | TR |
| `SERVER_TYPE_CHECK` | `GetServerGubun == "1"` | 빈 값, 다른 값, 조회 예외는 `BLOCKED`. TR 없음 |
| `MOCK_SERVER_CONFIRMED` | `allow_tr()` | 그 전 TR |
| `TR_ALLOWED` | `opt10081`만, 장부 기록 뒤 | `SendOrder`, `CommTerminate`, 다른 TR, 자동 재로그인 |

원본 `dynamicCall("CommConnect")`는 상태와 관계없이 막는다. 연결은 `connect()`만 호출한다.

`GetServerGubun`이 `"1"`이 아니면 실서버로 바꿔 다시 로그인하지 않는다. 자동 재로그인도 없다.

`TR_ALLOWED` 이후에도 `SendOrder`, `CommTerminate`, `SetRealReg`, `SendCondition`, `CommKwRqData`, 계좌·사용자 조회는 막힌다. `opt10081`도 quiet hold, 한도, `POISONED`, `CLOCK_ANOMALY`가 먼저면 OCX에 닿지 않는다.

## data/scalp/analysis/stage33d_universe/D9_2_PROCESS_DETECTION_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_PROCESS_DETECTION_REPORT.md
File name: D9_2_PROCESS_DETECTION_REPORT.md

# D9.2 프로세스 검사

판정 함수는 주입된 프로세스 목록을 본다. 이번 테스트는 그 함수만 호출했고, 이 PC의 실제 프로세스 목록은 조회하지 않았다.

## 판정

자신의 PID만 건너뛴다. 그 프로세스가 OCX를 로드했는지는 자기 자신에 대한 이유로 쓰지 않는다.

다른 프로세스에서 다음 중 하나면 `OTHER_OCX`다.

- 실행 파일 이름 또는 경로가 `KOAStudioSA.exe`, `opstarter.exe`, `nkmini.exe`, `khopenapi.exe`
- 경로나 로드된 모듈 이름에 `khopenapi.ocx` 또는 `khopenapi`가 있음
- `python.exe` 안에 그 모듈이 로드된 경우 포함

`python.exe` 명령줄에 `main.py`가 있으면 `MAIN_PY`다.

한 프로세스라도 `inspect_error`가 있거나 모듈 목록이 없으면 결과는 `CLEAN`이 아니다. 상태는 `UNKNOWN`이고, 이유에 그 PID를 `UNINSPECTABLE:`로 적는다. `UNKNOWN`, `MAIN_PY`, `KOA_STUDIO`, `OTHER_OCX`는 수집 시작을 막는다.

잠금 파일의 PID를 열 때 Windows 오류 5(액세스 거부)는 죽은 프로세스로 보지 않는다. 살아 있을 수 있는 잠금을 빼앗지 않는다.

## 운영 한계

Windows 기본 검사는 PowerShell로 프로세스와 모듈을 읽는다. 조회 자체나 파싱이 실패하면 `UNKNOWN`이다. 일반 권한으로는 시스템 프로세스 모듈을 열지 못하는 경우가 많아서, 기본 검사는 이 PC에서 `CLEAN`이 되기 어렵다. 그건 통과로 완화하지 않았다. 테스트는 가짜 목록만 넣는다.

기본 스캐너는 이번 테스트 실행에서 호출하지 않았다.

## data/scalp/analysis/stage33d_universe/D9_2_RATE_LIMIT_RECOVERY.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_RATE_LIMIT_RECOVERY.md
File name: D9_2_RATE_LIMIT_RECOVERY.md

# D9.2 호출 한도와 복구

호출 이력의 기준은 `call_journal.jsonl`이다. 헤더는 저널에서 다시 만들 수 있는 보조 정보다.

## 최초 설치와 일반 실행

`initialize_install(..., confirmed=True)`만 마커와 빈 저널을 만든다. CLI에서는 `--initialize-install --confirm-first-install`이 그 작업이다. 확인 플래그가 없거나 마커, 저널, 헤더 중 하나라도 있으면 거절한다. reset 함수는 없다.

일반 open은 파일을 만들지 않는다.

- 마커와 저널이 둘 다 없으면 `LedgerNotInitialized`
- 하나만 있으면 `LedgerMissingBlocked`
- 빈 줄, 깨진 JSON, 체크섬 불일치, 순번 공백은 `LedgerCorruptError`

이 상태에서는 OCX로 가지 않는다.

마커에는 부팅 ID와 quiet hold 만료 monotonic 시각을 둔다. 기본 대기는 60분이다. 만료 전에는 `CommRqData` 앞의 `record_intent`가 `QuietHoldError`를 내고 OCX를 호출하지 않는다.

마커를 읽기 전용으로 둔다. 관리자가 마커와 저널을 함께 지우는 것까지 막지는 못한다. 그 경우 다음 open은 새 장부를 만들지 않지만, 지워진 호출 수도 복구하지 못한다.

## 한 건의 기록

`TR_INTENT`를 저널에 fsync한 뒤에만 `CommRqData`로 간다. 순번은 직전 순번 + 1이다. 같은 `request_id`는 거부한다.

헤더 쓰기가 저널 fsync 다음에 실패하면 그 Budget 객체는 `HEADER_WRITE_FAILED`로 `POISONED`다. 같은 객체의 다음 `record_intent`는 `BudgetPoisonedError`이며 OCX에 닿지 않는다. 이미 fsync된 줄은 한도에 남는다. 헤더 실패를 디스크에 영구 독으로 남기지는 않는다. 다음 프로세스는 유효한 저널로 헤더를 다시 만들고, 그 호출은 소비된 것으로 유지한다.

`dynamicCall`까지 갔는지 코드가 구분하지 못하면 그 의도 기록은 소비된 호출이다. 결과 줄이 없어도 다음 한도 계산에 들어간다.

## 시계

1초, 60초, 60분 창은 현재 `boot_id`의 monotonic 밀리초로 센다. Windows 구현은 `GetTickCount64`와 부팅 시각을 쓰도록 두었다. 이번 테스트는 그 시스템 시계를 호출하지 않고 FakeClock을 넣었다. 부팅 시각을 읽지 못하면 정상 시계로 간주하지 않는다.

기록에는 UTC 벽시각과 monotonic 시각, `boot_id`를 같이 넣는다.

- 벽시계만 앞으로 움직여도 monotonic 창은 비워지지 않는다
- 벽시계가 기록보다 1초를 넘겨 뒤로 가면 `CLOCK_ANOMALY`를 저널에 남기고 객체를 막는다. 다음 open도 막힌 상태로 연다
- 같은 부팅에서 monotonic 시각이 뒤로 가도 `CLOCK_ANOMALY`다
- 자동으로 이상을 지우지 않는다. `acknowledge_clock_anomaly(confirmed=True)`는 호출 이력을 삭제하지 않으며, 수집기가 호출하지 않는다. 시계가 여전히 뒤면 다음 open이 다시 막는다
- 같은 `boot_id`로 다시 열면 저널의 의도와 빠진 결과를 복구한다
- `boot_id`가 바뀌면 재부팅으로 보고 기존 줄은 유지한 채 새 부팅에 60분 quiet hold를 시작한다. 이전 부팅의 monotonic 값은 새 창에 넣지 않는다

이번 실행은 Windows를 재부팅하지 않았다. 재부팅 동작은 FakeClock의 boot id 교체로 확인했다.

## data/scalp/analysis/stage33d_universe/D9_2_SECURITY_TEST_RESULTS.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_2_SECURITY_TEST_RESULTS.md
File name: D9_2_SECURITY_TEST_RESULTS.md

# D9.2 보안 테스트 결과

환경: `C:\Python39-32\python.exe`, Fake OCX, 임시 디렉터리. 실제 OCX와 키움 로그인은 호출하지 않았다.

수집기 테스트 `tests.test_daily_collector`: 30건 OK (기존 17건 + 신규 13건).

전체 회귀: 421건 OK, 29.099초. 421 = 기존 408 + 신규 13. 실패 0.

CLI `--live-ocx`는 승인 플래그 없이 종료 코드 2와 `BLOCKED`를 반환했다. 그 경로는 OCX를 만들지 않는다.

## 신규 확인

| 확인 | 결과 |
| --- | --- |
| OCX 모듈이 로드된 `python.exe` | `OTHER_OCX` |
| 자신의 PID만 OCX를 로드하고 다른 프로세스는 깨끗함 | `CLEAN` |
| 모듈 검사 액세스 거부 | `UNKNOWN`, PID를 `UNINSPECTABLE`로 보고 |
| `UNKNOWN`에서 수집 | `ProcessExclusionError`, `CommRqData` 없음 |
| 마커와 저널 불일치 | `LedgerMissingBlocked`, 없는 쪽을 다시 만들지 않음 |
| 마커와 저널이 둘 다 없음 | `LedgerNotInitialized`, 파일 생성 없음 |
| 최초 60분 quiet hold | 만료 전 `QuietHoldError`, `CommRqData` 없음 |
| 헤더 기록 실패 | 객체 `POISONED`, 다음 TR `BudgetPoisonedError`, `CommRqData` 없음, 첫 줄은 한도에 남음 |
| 저널 부분 기록, 순번 공백 | `LedgerCorruptError` |
| 재시작과 벽시계 +1시간 | monotonic 창의 호출 수 유지 |
| 벽시계 역행, monotonic 역행 | `CLOCK_ANOMALY`, 다시 열어도 차단 |
| boot id 변경 | 이력 유지, 새 60분 quiet hold, 새 창 카운트 0 |
| 모의서버 확인 전 `connect` | 차단, `CommConnect` 0 |
| 로그인 전 TR, 서버 구분 전 TR | 차단, `CommRqData` 0 |
| `GetServerGubun == "0"` | `BLOCKED`, 재연결 없음, TR 없음 |
| 모의서버 확인 후 `opt10081` | Fake `CommRqData` 1회 |
| `TR_ALLOWED` 이후 `SendOrder` | 차단, Fake OCX에 도달하지 않음 |
| 잠금 PID 액세스 거부 | 살아 있는 것으로 처리 |

기존 17건은 거래대금 raw 보존, 빈 값을 0으로 바꾸지 않음, 오류·타임아웃·한도, 장부 재시작, 손상 저널, 프로세스 거부, `SendOrder` 차단, raw 불변, 연속 조회 별도 집계, CLI 차단, 제품 코드 미참조를 그대로 통과했다.

## data/scalp/analysis/stage33d_universe/D9_3_CONCURRENCY_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_CONCURRENCY_AUDIT.md
File name: D9_3_CONCURRENCY_AUDIT.md

# D9.3 동시성 감사

`PersistentCallBudget`에는 `threading.Lock`이 없다. `_last_seq`, `_intents`, 저널 append는 한 스레드를 가정한다.

## 순번

`record_intent`는 `_last_seq + 1`을 계산한 뒤 저널에 한 줄을 fsync한다. 두 스레드가 동시에 이 함수에 들어가면 둘 다 같은 순번을 계산할 수 있다. 저널 두 줄의 `seq`가 같으면 다음 프로세스는 `LedgerCorruptError`로 멈춘다. 멈추기 전에 각 스레드가 `comm_rq_opt10081`의 `dynamicCall`까지 갔다면 TR은 두 번 나간 뒤다.

재현 조건: 같은 Budget·Guard를 두 스레드가 `record_intent` 또는 `comm_rq_opt10081`로 동시에 호출한다. 테스트에는 이 경우가 없다.

## 잠금 범위

`DailyBarCollector.collect_stock`만 `ExclusiveSessionLock`을 잡는다. 잠금 안에서 프로세스 재검사, `can_issue_now`, Guard의 `record_intent`, Fake 또는 실제 `CommRqData`가 이어진다. `comm_rq_opt10081` 자체는 잠금을 잡지 않는다.

같은 프로세스가 `collect_stock`을 겹치면 두 번째는 잠금 파일의 PID가 살아 있어 `ProcessExclusionError`다. 이 경로는 요청 전 기록부터 호출까지 한 번에 직렬화된다.

예외가 `_collect_stock_locked` 안에서 나면 `with`의 `__exit__`가 `release()`를 부른다. 잠금이 풀리지 않고 남는 경우는 프로세스가 죽거나, `acquire`가 파일을 만든 뒤 `_acquired = True` 전에 쓰기가 실패한 때다. 후자는 다음 시작을 막는다. 액세스 거부 PID는 잠금을 빼앗지 않는다.

## 실제 TR과의 관계

한 스레드가 `collect_stock`만 쓰면 이번 레이스는 호출되지 않는다. 시험 코드가 Guard나 Budget을 직접 두 갈래로 부르면 한도 밖 TR이 가능하다. 실제 TR 승인 조건이 아니다.

## data/scalp/analysis/stage33d_universe/D9_3_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_DECISION_REGISTER.md
File name: D9_3_DECISION_REGISTER.md

# D9.3 결정 장부

| 항목 | 결정 |
| --- | --- |
| 판정 | `PASS_WITH_WARNINGS` |
| 의미 | D9.2가 고친 다섯 축은 지원 경로와 Fake 테스트에서 확인했다. 잔여는 실제 TR 전에 남아 있다 |
| 구현 승인 | 하지 않음 |
| 실제 TR 시험 승인 | 하지 않음 |
| 실계좌 사용 | 하지 않음 |
| 코드 수정 | 하지 않음 |
| OCX, 로그인, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder` | 실행하지 않음 |
| 거래대금 | `PROVISIONAL` 유지. 순위·20일 평균 확정·유동성 그룹 없음 |
| D1~D9.2 보고서 | 수정하지 않음 |

## 실제 TR에 영향을 주는 잔여

| ID | 영향 |
| --- | --- |
| `F-RAW-OCX` | 원본 OCX 참조로 `SendOrder`를 보낼 수 있다. 시험 승인 불가 |
| `F-REINIT-WIPE` | 전체 삭제 후 명시적 재설치가 한도를 0으로 만든다. 외부 백업 없이는 서버 잔여량을 모름 |
| `F-BUDGET-RACE` | 단일 `collect_stock`에서는 파일 잠금이 막는다. 직접 동시 호출은 막지 못한다 |
| `F-SCAN-BEFORE-CONNECT` | 수집은 `UNKNOWN`에서 멈춘다. 접속 함수는 검사 전에 호출될 수 있다 |
| 재부팅 60분 이후의 시간창 | 이전 부팅 호출은 로컬 60분 창에 들어가지 않는다. 서버 한도 단위는 여전히 미확인 |

## 지원 경로에서 닫은 항목

| 질문 | 결론 |
| --- | --- |
| 다른 Python의 KHOpenAPI를 놓치고 `CLEAN`이 되는가 | 리스트로 들어온 모듈 이름에서는 아니다 |
| 권한 오류를 `CLEAN`으로 두는가 | 아니다. `UNKNOWN`이면 `collect_stock`이 예외 |
| 장부가 없을 때 open이 파일을 만드는가 | 아니다 |
| quiet hold 중에 TR이 나가는가 | 실제 Budget·Guard 테스트에서 나가지 않는다 |
| 헤더 실패 뒤 같은 객체가 다시 TR하는가 | 아니다. 기록된 호출은 한도에 남는다 |
| 벽시계를 앞으로 옮기면 한도가 비는가 | monotonic 창은 비지 않는다 |
| 사용자 확인 전에 `CommConnect`가 나가는가 | Guard `connect`에서는 나가지 않는다 |
| 구분 `"1"`이 아니면 실서버로 다시 로그인하는가 | 기본 설정에서는 하지 않는다 |

## 보호 파일

D8 해시와 일치: `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py`. 불일치 0.

## data/scalp/analysis/stage33d_universe/D9_3_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_FILE_HASHES.csv
File name: D9_3_FILE_HASHES.csv

role,file,bytes,sha256
d9_3_output,D9_3_INDEPENDENT_REAUDIT.md,9071,675f2991c56a9615568bf3bf2eb211b303a3c7bc1f1da9b54782f41b1c53d400
d9_3_output,D9_3_SECURITY_FINDINGS.csv,3008,2d4f01faa551e1d5bc8d4ba2d0e6264a3ecfc5ac81c2b46199eea2dd817d0aa5
d9_3_output,D9_3_CONCURRENCY_AUDIT.md,1849,dcbe00884d69ba43a4f9d2102af755442cca088a3b367e0461b974b5873b85fc
d9_3_output,D9_3_GUARD_BYPASS_REVIEW.md,2412,54eac2298343dd0bfe24579ffd34952d3da99b555584c8c30e812b030b473fc4
d9_3_output,D9_3_TEST_EVIDENCE.csv,3855,dc77b9bc6bd7cfc6894723eedc6a34cb30bfaa0395e6ca4bd72c6f651f7eec78
d9_3_output,D9_3_FIX_PRIORITY.md,1634,63b48600d0c9d49a25e0bdd4f3754b7c99307753a80c2cba1ea7622fa158c04c
d9_3_output,D9_3_DECISION_REGISTER.md,2356,a8b8a08901fa308db3b0a46d6a65190241fb8bc78974608427c41192c18a1a4c
d9_3_output,D9_3_RUN_LOG.jsonl,362,4ad57c72df9caeeb4a7a863199a618897ffaf369038b0b747c37577b7e5a920b
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_3_FIX_PRIORITY.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_FIX_PRIORITY.md
File name: D9_3_FIX_PRIORITY.md

# D9.3 수정 우선순위

이번 문서는 수정 지시가 아니다. 실제 TR을 열기 전에 남아 있는 순서를 적는다. 코드는 고치지 않았다.

| 순서 | ID | 실제 TR에 미치는 영향 |
| --- | --- | --- |
| 1 | `F-RAW-OCX` | OCX를 넘기는 순간 `SendOrder`가 Guard 밖에 있다. 시험을 열 이유가 되지 않는다 |
| 2 | `F-REINIT-WIPE` | 마커·저널·헤더를 모두 지운 뒤 최초 설치를 다시 하면 호출 수가 0이 된다. 60분 hold 뒤에 서버 잔여 한도와 어긋날 수 있다 |
| 3 | `F-BUDGET-RACE` | `collect_stock` 한 스레드는 파일 잠금 안이다. Guard를 직접 동시에 부르면 TR이 두 번 나갈 수 있다 |
| 4 | `F-SCAN-BEFORE-CONNECT` | 수집 시작만 검사한다. 접속은 다른 OCX가 떠 있어도 `connect`까지 갈 수 있다 |
| 5 | `F-MODULE-STRING` | 모듈 필드가 문자열이면 OCX를 놓치고 `CLEAN`이 될 수 있다. 기본 스캐너는 이번 감사에서 실행하지 않았다 |
| 6 | `F-MOCK-SWITCH` | `require_mock_server=False`면 구분 `"1"`이 아니어도 TR 상태에 들어갈 수 있다. 기본 경로는 아니다 |

1과 2가 남아 있는 동안 실제 `opt10081` 시험은 승인하지 않는다. 3은 시험 코드가 한 스레드의 `collect_stock`만 쓰더라도, 그 제한을 코드가 강제하지 않으므로 시험 승인 조건으로 남긴다.

닫힌 D9.1 항목은 이 순위에 다시 넣지 않는다. 프로세스 이름의 오탐 `CLEAN`, 일반 open의 빈 장부 생성, 같은 객체의 헤더 실패 재시도는 지원 경로에서 재현되지 않았다.

## data/scalp/analysis/stage33d_universe/D9_3_GUARD_BYPASS_REVIEW.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_GUARD_BYPASS_REVIEW.md
File name: D9_3_GUARD_BYPASS_REVIEW.md

# D9.3 Guard 우회 검토

지원 경로는 다음뿐이다.

- `DailyBarGuard.dynamic_call`은 `SendOrder`, `CommTerminate`, `SetRealReg`, `SendCondition`, `CommKwRqData`로 시작하면 OCX 전에 예외를 낸다.
- `dynamic_call("CommConnect")`는 항상 거부한다. 접속은 `connect()`이고, 상태는 `USER_CONFIRMED_MOCK`일 때만이다.
- `dynamic_call("CommRqData")`는 항상 거부한다. TR은 `comm_rq_opt10081`이고, 상태가 `TR_ALLOWED`이며 저널 `record_intent`가 성공한 뒤에만 OCX로 간다.
- `GetLoginInfo`는 인자가 `GetServerGubun`이고 서버 확인 이후 상태일 때만 OCX로 간다.
- 기본 `require_mock_server=True`에서 구분 값이 `"1"`이 아니면 상태는 `BLOCKED`이고 `connect`를 다시 부르지 않는다.

`shutdown()`은 `CommTerminate`를 부르지 않는다.

## 우회

`DailyBarGuard.__init__`이 `self._ocx = ocx`로 두고, `DailyBarCollector`도 `self._ocx`를 둔다. 이름 규칙은 접근을 막지 않는다. 보유한 코드가 `collector._ocx.dynamicCall("SendOrder...")`를 부르면 Guard의 접두사 검사, 상태 머신, 저널 fsync가 모두 빠진다.

재현 조건: 실제 OCX 객체를 `DailyBarCollector` 또는 `DailyBarGuard`에 넘긴 뒤, Guard 메서드 대신 그 객체의 `dynamicCall`을 호출한다. 현재 CLI는 `--live-ocx`여도 OCX를 만들지 않고 종료 코드 2 또는 3을 반환한다. 이번 감사의 Fake 테스트는 Guard를 통할 때 `SendOrder`가 Fake 호출 목록에 없음을 확인한다. 원본 객체 경로의 `SendOrder`는 테스트하지 않으며, 막혀 있지 않다.

따라서 `SendOrder` 차단은 모든 접근 경로에 적용되지 않는다. Guard를 통하는 호출에만 적용된다.

## 상태 머신 옆길

`set_input_value`는 상태를 보지 않고 `SetInputValue`를 OCX에 보낸다. `comm_rq_opt10081`은 그 전에 상태를 본다. 로그인 전 TR은 막히고, 로그인 전 입력값 전달은 막히지 않는다.

`require_mock_server=False`로 Guard를 만들면 `confirm_mock_server`가 `"1"`이 아닌 구분도 `MOCK_SERVER_CONFIRMED`로 둔다. CLI 기본 설정은 `True`다.

`arm_mock_session`은 사용자 확인부터 `TR_ALLOWED`까지 한 메서드로 호출한다. 서버 구분 검사를 건너뛰지는 않는다. 사람이 모의서버를 골랐다는 사실 자체를 확인하지는 않는다.

## data/scalp/analysis/stage33d_universe/D9_3_INDEPENDENT_REAUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_INDEPENDENT_REAUDIT.md
File name: D9_3_INDEPENDENT_REAUDIT.md

# D9.3 독립 재감사

읽기 전용이다. `tools/daily_collector/`와 `tests/test_daily_collector.py`는 수정하지 않았다. `main.py`, OCX 초기화, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, 로그인, KOA Studio, 시세 조회는 실행하지 않았다.

## 판정

**PASS_WITH_WARNINGS**

D9.1의 세 가지 높은 결함은 지원 경로에서 닫혀 있다. 프로세스 검사가 모르는 대상을 `CLEAN`으로 두지 않고, 일반 open은 장부를 만들지 않으며, 헤더 기록에 실패한 같은 Budget 객체는 다음 TR로 가지 않는다. 시계와 로그인 상태 머신도 코드와 Fake 테스트에 있다.

이 판정은 구현 승인도, 실제 TR 승인도 아니다. 아래에 적은 잔여는 단일 스레드 `collect_stock`을 당장 뚫지는 않지만, 실제 TR 시험의 한도 기억과 `SendOrder` 차단을 코드만으로 보장하지 못한다.

이번 감사에서 Fake 회귀를 다시 실행했다. 421건 OK, 28.863초. 보호 파일 `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py`는 D8 해시와 같고 불일치는 0건이다.

## 다섯 항목

| 항목 | 코드 | 테스트가 실제로 보는 것 | 결론 |
| --- | --- | --- | --- |
| 다른 Python의 KHOpenAPI | `classify_process_snapshot`이 모듈 이름에 `khopenapi`가 있으면 `OTHER_OCX`. 자신의 PID만 건너뜀 | 목록을 직접 넣은 실함수. `python.exe` + `KHOpenAPI.ocx`는 `OTHER_OCX`. 자신의 PID에만 OCX가 있으면 `CLEAN` | 지원 판정은 닫힘. 기본 PowerShell 스캐너는 실행하지 않음 |
| 권한 오류는 `UNKNOWN`, 그러면 차단 | `inspect_error` 또는 모듈 목록 `None`이면 `UNKNOWN`. `ensure_exclusive_environment`는 `CLEAN`이 아니면 예외 | 합성 행이 `UNKNOWN`과 PID를 반환. 수집기는 주입된 `UNKNOWN`에서 `ProcessExclusionError`, Fake `CommRqData` 0 | 닫힘. 빈 모듈 목록은 오류가 아니면 `CLEAN` |
| 최초 설치와 일반 실행 분리 | `initialize_install(confirmed=True)`만 생성. open은 둘 다 없으면 `LedgerNotInitialized`, 하나만 있으면 `LedgerMissingBlocked` | 저널만 삭제, 마커만 삭제, 둘 다 없는 open이 파일을 만들지 않음 | 자동 재생성은 닫힘 |
| 60분 quiet hold 중 TR 차단 | 기본 `first_run_quiet_hold_sec`는 3600. `record_intent`가 `QuietHoldError` | 실제 Budget·Guard. hold 중 `CommRqData` 없음. 3601초 뒤에만 hold 해제 | 닫힘. 기존 01~17은 헬퍼가 3601초를 먼저 넘겨 이 경로를 보지 않음 |
| 저널 fsync 후 TR, 헤더 실패 시 `POISONED` | `_append_raw`가 저널 fsync 다음에 헤더를 씀. 헤더 예외는 객체를 `POISONED`. 다음 `record_intent`는 OCX 전 | 실제 Guard. 첫 호출 `OSError`, 둘째 `BudgetPoisonedError`, `CommRqData` 0, 시간창 카운트 1 | 같은 객체는 닫힘. 새 객체는 아래 잔여 |
| 부분 기록·체크섬·순번 | 빈 줄, JSON 실패, 해시 불일치, 순번 공백은 `LedgerCorruptError` | 잘린 줄과 seq 3 공백이 다음 open을 멈춤. 해시 변조는 기존 test_12 | 닫힘 |
| monotonic 1초/60초/60분 | `rolling_counts`가 같은 `boot_id`의 monotonic만 사용 | 벽시계 +3600초 뒤에도 시간당 1건 한도 유지 | 닫힘. `GetTickCount64` 경로는 이번 실행에서 호출하지 않음 |
| 시간 역행 | 벽시계 또는 같은 부팅의 monotonic이 뒤로 가면 `CLOCK_ANOMALY`를 남기고 재오픈도 차단 | 두 테스트 모두 실제 Budget. 재오픈 후 두 번째 의도도 거부 | 닫힘 |
| 재부팅 후 60분 | `boot_id`가 바뀌면 저널을 유지하고 새 hold | 시도 횟수 1 유지, 새 창 카운트 0, `QuietHoldError` | 코드는 명세와 같음. 60분이 지난 뒤 이전 부팅 호출은 시간창에 없음 |
| 로그인 상태 | 확인 전 `connect` 거부. `TR_ALLOWED` 전 `comm_rq_opt10081` 거부. 구분 `"1"`만 통과. `"0"`은 `BLOCKED`이고 재연결 없음 | 실제 Guard와 Fake 호출 목록. `CommConnect` 0 또는 1, `CommRqData`는 모의 확인 후에만 | 기본값에서는 닫힘. `require_mock_server=False`는 아래 잔여 |

## 거래대금

`trading_value_raw`는 응답 문자열 그대로다. 빈 값은 `None`이고 0으로 바꾸지 않는다. `trading_value_assumed_krw`는 잠정 배수로 계산한 파생 값이다. `trading_value_unit_status` 기본값은 `PROVISIONAL`이다. 재계산은 상태가 `PROVISIONAL`으로 시작할 때만 허용하고 raw 열은 갱신하지 않는다.

거래대금으로 종목을 정렬하거나, 20일 평균을 확정 거래대금으로 쓰거나, 유동성 그룹을 고르는 코드는 `tools/daily_collector/`에 없다. 검증기는 값이 비거나 파싱되지 않으면 행 오류를 낼 뿐, 그 값으로 순위를 만들지 않는다.

## 잔여 A. 장부 전체 삭제

마커와 저널이 함께 없으면 open은 `LedgerNotInitialized`이고 파일을 만들지 않는다. 지워진 호출 수는 복구하지 못한다.

같은 자리에서 `initialize_install(confirmed=True)` 또는 CLI `--initialize-install --confirm-first-install`을 실행하면, 마커·저널·헤더가 모두 없을 때 빈 장부를 새로 만든다. 일반 open의 자동 재생성은 아니지만, 문서화된 최초 설치 절차가 삭제된 이력을 0으로 다시 시작한다. 새 장부에는 60분 quiet hold가 다시 걸린다. hold가 끝나면 이전 호출은 한도에 없다.

마커·저널·헤더 중 하나라도 남아 있으면 설치 함수는 `AlreadyInitialized`로 거절한다. 헤더만 남은 경우는 open도 설치도 되지 않아 멈춘다. 실패 방향이지만 복구 절차는 없다.

백업이 필요하다. 프로그램 밖에 저널 사본이 없으면, 삭제 뒤에 서버가 기억하는 호출 수를 이 장부로 되돌릴 방법이 없다. 실제 TR 전에는 그 사본과, 삭제가 있었는지에 대한 확인이 없으면 한도를 믿을 수 없다.

## 잔여 B. 모듈 검사

일반 권한에서 시스템 PID 모듈을 열지 못하면 기본 스캐너는 `UNKNOWN`이 되기 쉽고, 그때 `collect_stock`은 시작하지 않는다. 검사 실패를 `CLEAN`으로 바꾸는 분기는 `classify_process_snapshot`에 없다.

예외와 혼동 가능한 경로는 따로 있다.

- 모듈 값이 문자열이 되면 한 글자씩 이어 붙여 `khopenapi.ocx`를 놓치고 `CLEAN`이 될 수 있다. 테스트는 리스트만 넣는다. PowerShell `ConvertTo-Json`은 원소가 하나인 배열을 문자열로 내릴 수 있다. `python.exe`에 모듈이 여러 개면 배열로 남아 이번 요구 사례는 걸릴 가능성이 높다. 기본 스캐너는 실행하지 않아 확인하지 못했다.
- 오류 없이 모듈 목록이 빈 리스트면 `CLEAN`이다.
- 프로세스 검사는 `collect_stock` 안에만 있다. `connect`와 `arm_mock_session`은 검사하지 않는다. dry-run도 검사하지 않는다. `UNKNOWN`이어도 로그인 호출까지는 막을 수 있다.

검사하지 못한 프로세스가 하나라도 있으면 수집은 허용하지 않는다.

## 잔여 C. 동시성

`record_intent`와 `_append_raw`에는 잠금이 없다. 두 스레드가 같은 객체의 `_last_seq`를 읽고 같은 순번을 쓸 수 있다. 그 다음 open은 순번 불일치로 멈추지만, 두 `CommRqData`는 이미 나갔을 수 있다.

`collect_stock`은 그 전에 파일 잠금을 잡고, 예외가 나도 `__exit__`에서 푼다. 같은 프로세스의 두 번째 `collect_stock`은 살아 있는 PID 때문에 거부된다. 잠금 획득 중 쓰기가 실패하면 잠금 파일이 남을 수 있고, 그때는 다음 시작이 막힌다. 프로세스를 죽이면 PID가 죽은 뒤에만 다음 프로세스가 잠금을 가져간다. 액세스 거부는 죽은 것으로 보지 않는다.

직접 `comm_rq_opt10081`을 두 스레드에서 부르면 파일 잠금 밖에 있다. 동시성 테스트는 없다.

## 잔여 D. Guard 밖 OCX

`DailyBarCollector._ocx`와 `DailyBarGuard._ocx`에 원본 객체가 있다. 그 객체의 `dynamicCall("SendOrder...")`는 Guard를 지나지 않는다. `SendOrder` 차단은 `DailyBarGuard.dynamic_call`과 `connect`/`comm_rq_opt10081` 경로에만 있다.

지금 CLI의 실OCX 경로는 종료 코드 3으로 OCX를 만들기 전에 끝난다. 그래서 현재 실행 파일만 보면 우회가 호출되지는 않는다. 실제 OCX를 이 클래스에 넘기는 순간 우회가 가능하다. 실제 TR 시험은 이 참조가 남아 있는 동안 승인할 단계가 아니다.

`SetInputValue`는 `TR_ALLOWED` 전에도 OCX에 닿는다. TR은 아니다. `require_mock_server=False`이면 `GetServerGubun`이 `"1"`이 아니어도 모의 확인을 통과한다. 기본값은 `True`이고 CLI는 이 값을 끄지 않는다. `arm_mock_session`은 사용자 확인을 호출자가 대신 누른다. 테스트 헬퍼가 기존 17건에서 이 메서드를 부른다. 수집기 본체가 로그인 절차를 대신 수행하지는 않는다.

## data/scalp/analysis/stage33d_universe/D9_3_RUN_LOG.jsonl

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_RUN_LOG.jsonl
File name: D9_3_RUN_LOG.jsonl

{"ts":"2026-12-18T23:41:00+09:00","action":"read_only_reaudit","targets":["tools/daily_collector","tests/test_daily_collector.py","D9_1_INDEPENDENT_CODE_AUDIT.md","D9_2 reports"],"code_modified":false,"ocx_called":false,"main_py_executed":false,"unittest":"421 OK in 28.863s","protected_hash_mismatch":0,"verdict":"PASS_WITH_WARNINGS","real_tr_approved":false}

## data/scalp/analysis/stage33d_universe/D9_3_SECURITY_FINDINGS.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_SECURITY_FINDINGS.csv
File name: D9_3_SECURITY_FINDINGS.csv

id,severity,area,status,real_tr_impact,summary,reproduction
F-RAW-OCX,high,guard,OPEN,BLOCKS_REAL_TR,DailyBarCollector._ocx and DailyBarGuard._ocx keep the raw OCX. SendOrder on that object never enters the guard.,Pass a live OCX into the collector and call ocx.dynamicCall SendOrder. Current CLI returns before creating an OCX.
F-REINIT-WIPE,high,ledger,OPEN,BLOCKS_REAL_TR,"Deleting marker, journal, and header, then initialize_install(confirmed=True), creates an empty ledger. Open alone does not. A new 60-minute hold starts and prior calls are gone.",Delete the three files and run initialize_install or CLI --initialize-install --confirm-first-install.
F-BUDGET-RACE,medium,concurrency,OPEN,BLOCKS_REAL_TR_IF_DIRECT_CALL,record_intent has no lock. Two threads can write the same sequence and both reach CommRqData. collect_stock holds a file lock and releases it on exception.,Call comm_rq_opt10081 on one guard from two threads. No test covers this.
F-SCAN-BEFORE-CONNECT,medium,process,OPEN,DOES_NOT_BLOCK_CONNECT,UNKNOWN blocks collect_stock only. connect and arm_mock_session do not scan. Dry-run does not scan.,"Arm the guard while the injected scanner would return UNKNOWN, then observe CommConnect already recorded."
F-MODULE-STRING,medium,process,OPEN,LATENT_FALSE_CLEAN,"If modules is a string, classify joins characters and can miss khopenapi.ocx, returning CLEAN. Tests pass lists only. The PowerShell scanner was not run.",classify_process_snapshot with modules equal to the string KHOpenAPI.ocx and a python.exe name.
F-MOCK-SWITCH,medium,login,OPEN,OFF_BY_DEFAULT,require_mock_server False accepts a server gubun other than 1. Default and CLI keep it True.,"Construct DailyBarGuard with require_mock_server=False and server gubun 0, then arm_mock_session."
F-EMPTY-MODULES,low,process,OPEN,SAFE_IF_ERROR_SET,An empty module list with no inspect_error is CLEAN. Access-denied rows with modules None are UNKNOWN.,Snapshot row with modules [] and inspect_error None.
F-HEADER-ORPHAN,low,ledger,OPEN,FAIL_CLOSED,Header left behind without marker and journal: open raises LedgerNotInitialized and initialize raises AlreadyInitialized.,"Delete marker and journal, leave ledger_header.json, then open and initialize."
F-POISON-NOT-DURABLE,low,journal,ACCEPTED,COUNTER_KEPT,"Header-failure poison is in memory. A new Budget reloads the valid journal, rebuilds the header, and can issue another TR. The failed attempt still counts.","After HEADER_WRITE_FAILED, construct a second PersistentCallBudget on the same journal."
F-BOOT-WINDOW,low,clock,ACCEPTED,SERVER_QUOTA_UNKNOWN,"After reboot the 60-minute hold blocks TR, then the new boot hour window does not include earlier calls. Attempt counts still cross boots.","Change boot_id, wait out the hold, and read rolling_counts."
F-SETINPUT-EARLY,low,guard,OPEN,NOT_A_TR,set_input_value calls OCX SetInputValue before TR_ALLOWED. comm_rq_opt10081 still checks the state.,Call set_input_value from DISCONNECTED and read Fake OCX calls.

## data/scalp/analysis/stage33d_universe/D9_3_TEST_EVIDENCE.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_3_TEST_EVIDENCE.csv
File name: D9_3_TEST_EVIDENCE.csv

test,real_budget,real_guard,fake_ocx_calls_checked,what_assertion_shows,gap
test_01..17,yes,yes,yes,"collector path, raw trading value, budget restart, corrupt journal, SendOrder via guard","Harness calls initialize, advances 3601 seconds, and arm_mock_session, so these tests do not prove quiet hold or the login gates."
test_d92_python_with_ocx_module_is_not_clean,no,no,no,classify_process_snapshot list input: other python with KHOpenAPI.ocx is OTHER_OCX; own PID is excluded,Does not call default_process_scanner or PowerShell.
test_d92_module_inspect_error_is_unknown,no,no,no,modules None plus access-denied text returns UNKNOWN and lists the PID,"Synthetic row, not a live access check."
test_d92_unknown_blocks_collection,yes,yes,yes,Injected UNKNOWN scanner raises ProcessExclusionError and CommRqData is absent,"Scanner is a lambda. arm_mock_session already ran, so CommConnect can be present before the scan."
test_d92_marker_ledger_mismatch_blocks_without_recreate,yes,no,no,Deleting journal or marker raises LedgerMissingBlocked and does not recreate. Missing both on open raises LedgerNotInitialized.,Does not assert that initialize_install after deleting all three files is refused. That path creates a new ledger.
test_d92_first_run_quiet_hold_blocks_tr,yes,yes,yes,"Real budget quiet hold 3600s, real guard, CommRqData absent, hold clears after advance 3601","Uses quiet_hold_sec argument, not a deleted-ledger restart."
test_d92_header_failure_poisons_and_blocks_next_tr,yes,yes,yes,"Header override raises OSError, object is POISONED, second comm_rq raises BudgetPoisonedError, CommRqData absent, count stays 1",Does not open a second Budget. A new object is not poisoned.
test_d92_partial_journal_and_sequence_mismatch_fail_closed,yes,no,no,Truncated line and a seq gap raise LedgerCorruptError on the next open,Appends a bad line. It is not a killed process mid-fsync.
test_d92_restart_and_monotonic_recovery_ignore_wall_jump,yes,no,no,New Budget keeps the intent. Wall clock plus 3600s still hits HOUR_LIMIT,FakeClock only. GetTickCount64 not called.
test_d92_wall_clock_backward_is_clock_anomaly,yes,no,no,Backward wall clock poisons and a reopened budget stays CLOCK_ANOMALY,No automatic acknowledgement in the test.
test_d92_reboot_starts_quiet_hold_without_deleting_history,yes,no,no,"New boot id keeps attempt count, zeros the new window, and raises QuietHoldError",Does not boot Windows. Hour window after the hold is not asserted.
test_d92_login_state_machine_blocks_until_mock_confirmed,yes,yes,yes,connect blocked before confirm; TR blocked before login and before gubun; gubun 0 blocks and does not reconnect; gubun 1 allows one CommRqData; SendOrder absent from Fake calls,Does not call the raw OCX. require_mock_server stays default True. arm_mock_session supplies the user confirmation.
test_d92_access_denied_pid_is_not_treated_as_dead,no,no,no,interpret_open_process treats error 5 as alive,Does not call OpenProcess.
test_d92_monotonic_backward_is_clock_anomaly,yes,no,no,Same-boot monotonic step backward sets CLOCK_ANOMALY,Direct field write on FakeClock.
test_11,yes,no,no,Reopen without a result still counts the intent,Not an OS kill during fsync.
test_13,yes,yes,yes,Live same-PID lock and injected MAIN_PY or UNKNOWN raise ProcessExclusionError,Not the default scanner.
test_14,yes,yes,yes,"Guard blocks SendOrder, CommTerminate, SetRealReg, account GetLoginInfo, and a non-opt10081 TR before Fake OCX","State is still DISCONNECTED, so the bad TR is blocked by the TR code check as well."
test_16,yes,yes,yes,Continuation counts separately. CLI --live-ocx without approval returns 2,Does not construct an OCX.
suite,n/a,n/a,n/a,421 tests OK in 28.863s on 2026-12-18. Includes the 30 collector tests.,No new tests were added or executed beyond this existing suite. Real OCX was not called.

## data/scalp/analysis/stage33d_universe/D9_4_CONCURRENCY_TEST_RESULTS.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_CONCURRENCY_TEST_RESULTS.md
File name: D9_4_CONCURRENCY_TEST_RESULTS.md

# D9.4 동시성 시험

실행: `C:\Python39-32\python.exe -X utf8 -m unittest tests.test_daily_collector`

환경: Fake OCX, `FakeClock`, 임시 보호 경로. 실제 OCX와 키움 TR은 호출하지 않았다.

## 잠금

`PersistentCallBudget`이 `threading.RLock`을 갖고 있다. `record_intent`, `record_result`, `record_stop`, `acknowledge_clock_anomaly`는 잠금을 잡고 풀다.

sequence 번호는 `_append_raw`에서 잠금을 쥔 채로 `_last_seq + 1`을 부여하고 저널에 쓴다. 예산 확인 `can_issue_now`부터 `TR_INTENT` 기록까지 `_record_intent_unlocked` 안에서 이어서 실행된다.

`commit_intent_and_call`은 같은 잠금을 intent 기록과 OCX 콜백이 끝날 때까지 놓치지 않는다. Guard의 `comm_rq_opt10081`은 이 함수로만 `CommRqData`에 들어간다. 콜백 안에서 `BEFORE_COMM_RQ` 검사를 하고, 그 다음에 `invoke`가 `opt10081`을 호출한다.

같은 종목에 결과가 없는 intent가 있으면 `INFLIGHT_DUPLICATE`다. 두 스레드가 같은 종목을 동시에 넣으면 하나만 기록된다.

잠금 획득이 5초 안에 안 되면 `LOCK_TIMEOUT`으로 poison하고 `BudgetPoisonedError`를 낸다. 소유 스레드가 죽은 채 잠금이 남아 있으면 `LOCK_ABANDONED`다. 풀지 않은 횟수가 어긋나면 `LOCK_UNDERFLOW`다. `lock_health`는 `held`, `owner`, `enters`, `exits`, `balanced`를 돌려준다.

예외가 나도 `finally`에서 잠금을 풀다. 백업 복사가 실패하면 poison된 뒤 다음 intent는 `BudgetPoisonedError`다. OCX 콜백이 `DailyGuardViolation`이 아닌 예외를 내면 `OCX_CALL_UNCLEAR`로 poison한다. `CommRqData` 직전 검사 실패도 이 경우에 해당하고, 그때는 `CommRqData` 자체가 호출되지 않는다. 이미 쓴 intent는 한도에 남는다.

Qt 이벤트 스레드로 직렬화하지는 않았다. `QAxWidget`을 만들지 않는 제약 때문에 Budget 잠금이 직렬화 지점이다.

## 결과

| 시험 | 메서드 | 결과 |
| --- | --- | --- |
| T09 두 스레드 `record_intent` | `test_d94_t09_t10_concurrent_intents_have_unique_sequences` | 통과 |
| T10 sequence 중복 없음 | 같은 메서드 | 통과. 두 sequence가 다르고 저널 줄 수가 2 |
| T11 같은 종목 동시 요청 | `test_d94_t11_same_stock_concurrent_request_blocked` | 통과. 성공 1, `INFLIGHT_DUPLICATE` 1 |
| T12 잠금 중 예외 | `test_d94_t12_lock_exception_is_fail_closed` | 통과. poison, `balanced=True`, 다음 호출 거부 |

이 네 시험은 수집기 47건과 전체 438건 안에 포함된다. 둘 다 `OK`다.

## data/scalp/analysis/stage33d_universe/D9_4_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_DECISION_REGISTER.md
File name: D9_4_DECISION_REGISTER.md

# D9.4 결정 장부

| 항목 | 결정 |
| --- | --- |
| 판정 | `REQUESTED_FIXES_CLOSED` |
| 의미 | D9.3의 네 잔여를 코드와 Fake 시험으로 닫았다. 성공 조건 미달은 없다 |
| 실제 TR 시험 승인 | 하지 않음 |
| D10 승인 | 하지 않음 |
| 실계좌 사용 | 하지 않음 |
| 코드 범위 | `tools/daily_collector`와 `tests/test_daily_collector.py` |
| OCX, 로그인, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder` | 실행하지 않음 |
| 거래대금 | `PROVISIONAL` 유지. 순위와 유동성 그룹 없음 |
| D1~D9.3 보고서 | 수정하지 않음 |
| 보호 파일 | `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py` 해시 불일치 0 |

## 닫은 잔여

| ID | 결정 |
| --- | --- |
| `F-RAW-OCX` | 원본 위젯은 Collector·Guard 속성에 없다. `dynamicCall`은 허용 목록을 통과한 `OcxGateway.invoke` 한 곳이다. 검사 없는 `_call`은 없다 |
| `F-REINIT-WIPE` | 최초 설치는 확인된 `initialize_install`만 가능하다. 증인이 있는데 저널이 없으면 영구 BLOCKED. 일반 실행은 이력을 지울 수 없다 |
| `F-BUDGET-RACE` | sequence, 예산 확인, `TR_INTENT`, Guard TR 승인이 같은 Budget 잠금 안에 있다. 같은 종목의 동시 TR은 `INFLIGHT_DUPLICATE` |
| `F-SCAN-BEFORE-CONNECT` | 문자열·경로 모듈을 검사한다. 연결 전과 `CommRqData` 직전에 다시 검사한다. `UNKNOWN`과 예외는 `CLEAN`이 아니며 TR을 막는다 |

## 승인하지 않는 이유

- 위젯을 생성한 호출자의 참조와, `invoke` 클로저를 직접 여는 같은 프로세스 접근은 남아 있다.
- 보호 경로와 로컬 장부를 모두 지우면 이전 호출은 복구되지 않는다. 그 상태를 설치되지 않았던 것의 증명으로 쓰지 않는다.
- 재부팅 이후 60분 창이 이전 부팅 호출을 포함하지 않는 점은 이번 단계에서 바꾸지 않았다.
- 직렬화는 Budget 잠금이다. Qt 이벤트 스레드는 만들지 않았다.

## 시험

Fake 기준 T01–T20 통과. 전체 438건 `OK`. 기존 421건 회귀 포함.

## data/scalp/analysis/stage33d_universe/D9_4_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_FILE_HASHES.csv
File name: D9_4_FILE_HASHES.csv

role,file,bytes,sha256
d9_4_output,D9_4_FIX_REPORT.md,2958,ec346b7544a01e4191a2d3d57783b0b7525799d2a7d68466fc7686fec75ac9ed
d9_4_output,D9_4_GUARD_ISOLATION_REPORT.md,2728,5a04c79ba8a9e14279514d80bb503ade2542ab1a2e2a2692a2073a69afa47621
d9_4_output,D9_4_LEDGER_RECOVERY_REPORT.md,4100,237e962e5eefa39470fe04c588bd8083fb7c3f4efdf766de4ad2046c2e815689
d9_4_output,D9_4_CONCURRENCY_TEST_RESULTS.md,2620,834ab24e1f438dbab9b78594a1e7162c94fcc605a68f5cbeb9a40706069a1056
d9_4_output,D9_4_PROCESS_DETECTION_REPORT.md,2684,55437471f4fa30e7c471f2f149a352315de9e9188391b37fc997f45a1bc63309
d9_4_output,D9_4_SECURITY_TEST_RESULTS.md,2702,1a337062d753ce339f12514917ae97027175063738d17d871ea39b21e8f901ab
d9_4_output,D9_4_DECISION_REGISTER.md,2143,b62c59adbd222affeb8b8d64c3020933c76cd87d9e184a8415dfc14fb44788a0
d9_4_output,D9_4_RUN_LOG.jsonl,744,4d9b77be5953a22f90c3785792173e8eb7a7022689157878a00fc82499f25ce6
d9_4_source,tools/daily_collector/call_budget.py,45140,fe297e843bd621a282466074f372ca3e81eb7a2ebbb215505794c82284b042e2
d9_4_source,tools/daily_collector/daily_guard.py,17531,411e0469d47179d90f65053769665b9fe509d6dfcfa9ab60d8c677df75da215f
d9_4_source,tools/daily_collector/daily_collector.py,20011,60f5195c7ea027eceea5779722cb6a01b3fb0ce6615179b9bbdbe05550b9d77e
d9_4_source,tools/daily_collector/config.py,4916,4eafb9ccdaaf2269cc54a9db2c3da7b45c1cb9a88f84c1fe27509014c6f5b654
d9_4_source,tools/daily_collector/run_daily_collection.py,7631,9ebe9b6b3cb5b2eda1b6525bad8445798dc7a948a87d4c867f8e6cfb4e5f93a0
d9_4_source,tests/test_daily_collector.py,55460,7dabdea612ee20c81770677cfb1c3938dbea8353b101a323f6a0b170f68ebac5
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_4_FIX_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_FIX_REPORT.md
File name: D9_4_FIX_REPORT.md

# D9.4 수정 보고

판정: `REQUESTED_FIXES_CLOSED`

실제 TR 시험과 D10은 승인하지 않는다. 실계좌도 승인하지 않는다.

이번 단계는 `tools/daily_collector`와 Fake OCX 테스트만 수정했다. `main.py`, `TradingEngine`, `order_safety.py`, `tools/stage2c_safe_runner.py`, Stage2C Guard, Stage2D COLLECT_ONLY, 실시간 Collector, D9.3 이전 보고서는 수정하지 않았다.

거래대금 필드는 그대로다. `trading_value_raw`, `trading_value_assumed_krw`, `trading_value_unit_status`, `TRADING_VALUE_UNIT_STATUS = PROVISIONAL`. 잠정 거래대금으로 순위나 유동성 그룹을 만들지 않았다. 기존 원본 행은 덮어쓰지 않았다.

## 닫은 항목

| D9.3 잔여 | 이번 수정 |
| --- | --- |
| `F-RAW-OCX` | Collector와 Guard 속성에 원본 OCX를 두지 않는다. `dynamicCall`은 `OcxGateway.invoke` 한 곳이며, 허용 목록 검사 뒤에만 실행된다 |
| `F-REINIT-WIPE` | 최초 설치와 일반 실행을 분리했다. 설치 기록은 프로젝트 장부와 다른 보호 경로에 둔다. 설치 기록이 있는데 저널이 없으면 영구 BLOCKED |
| `F-BUDGET-RACE` | Budget 잠금 안에서 sequence 발급, `TR_INTENT` 기록, Guard의 TR 호출을 한 번에 처리한다 |
| `F-SCAN-BEFORE-CONNECT` | 모듈 값의 문자열·경로·딕셔너리를 검사한다. 연결 전과 `CommRqData` 직전에 다시 검사한다. 실패와 `UNKNOWN`은 TR을 막는다 |

## 검증

- 수집기 테스트 47건 통과. 이 중 D9.4 메서드 17건이 T01–T20을 덮는다.
- 기존 16개 테스트 모듈 전체 438건 통과 (`421 + 17`). 마지막 실행 33.770초, 결과 `OK`.
- 보호 파일 3개의 SHA256이 D9.3에 기록된 값과 같다. 불일치 0.
- 실행 환경은 `C:\Python39-32\python.exe`. Fake OCX와 주입한 스캐너만 사용했다.
- `GetTickCount64`, 실제 PowerShell 프로세스 스캐너, `QAxWidget`, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, 키움 로그인은 실행하지 않았다.

## 남아 있는 한계

이 한계 때문에 실제 TR은 승인하지 않는다.

- 위젯을 만든 호출자는 그 객체를 계속 갖고 있다. 수집기 쪽 참조는 `invoke`와 `bind_signal`의 클로저 안에만 있다. 같은 프로세스에서 클로저를 열면 위젯에 닿을 수 있다. 속성 getter나 허용 목록을 건너뛰는 `_call`은 없다.
- 보호 경로와 로컬 장부를 모두 지운 뒤에는 예전 호출을 복구할 수 없다. 그 상태를 예전 설치의 증명으로 쓰지 않는다. 일반 open은 장부를 만들지 않는다. 읽을 수 없는 보호 경로는 BLOCKED다.
- OCX 호출 직렬화는 Budget 잠금이다. Qt 이벤트 스레드를 만들지 않았다. `QAxWidget` 생성이 금지되어 있기 때문이다.
- 재부팅 뒤 60분 창이 이전 부팅의 호출을 포함하지 않는 문제는 이번 수정 범위가 아니다.

## data/scalp/analysis/stage33d_universe/D9_4_GUARD_ISOLATION_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_GUARD_ISOLATION_REPORT.md
File name: D9_4_GUARD_ISOLATION_REPORT.md

# D9.4 Guard 격리

## 참조 구조

`DailyBarCollector`는 생성자 인자 `ocx`를 필드에 저장하지 않는다. `_ocx`와 `ocx` 속성이 없고, `get_ocx`나 `raw_ocx` 같은 반환 함수도 없다. 인자는 `DailyBarGuard` 생성으로만 넘어간다.

`DailyBarGuard`도 위젯을 필드로 두지 않는다. 생성 직후 `OcxGateway`만 보관한다.

`OcxGateway`는 위젯을 속성으로 저장하지 않는다. `invoke`와 `bind_signal` 두 함수의 클로저만 위젯을 본다. 예전에 있던 검사 없는 `_call` 트램폴린은 제거했다. 허용 목록을 통과하지 않고 `dynamicCall`에 닿는 메서드는 없다.

`tools/daily_collector/daily_guard.py`의 `dynamicCall` 속성 접근은 1곳이다. `daily_collector.py`에는 없다. T02가 AST로 이 개수를 확인한다. T01은 Collector의 `__dict__` 트리를 걸어 위젯 객체가 없는지 본다. 이 검사는 클로저 셀은 따라가지 않는다.

## 단일 호출 관문

`invoke`는 `dynamicCall` 전에 `_enforce_allow_list`를 실행한다.

허용 이름: `CommConnect`, `GetConnectState`, `GetLoginInfo`, `SetInputValue`, `CommRqData`, `GetRepeatCnt`, `GetCommData`.

막히는 접두: `SendOrder`, `CommTerminate`, `SetRealReg`, `SendCondition`, `CommKwRqData`.

추가 제한:

- `GetLoginInfo`는 인자가 `GetServerGubun`일 때만 통과한다. 계좌·사용자 조회는 막는다.
- `CommRqData`는 두 번째 인자가 `opt10081`일 때만 통과한다.
- Guard의 `dynamic_call("CommRqData", ...)`는 직접 호출을 막고 `comm_rq_opt10081`만 쓰게 한다.
- `GetRepeatCnt`와 `GetCommData`는 opt10081 응답 처리 중에만 통과한다.
- 신호 연결은 `OnReceiveTrData`, `OnReceiveMsg`만 허용한다.

`CommRqData`는 상태가 `TR_ALLOWED`일 때만 나간다. 그 상태는 사용자 모의 확인, `CommConnect`, 로그인 성공, `GetServerGubun` 확인을 거친 뒤다. 기본값 `require_mock_server=True`에서는 구분이 `"1"`이 아니면 `BLOCKED`이고 실서버 재로그인은 하지 않는다.

## 종료

`ShutdownManager.shutdown`이 유일한 종료 진입이다. 응답 상태와 입력 버퍼를 지우고 Guard를 닫는다. `CommTerminate`는 호출하지 않는다. 허용 목록 밖이므로 `invoke("CommTerminate()")`도 위젯에 닿기 전에 예외가 난다. T03과 T19가 이를 확인한다.

## 같은 프로세스 한계

위젯을 만든 쪽은 그 참조를 그대로 갖고 있다. 수집기가 빼앗을 수 없다. 수집기·Guard 속성 트리에는 없고, 호출은 허용 목록을 거친다. 클로저를 직접 열어 위젯을 꺼내는 같은 프로세스 코드까지 막았다고 보지 않는다.

## data/scalp/analysis/stage33d_universe/D9_4_LEDGER_RECOVERY_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_LEDGER_RECOVERY_REPORT.md
File name: D9_4_LEDGER_RECOVERY_REPORT.md

# D9.4 장부와 복구

## 경로 분리

호출 저널은 저장소의 `ledger_dir`에 남는다. 파일은 `call_journal.jsonl`과 `ledger_header.json`이다.

설치 기록은 프로젝트 작업 폴더와 다른 보호 경로에 둔다. 기본 경로는 `%LOCALAPPDATA%\CursorAI_daily_collector`이고, `LOCALAPPDATA`가 없으면 홈의 `.cursorai_daily_collector`다. 보호 경로와 저널 디렉터리가 같거나 서로 포함되면 `InstallUnverifiedBlocked`다.

| 위치 | 파일 | 역할 |
| --- | --- | --- |
| `witness_a` | `install_registry.json` | 설치 기록. 저널 디렉터리를 적는다 |
| `witness_a` | `install_marker.json` | quiet hold 마커 |
| `witness_a` | `init_history.jsonl` | 최초 설치 이력만 |
| `witness_a` | `recovery_history.jsonl` | 백업 복구 이력만 |
| `witness_a` | `permanent_block.json` | 저널 소실 뒤의 영구 차단 |
| `witness_b` | `install_stamp.json` | 두 번째 설치 증인 |
| `witness_b/backup` | `call_journal.jsonl` | 호출 저널 사본 |
| `witness_b` | `scan_audit.jsonl` | 프로세스 검사 감사 로그 |

저널과 마커는 같은 디렉터리에 있지 않다. 레지스트리와 스탬프도 서로 다른 witness 디렉터리에 있다.

## 최초 설치와 일반 실행

빈 장부를 만드는 함수는 `initialize_install(..., confirmed=True)`뿐이다. CLI는 `--initialize-install`과 `--confirm-first-install`이 둘 다 있을 때만 호출한다.

이미 레지스트리, 스탬프, 마커 중 하나라도 있으면 `AlreadyInitialized`다. 저널·헤더·백업·차단 파일이 있는데 신규 설치 상태가 아니면 `LedgerMissingBlocked`다. 초기화 이력은 `init_history.jsonl`에 `INITIAL_INSTALL`로 남는다.

일반 open과 dry-run은 장부를 만들지 않는다. `PersistentCallBudget`에는 이력을 지우는 메서드가 없다.

## 저널이 사라졌을 때

설치 증인이 있는데 저널 파일이 없으면 `permanent_block.json`에 `JOURNAL_MISSING`을 기록하고 `LedgerMissingBlocked`를 낸다. 이후 open은 차단 파일이 있는 동안 TR을 허용하지 않는다. 저널이 없다는 사실만으로 신규 설치라고 보지 않는다. T05가 삭제 뒤 open과 재설치가 모두 거부되는 것을 본다.

레지스트리와 스탬프의 유무가 다르면 BLOCKED다. 마커가 없으면 BLOCKED다. 레지스트리를 읽을 수 없으면 `LedgerCorruptError`다. T06과 T07이 이 경우를 본다. 손상된 장부로는 백업 복구 전에 TR을 호출하지 않는다.

보호 경로를 읽을 수 없으면 `InstallUnverifiedBlocked`다. 디렉터리를 만들었다고 해서 설치가 확인된 것은 아니다.

## 백업과 복구

저널 한 줄을 fsync한 뒤 `witness_b/backup/call_journal.jsonl`로 같은 내용을 복사한다. 복사가 실패하면 메모리 상태를 `BACKUP_FAILED`로 poison하고 예외를 다시 낸다.

`restore_ledger_from_backup(..., confirmed=True)`는 두 증인이 있고 백업의 sequence와 줄 해시가 맞을 때만 저널을 바꾼다. 영구 차단 파일을 지우고 `recovery_history.jsonl`에 `RESTORE_BACKUP`을 추가한다. `init_history`는 지우지 않는다. 반환값은 백업의 마지막 sequence다. T08은 복구 뒤 다음 intent의 sequence가 이어서 증가하는 것을 본다. T20은 프로세스를 다시 열었을 때 저널 sequence와 마커·레지스트리가 남는 것을 본다.

## 전부 지운 경우

관리자 권한으로 보호 경로와 로컬 장부를 모두 지우면 이전 호출은 복구되지 않는다. 프로그램은 그 PC에 설치가 있었는지 증명할 수 없다. 그 상태에서 일반 실행은 장부를 만들지 않고 초기화되지 않은 것으로 멈춘다. 보호 경로 자체를 읽을 수 없으면 BLOCKED다.

빈 보호 경로에서 `--confirm-first-install`까지 주고 최초 설치를 다시 실행하면 새 빈 장부가 생긴다. 이것은 이전 장부의 복구가 아니다. 이전 서버 호출량을 알고 있다고 보지 않는다.

## data/scalp/analysis/stage33d_universe/D9_4_PROCESS_DETECTION_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_PROCESS_DETECTION_REPORT.md
File name: D9_4_PROCESS_DETECTION_REPORT.md

# D9.4 프로세스 검사

실제 PowerShell 스캐너와 `GetTickCount64`는 이번 검증에서 실행하지 않았다. 판정은 주입한 스냅샷과 Fake Guard로 확인했다.

## 판정 규칙

`classify_process_snapshot`은 `(status, rules, evidence)`를 돌려준다.

검사 대상은 프로세스 이름, 실행 경로, 명령줄, 모듈이다. 자신의 PID만 건너뛴다.

모듈 값 처리:

- `None`, 빈 값, 알 수 없는 형태는 증거가 아니다. 그 프로세스는 `UNKNOWN`이다.
- 문자열이면 그 문자열 하나를 모듈 이름으로 본다. `"KHOpenAPI.ocx"`를 놓치지 않는다.
- 딕셔너리면 `ModuleName`, `name`, `path` 순으로 본다.
- 리스트면 문자열과 딕셔너리를 각각 펼친다. 빈 리스트는 `CLEAN`이 아니라 `UNKNOWN`이다.

`khopenapi.ocx`와 `khopenapi`를 모듈 문자열, 경로, 이름에서 찾는다. `python.exe`라도 모듈이나 경로에 이 문자열이 있으면 `OTHER_OCX`다. 알려진 실행 파일 이름과 KOA Studio, 다른 `python`의 `main.py`도 막는다.

권한 오류나 `inspect_error`가 있으면 `UNKNOWN`이다. 스캐너 예외도 `UNKNOWN`이다. 실패를 `CLEAN`으로 바꾸는 분기는 없다.

`CLEAN`은 `CLEAN_BASIS:inspected=N;self_excluded=PID;no_khopenapi` 규칙이 있을 때만 유지된다. 근거 규칙이 없으면 `UNKNOWN`과 `MISSING_CLEAN_BASIS`로 바뀐다.

`UNKNOWN`이면 `ensure_exclusive_environment`가 `ProcessExclusionError`를 내고 실행을 막는다.

## 검사 시점

| 단계 | 위치 |
| --- | --- |
| `BEFORE_CONNECT` | `GetServerGubun` 이전, `CommConnect`를 호출하기 전 |
| `BEFORE_COMM_RQ` | Budget 잠금 안, `CommRqData` 직전 |
| `COLLECT` | `collect_stock` 진입과 수집 루프 |
| `DRY_RUN` | CLI가 장부를 열기 전. `--live-ocx`만 있고 승인이 없으면 검사 전에 종료 코드 2 |

감사 로그는 보호 경로의 `witness_b/scan_audit.jsonl`이다. 각 줄에 `stage`, `status`, `rules`, `pids`, `unknown_pids`, `self_pid`, `at_utc`를 남긴다.

## 시험

| 시험 | 확인 | 결과 |
| --- | --- | --- |
| T13 | 모듈 값이 문자열 `KHOpenAPI.ocx`이면 `OTHER_OCX` | 통과 |
| T14 | 모듈 딕셔너리의 경로와 실행 경로의 `khopenapi.ocx`면 `OTHER_OCX` | 통과 |
| T15 | `UNKNOWN`이면 `CommConnect` 전에 중단. 호출 목록에 `CommConnect` 없음 | 통과 |
| T16 | 연결 검사는 `CLEAN`, `CommRqData` 직전 검사는 `UNKNOWN` | 통과 |
| T17 | 직전 검사가 실패하면 `CommRqData`가 호출 목록에 없음 | 통과 |
| T18 | 감사 로그에 `BEFORE_CONNECT`, `CLEAN`, 검사한 PID | 통과 |

## data/scalp/analysis/stage33d_universe/D9_4_RUN_LOG.jsonl

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_RUN_LOG.jsonl
File name: D9_4_RUN_LOG.jsonl

{"event": "collector_unittest", "command": "C:\\Python39-32\\python.exe -X utf8 -m unittest tests.test_daily_collector", "tests": 47, "result": "OK", "real_ocx_calls": 0, "sendorder_calls": 0}
{"event": "full_regression", "tests": 438, "previous_baseline": 421, "new_d94_methods": 17, "elapsed_sec": 33.770, "result": "OK"}
{"event": "protected_hash_check", "files": ["main.py", "tools/stage2c_safe_runner.py", "order_safety.py"], "mismatch": 0}
{"event": "not_executed", "items": ["QAxWidget", "CommConnect", "CommRqData", "CommTerminate", "SendOrder", "Kiwoom login", "KOA Studio", "default_process_scanner", "GetTickCount64"]}
{"event": "decision", "verdict": "REQUESTED_FIXES_CLOSED", "real_tr_approved": false, "d10_approved": false}

## data/scalp/analysis/stage33d_universe/D9_4_SECURITY_TEST_RESULTS.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_4_SECURITY_TEST_RESULTS.md
File name: D9_4_SECURITY_TEST_RESULTS.md

# D9.4 보안 시험 결과

명령:

`C:\Python39-32\python.exe -X utf8 -m unittest tests.test_daily_collector tests.test_stage31_expected_print tests.test_stage31_rehearsal_load tests.test_stage31_session_validator tests.test_stage31_session_id tests.test_stage2d_stats_shutdown tests.test_scalp_bridge tests.test_stage2c_collect_only tests.test_stage2c_safe_runner tests.test_gui_safety tests.test_scalp_main_hooks tests.test_scalp_ops_shutdown tests.test_scalp_collector tests.test_stage05_regular_run tests.test_stage05_analysis tests.test_order_safety`

마지막 전체 실행: 438 tests, 33.770s, `OK`.

수집기만: 47 tests, `OK`. D9.3까지의 수집기 30건에 D9.4 메서드 17건이 더해진 수다. 기존 회귀 421건은 그대로 통과했다.

모든 신규 시험은 Fake OCX와 Mock 스캐너다. 실제 OCX 호출 0건, `SendOrder` 호출 0건.

| ID | 메서드 | 결과 |
| --- | --- | --- |
| T01 | `test_d94_t01_collector_does_not_store_raw_ocx` | 통과 |
| T02 | `test_d94_t02_dynamiccall_only_inside_gateway` | 통과 |
| T03 | `test_d94_t03_external_dynamiccall_blocked` | 통과 |
| T04 | `test_d94_t04_no_ocx_accessor` | 통과 |
| T05 | `test_d94_t05_deleted_journal_stays_blocked` | 통과 |
| T06 | `test_d94_t06_marker_mismatch_blocked` | 통과 |
| T07 | `test_d94_t07_damaged_registry_blocked` | 통과 |
| T08 | `test_d94_t08_backup_restore_keeps_sequence` | 통과 |
| T09 | `test_d94_t09_t10_concurrent_intents_have_unique_sequences` | 통과 |
| T10 | 같은 메서드 | 통과 |
| T11 | `test_d94_t11_same_stock_concurrent_request_blocked` | 통과 |
| T12 | `test_d94_t12_lock_exception_is_fail_closed` | 통과 |
| T13 | `test_d94_t13_t14_string_and_path_modules_detect_ocx` | 통과 |
| T14 | 같은 메서드 | 통과 |
| T15 | `test_d94_t15_scan_before_connect` | 통과 |
| T16 | `test_d94_t16_t17_rescan_before_comm_rq_blocks_tr` | 통과 |
| T17 | 같은 메서드 | 통과 |
| T18 | `test_d94_t18_scan_audit_records_status_and_pids` | 통과 |
| T19 | `test_d94_t19_sendorder_still_blocked_after_tr_allowed` | 통과 |
| T20 | `test_d94_t20_restart_reloads_journal_and_marker` | 통과 |

보호 파일 SHA256은 D9.3 기록과 같다.

| 파일 | bytes | sha256 |
| --- | --- | --- |
| `main.py` | 552425 | `c39ff277a94b92b9463e69754d1da78ebfb4687e2404074ffbc41403e24db008` |
| `tools/stage2c_safe_runner.py` | 57203 | `1ee6a6e83d7818b90af276438087457858b8a31d02296b41b0aea2855e34911c` |
| `order_safety.py` | 30396 | `5f4ddd88bdd6453a69dbbaba23ae5efc3888b451b252c62e145efe623202ea60` |

불일치 0. 성공 조건 중 미달 항목은 없다. 실제 TR과 D10은 이 결과로 승인하지 않는다.

## data/scalp/analysis/stage33d_universe/D9_5_CONCURRENCY_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_CONCURRENCY_AUDIT.md
File name: D9_5_CONCURRENCY_AUDIT.md

# D9.5 동시성 감사

## 한 객체 안의 잠금

`PersistentCallBudget`은 `threading.RLock`을 가진다. `record_intent`는 잠금 안에서 예산 확인과 `TR_INTENT` 기록을 한다. sequence는 그 기록 함수가 잠금을 쥔 동안 `_last_seq + 1`로 정한다. `commit_intent_and_call`은 같은 잠금을 OCX 콜백이 끝날 때까지 유지한다. 같은 종목의 미완료 intent는 `INFLIGHT_DUPLICATE`다.

예외가 나도 `finally`에서 잠금을 푼다. T12는 백업 실패 뒤 `lock_health()["balanced"]`가 참이고, 다음 intent가 poison으로 거부되는 것을 본다. 잠금 획득이 5초 안에 안 되면 `LOCK_TIMEOUT`으로 poison한다. 이 부분은 한 Budget 객체 안에서 확인된다.

T09와 T10은 한 객체를 두 스레드가 호출하고 sequence `[1, 2]`를 확인한다. 그 시험은 `max_per_second=5`다. 기본 한도 1초 1건을 두 스레드가 동시에 넘지 않는지는 그 시험이 보지 않는다. 한 객체에서는 잠금이 기록을 직렬화하므로, 둘째 스레드는 첫째 기록 뒤의 메모리 한도를 본다.

## 객체가 둘이면 한도가 유지되지 않는다

Budget은 생성할 때만 저널을 읽는다. `record_intent`는 디스크의 최신 줄을 다시 읽지 않는다. 객체마다 잠금이 따로 있다.

임시 장부에서 확인했다.

1. 같은 장부를 연 Budget 두 개, `max_per_hour=1`. 첫 객체가 `005930` intent를 기록했다. 둘째 객체도 `000660` intent를 허용했고 sequence 1을 반환했다. 저널 sequence는 `[1, 1]`이었다.
2. 수집기 두 개를 모두 만든 뒤 순서대로 `collect_stock`을 호출했다. `max_per_hour=1`이다. 첫 수집은 `OK`, Fake `CommRqData` 1회. 2초 뒤 둘째 수집도 `OK`, Fake `CommRqData` 1회. 저널 sequence는 `[1, 2, 1, 2]`였다. `ExclusiveSessionLock`은 첫 수집이 끝난 뒤 풀리므로 둘째 수집을 막지 않았다. 둘째 수집기는 시작할 때 읽은 빈 한도를 그대로 사용했다.

## 프로세스 두 개

프로세스 두 개가 같은 장부를 연 뒤, 둘 다 열린 것을 확인하고 동시에 `record_intent`를 호출했다. `max_per_hour=1`, `quiet_hold_sec=0`이다.

한 실행에서 두 프로세스 모두 종료 코드 0과 `OK 1`을 출력했다. 저널에는 두 줄이 남았고 sequence는 둘 다 1, 종목은 `005930`과 `000660`이었다. 백업 파일도 같은 두 줄이었다. 시간당 1건 한도는 지켜지지 않았다.

같은 절차의 앞선 두 실행에서는 두 프로세스 모두 `OK 1`을 출력했는데 저널에는 1줄만 남았다. 호출자는 둘 다 성공으로 보았고, 장부는 한 건만 기억했다.

다음 open은 sequence가 1로 중복되면 `LedgerCorruptError`로 멈출 수 있다. 이미 허용된 호출을 되돌리지는 못한다.

## 결론

한 스레드, 한 Budget 객체, 한 수집기만 순서대로 쓰는 경우에는 기존 한도 시험이 통과한다. 같은 장부를 두 Budget, 두 수집기, 두 프로세스가 쓰면 1초·60초·60분 한도와 sequence 연속성이 유지되지 않는다. 호출 제한의 최종 조건은 충족되지 않았다.

## data/scalp/analysis/stage33d_universe/D9_5_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_DECISION_REGISTER.md
File name: D9_5_DECISION_REGISTER.md

# D9.5 결정 장부

| 항목 | 결정 |
| --- | --- |
| 판정 | `NEEDS_FIXES` |
| 실제 OCX 시험 승인 | 하지 않음 |
| 구현 승인 | 하지 않음 |
| 실계좌 사용 승인 | 하지 않음 |
| 코드 수정 | 하지 않음 |
| 기존 D1~D9.4 보고서 | 수정하지 않음 |
| 거래대금 | `PROVISIONAL` 유지. 확정 계산, 순위, 유동성 그룹, 전략 연결 없음 |
| 보호 파일 | `main.py`, `tools/stage2c_safe_runner.py`, `order_safety.py` 해시 불일치 0 |
| 재실행 | 수집기 47건 `OK`, 전체 438건 `OK` |

## 통과로 보지 않는 이유

| ID | 근거 |
| --- | --- |
| `F-LEDGER-SHARE` | 같은 장부를 연 Budget 두 개, 수집기 두 개, 프로세스 두 개가 시간당 1건 한도를 지키지 못했다. sequence가 중복되거나 기록이 한 줄만 남았다 |
| `F-WIPE-REINSTALL` | 보호 경로와 장부를 모두 지운 뒤 확인된 재설치가 빈 장부를 만들었고, `can_issue_now`가 허용됐다. 이전 호출 이력은 없었다 |
| `F-GATEWAY-BYPASS` | `_gateway.invoke`가 `DISCONNECTED`에서 opt10081 `CommRqData`를 Fake OCX에 보냈고 저널은 그대로였다. 클로저에서 꺼낸 원본 객체는 `SendOrder` 호출을 Guard 없이 받았다 |
| `F-MODULE-OBJECT` | `KHOpenAPI.ocx` 경로를 가진 모듈 객체가 문자열에 그 이름을 드러내지 않으면 `CLEAN`이었다 |
| `F-WITNESS-PARTIAL` | 손상된 설치 스탬프와, 레지스트리에 적힌 다른 저널 경로를 open이 허용했다 |

## 유지되는 통제

- 공개 Guard 경로의 `SendOrder`, 계좌 조회, `CommTerminate` 차단
- 기본 설정에서 모의서버 구분 `"1"` 확인 전 TR 차단
- 증인이 남은 저널 삭제의 영구 차단
- 전체 삭제 뒤 일반 open의 장부 미생성
- 백업 복구 뒤 sequence와 시도 횟수 유지
- 저널 기록 실패 뒤 같은 객체의 재시도 차단
- 한 Budget 객체 안의 스레드 잠금과 같은 종목 중복 차단
- 문자열·경로 모듈 탐지, 빈 값과 접근 거부의 `UNKNOWN`
- 원본 거래대금 보존과 `PROVISIONAL` 상태

## 경고로만 남기는 항목

- `SetInputValue`는 로그인 전에도 OCX에 도달한다
- `require_mock_server=False`는 구분 `"1"`이 아니어도 `TR_ALLOWED`가 된다. 기본값은 `True`다
- 재부팅 quiet hold가 끝난 뒤 이전 부팅 호출은 60분 창에 없다
- 기본 PowerShell 스캐너와 `GetTickCount64`는 이번에도 실행하지 않았다

## data/scalp/analysis/stage33d_universe/D9_5_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_FILE_HASHES.csv
File name: D9_5_FILE_HASHES.csv

role,file,bytes,sha256
d9_5_output,D9_5_FINAL_SECURITY_AUDIT.md,7108,26e1eb0915e4a7e6c2e4df69c6475ed960df27511c5ffc4801abe5b8242d22eb
d9_5_output,D9_5_OCX_GATEWAY_REVIEW.md,3260,b43dc4cdf4f1136616606014825d25c675a9de7cb920d817b4ea9b8fffd124f5
d9_5_output,D9_5_LEDGER_RECOVERY_AUDIT.md,3174,19e91522fcc523eab6554f7dc94c6b2f7fc9f643be790e46ebb93139f370ef76
d9_5_output,D9_5_CONCURRENCY_AUDIT.md,3199,9ba42f362e2c1790fb9bb53b94bafc0c0403f8880f924ad2985498ff8bee80fd
d9_5_output,D9_5_PROCESS_DETECTION_AUDIT.md,3348,cf0064af77ec4088c9563f5c5a7f0fbf0be30572b3c20d20a69a2bafbbd94cfb
d9_5_output,D9_5_TEST_EVIDENCE.csv,4716,2d755c2b5e7a09f550b55b10ce55b8d81a465cfcb2dd192fe54b7dc076b8871d
d9_5_output,D9_5_DECISION_REGISTER.md,2512,e191702ee03664d91e1673c188f0cc9908015c21a0d5b5c9dc3bd04daa8885f8
d9_5_output,D9_5_RUN_LOG.jsonl,1647,6eb0d23bb6fc681bd1ba362e09ef23e3c55f5ca83ce67a4d1e5243d0e09da241
d9_5_source,tools/daily_collector/config.py,4916,4eafb9ccdaaf2269cc54a9db2c3da7b45c1cb9a88f84c1fe27509014c6f5b654
d9_5_source,tools/daily_collector/call_budget.py,45140,fe297e843bd621a282466074f372ca3e81eb7a2ebbb215505794c82284b042e2
d9_5_source,tools/daily_collector/daily_guard.py,17531,411e0469d47179d90f65053769665b9fe509d6dfcfa9ab60d8c677df75da215f
d9_5_source,tools/daily_collector/daily_parser.py,6803,4b05596e319568a85d30acabc5df0d936c3793127e8741b90df8f907949c8a83
d9_5_source,tools/daily_collector/daily_validator.py,7627,2672e5a37b7459ecc403448735b5fa19b5d45f48035a9a45547c4187aa2b544b
d9_5_source,tools/daily_collector/daily_storage.py,14908,37c0cf518623c0d1e87325786b911197227d024029cea16b7287f3954078befa
d9_5_source,tools/daily_collector/daily_collector.py,20011,60f5195c7ea027eceea5779722cb6a01b3fb0ce6615179b9bbdbe05550b9d77e
d9_5_source,tools/daily_collector/run_daily_collection.py,7631,9ebe9b6b3cb5b2eda1b6525bad8445798dc7a948a87d4c867f8e6cfb4e5f93a0
d9_5_source,tests/test_daily_collector.py,55460,7dabdea612ee20c81770677cfb1c3938dbea8353b101a323f6a0b170f68ebac5
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_5_FINAL_SECURITY_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_FINAL_SECURITY_AUDIT.md
File name: D9_5_FINAL_SECURITY_AUDIT.md

# D9.5 최종 보안 감사

읽기 전용이다. 코드, 기존 보고서, 원본 CSV, SQLite는 수정하지 않았다. `main.py`, OCX 초기화, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`, 로그인, KOA Studio, 실제 TR은 실행하지 않았다.

## 판정

**NEEDS_FIXES**

지원 경로의 단일 Guard 메서드와 단일 Budget 객체에서는 D9.4가 적은 차단이 동작한다. 같은 장부를 두 수집기 또는 두 프로세스가 쓰면 호출 한도가 유지되지 않는다. 보호 경로와 장부를 모두 지운 뒤 확인된 최초 설치를 다시 하면 이전 이력을 모르는 빈 장부가 생기고, 그 장부는 호출을 허용한다. `OcxGateway.invoke`는 로그인 상태와 장부 기록 없이 opt10081 `CommRqData`를 Fake OCX까지 보낸다.

이 판정은 실제 OCX 시험 승인, 구현 승인, 실계좌 사용 승인이 아니다. 위 결함이 남아 있는 동안 그 승인들도 하지 않는다.

## 다시 실행한 시험

- 수집기 Fake 시험 47건, 11.240초, `OK`.
- 16개 모듈 전체 438건, 35.923초, `OK`.
- 보호 파일 해시는 D8 기록과 같다. 불일치 0.
- D9.4 소스 해시는 D9.4 해시 파일과 같다. 이번 감사에서 코드는 바뀌지 않았다.
- 기본 PowerShell 스캐너와 `GetTickCount64`는 실행하지 않았다. 추가 확인은 Fake OCX, `FakeClock`, 임시 장부로만 했다.

시험 이름만으로 통과 처리하지 않았다. T01은 `__dict__`만 걷고 클로저는 보지 않는다. T09는 `max_per_second=5`로 올려 두 스레드가 모두 성공하게 한다. 두 프로세스 경합 시험은 기존 스위트에 없다.

## 닫혀 있는 항목

| 항목 | 확인 |
| --- | --- |
| Collector·Guard 속성의 원본 OCX | `_ocx`, `ocx`, `get_ocx`, `raw_ocx` 없음. T01·T04와 직접 확인 |
| `dynamicCall` 소스 위치 | `daily_guard.py`의 `invoke` 클로저 1곳. 그 앞에서 허용 목록을 검사 |
| Guard 공개 경로의 `SendOrder`, 계좌 조회, `CommTerminate` | `dynamic_call`과 `invoke` 모두 차단. Fake 호출 목록에 없음 |
| 모의 확인 전 TR | `comm_rq_opt10081`은 `TR_ALLOWED` 전 거부. 구분 `"0"`은 `BLOCKED` |
| 증인이 남은 저널 삭제 | open은 `LedgerMissingBlocked`, 재설치는 `AlreadyInitialized`, 영구 차단 파일 생성 |
| 전체 삭제 뒤 일반 open | `LedgerNotInitialized`. 저널을 만들지 않음 |
| 백업 복구 | sequence 1 유지, 종목 시도 횟수 1 유지 |
| 저널 fsync 실패 | `JOURNAL_WRITE_FAILED`로 poison, 다음 intent 거부 |
| 문자열·경로·DLL 경로 모듈 | `OTHER_OCX` |
| `None`, 빈 목록, 빈 문자열, 접근 거부 | `UNKNOWN` |
| 자신의 PID | 자기 프로세스의 `KHOpenAPI.ocx`만 있으면 다른 PID 검사 후 `CLEAN` |
| 거래대금 | `trading_value_raw` 보존, `trading_value_assumed_krw` 파생, 상태 `PROVISIONAL`. 순위·유동성 그룹 코드 없음 |

## 수정이 필요한 결함

### 1. 같은 장부를 공유하면 호출 한도가 깨진다

`PersistentCallBudget`은 생성 때 저널을 메모리에 올린 뒤, intent 기록 전에 디스크를 다시 읽지 않는다. 잠금은 그 객체 안의 `threading.RLock`뿐이다. `ExclusiveSessionLock`은 `collect_stock`이 겹치는 동안만 막는다. 잠금을 잡은 뒤에도 Budget을 다시 읽지 않는다.

확인한 결과:

- 같은 장부를 연 Budget 두 개. 첫 객체가 1건을 기록한 뒤, 시간당 한도 1인 둘째 객체도 기록을 허용했다. 저널 sequence는 `[1, 1]`이다.
- 수집기 두 개를 먼저 만든 뒤 순서대로 `collect_stock`을 호출했다. `max_per_hour=1`인데 둘 다 `OK`이고, Fake `CommRqData`가 각각 1회 나갔다. 저널 sequence는 `[1, 2, 1, 2]`이다.
- 프로세스 두 개가 같은 빈 장부를 연 뒤 동시에 `record_intent`를 호출했다. `max_per_hour=1`인데 둘 다 `OK`이고 둘 다 sequence 1을 반환했다. 한 실행의 저널에는 `005930`과 `000660`이 모두 `seq: 1`로 남았다. 다른 실행에서는 두 호출이 모두 성공했는데 저널에는 1줄만 남았다.

다음 open은 sequence 불일치로 멈출 수 있다. 그 전에 한도를 넘긴 호출은 이미 허용된 상태다.

### 2. 이력을 모르는 전체 삭제 뒤 새 장부가 호출을 허용한다

보호 경로와 로컬 장부를 모두 지우면 이전 호출은 복구되지 않는다. 일반 open은 막힌다. 그 다음 `initialize_install(confirmed=True)`는 성공했고, 새 장부의 `last_seq`는 0이며, `can_issue_now`는 `True OK`였다. 이전 `req-old`는 저널에 없다.

이전 호출 수를 모르는 상태에서 새 장부를 만들고 호출을 허용하면 안 된다. 전체 삭제는 복구 불가능한 한계로 남겨야 하고, 그 상태의 새 장부로 TR을 허용해서는 안 된다.

### 3. Gateway 직접 호출이 Guard 상태와 장부를 건너뛴다

`DailyBarGuard._gateway.invoke`는 허용 목록만 본다. 상태가 `DISCONNECTED`인 채로 opt10081 `CommRqData`를 호출하자 Fake OCX에 1회 도달했고, 저널 줄 수는 0이었다. `SendOrder`, `GetLoginInfo("ACCNO")`, `CommTerminate`는 이 경로에서도 차단됐다.

`invoke`와 `bind_signal`의 클로저는 원본 Fake OCX를 갖고 있다. 클로저에서 꺼낸 객체에 `dynamicCall("SendOrder")`를 하면 Guard를 지나지 않고 원본에 도달한다. 속성 이름을 숨긴 것과 별개로, 같은 프로세스에서 원본 호출이 가능하다.

### 4. 모듈 객체와 보호 기록 일부

모듈 값이 `filename`에 `KHOpenAPI.ocx`를 가진 객체이고 문자열 표현에 `khopenapi`가 없으면 판정은 `CLEAN`이었다. 검사하지 못한 형태를 `CLEAN`으로 둔 경로다.

`witness_b/install_stamp.json` 내용을 `{damaged`로 바꿔도 open이 허용됐다. 레지스트리의 `journal_dir`을 다른 경로로 바꿔도 open이 허용됐다. 스탬프는 존재 여부만 보고, 레지스트리의 저널 경로는 현재 장부와 대조하지 않는다.

## 남아 있는 경고

- `SetInputValue`는 상태가 `DISCONNECTED`여도 Fake OCX에 도달한다. TR은 아니다.
- `require_mock_server=False`이면 구분 `"0"`에서도 `TR_ALLOWED`가 된다. 기본값은 `True`이고 CLI는 이 값을 끄지 않는다.
- 재부팅 뒤 quiet hold가 끝나면 이전 부팅 호출은 60분 창에 들어가지 않는다. 시도 횟수는 남고, 시간창 카운트는 0이며, 다른 종목 `can_issue_now`는 `True`였다.
- 프로세스 재시작과 벽시계만 앞으로 옮긴 경우는 기존 시험이 저널 유지를 본다. 이번에도 그 시험은 통과했다.

## 거래대금

`test_01`은 raw 문자열 `870,000,000,000`을 보존하고 상태를 `PROVISIONAL`로 둔다. 재계산은 assumed 값만 바꾸고 raw는 그대로다. `recalculate_assumed_krw`는 상태가 `PROVISIONAL`로 시작할 때만 동작하고 raw 열을 갱신하지 않는다. 확정 거래대금, 순위, 유동성 그룹, 전략 연결은 하지 않았다.

## data/scalp/analysis/stage33d_universe/D9_5_LEDGER_RECOVERY_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_LEDGER_RECOVERY_AUDIT.md
File name: D9_5_LEDGER_RECOVERY_AUDIT.md

# D9.5 장부 복구 감사

임시 디렉터리의 Fake 장부만 사용했다. 프로젝트의 실제 `data/daily_bars`는 열거나 수정하지 않았다.

## 경로

호출 저널은 저장소의 `rate_ledger`에 있다. 설치 레지스트리, 마커, 초기화 이력, 복구 이력, 영구 차단은 `witness_a`에 있다. 설치 스탬프와 저널 백업은 `witness_b`에 있다. 두 위치는 코드에서 겹치면 `InstallUnverifiedBlocked`다.

## 확인된 차단

| 상황 | 결과 |
| --- | --- |
| 증인이 있는데 저널만 삭제 | open은 `LedgerMissingBlocked`. 영구 차단 파일 생성. 재설치는 `AlreadyInitialized` |
| 마커 삭제 | 기존 T06, open 거부 |
| 레지스트리 내용 손상 | 기존 T07, `LedgerCorruptError` |
| 보호 경로와 저널이 모두 없는 일반 open | `LedgerNotInitialized`. 저널 파일을 만들지 않음 |
| 증인이 남은 상태에서 `initialize_install(confirmed=True)` | `AlreadyInitialized` |
| 백업 복구 | 반환 sequence 1. 다시 연 장부의 종목 시도 횟수 1, `last_seq` 1 |
| 저널 fsync 실패 | `JOURNAL_WRITE_FAILED`. 같은 객체의 다음 intent는 `BudgetPoisonedError` |

복구 이력과 초기화 이력은 다른 파일이다. 일반 실행 옵션으로 저널을 비우는 API는 없다.

## 전체 삭제

관리자가 보호 경로와 로컬 장부를 모두 지우면 이전 호출은 복구되지 않는다. 이 감사도 그 기록을 되살릴 수 있다고 보지 않는다.

그 직후 일반 open은 `LedgerNotInitialized`였고 저널은 생기지 않았다. 같은 빈 경로에서 `initialize_install(confirmed=True, quiet_hold_sec=0)`을 실행하자 새 장부가 만들어졌다. 다시 연 Budget의 `last_seq`는 0이었고, 삭제 전에 기록한 `req-old`는 없었다. `can_issue_now("005930", "20261218")`는 `True OK`였다.

이전 호출 수를 모르는 상태다. 새 장부가 만들어졌고, 그 장부는 호출을 허용한다. 이번 감사 기준에서는 이 경로를 허용하면 안 된다.

## 보호 기록의 빈틈

스탬프 파일을 `{damaged`로 바꿔도 open이 허용됐다. `_load`는 스탬프의 존재만 보고 JSON을 읽지 않는다.

레지스트리의 `journal_dir`을 다른 경로로 바꿔도 open이 허용됐다. 레지스트리는 읽지만, 적힌 저널 경로가 지금 연 장부와 같은지는 보지 않는다.

헤더 기록 실패와 저널 손상은 기존 시험이 다음 호출을 막는다. 저널 fsync 실패도 이번 확인에서 같은 객체의 재시도를 막았다. 새 프로세스가 그 장부를 다시 열면, 디스크에 남은 줄만 보고 메모리 poison은 이어지지 않는다. 실패한 줄이 디스크에 없으면 한도 계산은 이전 줄만 본다.

## 결론

증인이 하나라도 남은 삭제와, 백업이 남아 있는 복구는 동작한다. 전체 삭제 뒤의 일반 실행도 장부를 만들지 않는다. 확인된 재설치가 이력을 모르는 빈 장부를 만들고 호출을 허용하는 점, 스탬프 손상과 저널 경로 불일치를 열어도 되는 점은 수정이 필요하다.

## data/scalp/analysis/stage33d_universe/D9_5_OCX_GATEWAY_REVIEW.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_OCX_GATEWAY_REVIEW.md
File name: D9_5_OCX_GATEWAY_REVIEW.md

# D9.5 OCX Gateway 검토

문자열 검색만 하지 않고, Fake OCX를 넘긴 뒤 객체 참조와 실제 호출 목록을 확인했다. 실제 OCX는 만들지 않았다.

## 소유

`DailyBarCollector` 생성자는 `ocx`를 필드에 넣지 않는다. `DailyBarGuard`도 위젯을 필드에 넣지 않고 `OcxGateway`만 둔다. Guard에 `_ocx` 속성은 없다. `dir(collector)`와 `dir(guard)`에 `get_ocx`, `raw_ocx`, `ocx`, `_ocx`는 없다.

`OcxGateway.__dict__`의 키는 `invoke`와 `bind_signal`이다. 두 함수의 클로저는 모두 `FakeKiwoomOCX` 인스턴스를 갖고 있다. 클로저에서 꺼낸 객체에 `dynamicCall("SendOrder(QString)")`를 호출하자 그 호출이 원본 객체의 호출 목록에 남았다. Fake OCX는 `SendOrder`를 구현하지 않아 `AssertionError`를 냈지만, 호출은 Guard 허용 목록을 지나지 않았다.

따라서 원본 객체의 소유자는 속성으로는 Gateway 한 곳이 맞다. 같은 프로세스에서 클로저를 열면 원본에 다시 닿는다. 위젯을 만든 호출자도 자신이 넘긴 객체를 계속 갖고 있다.

## 호출 경로

소스에서 `dynamicCall`을 부르는 곳은 `invoke` 클로저 한 곳이다. 호출 전에 `_enforce_allow_list`가 실행된다.

Guard의 공개 메서드는 이 관문을 지난다.

- `connect`는 사용자 확인과 `BEFORE_CONNECT` 검사 뒤 `CommConnect`를 호출한다.
- `comm_rq_opt10081`은 `TR_ALLOWED`와 입력값 검사 뒤 Budget의 `commit_intent_and_call`로 들어간다.
- `GetLoginInfo`는 `GetServerGubun`만 허용한다.
- 종료는 `ShutdownManager`가 상태만 닫고 `CommTerminate`를 호출하지 않는다.

이 공개 경로에서 `SendOrder`, 계좌 조회, `CommTerminate`, `opw00018`은 기존 시험과 D9.2 로그인 시험이 Fake 호출 목록으로 막는다.

## 우회

`invoke`는 로그인 상태, 모의서버 확인, 프로세스 재검사, 장부 기록을 보지 않는다. 감사에서 상태가 `DISCONNECTED`인 Guard의 `_gateway.invoke`로 opt10081 `CommRqData`를 호출했다. 반환은 성공했고 Fake 호출은 1회였으며, 그 사이 저널 줄은 늘지 않았다.

같은 `invoke`에서 `SendOrder`, `GetLoginInfo("ACCNO")`, `CommTerminate`는 `DailyGuardViolation`으로 막혔다. 주문과 종료의 허용 목록은 유지된다. TR의 상태 머신과 기록 선행은 공개 메서드에만 있다.

`SetInputValue`는 `DISCONNECTED`에서도 Fake OCX에 도달했다.

## 모의서버

기본값 `require_mock_server=True`에서는 구분 `"1"`이 아니면 `confirm_mock_server`가 `BLOCKED`가 되고, 이후 `comm_rq_opt10081`은 거부된다. `require_mock_server=False`로 Guard를 만들면 구분 `"0"`에서도 `arm_mock_session` 뒤 상태가 `TR_ALLOWED`가 됐다. CLI는 이 값을 바꾸지 않는다.

## 결론

Collector가 원본을 속성으로 들고 `SendOrder`를 직접 보내던 D9.3 구조는 바뀌었다. 공개 Guard 경로의 주문·계좌·종료 차단과 모의 확인 전 TR 차단은 기본값에서 유지된다. Gateway 직접 호출과 클로저 추출은 Guard의 TR 조건과 장부를 건너뛴다. 이 우회가 남아 있어 Gateway 항목은 통과로 보지 않는다.

## data/scalp/analysis/stage33d_universe/D9_5_PROCESS_DETECTION_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_PROCESS_DETECTION_AUDIT.md
File name: D9_5_PROCESS_DETECTION_AUDIT.md

# D9.5 프로세스 검사 감사

기본 `default_process_scanner`는 실행하지 않았다. PowerShell로 실제 프로세스 모듈을 열지 않았다. 판정 함수에 합성 행을 넣고, Guard와 수집기에는 Fake 스캐너를 주입했다.

## 형태별 결과

다른 PID `python.exe`에 아래 모듈 값을 넣었다. 자신의 PID는 1, 대상 PID는 77이다.

| 모듈 값 | 결과 |
| --- | --- |
| 문자열 `KHOpenAPI.ocx` | `OTHER_OCX` |
| 딕셔너리 경로 `C:\OpenAPI\KHOpenAPI.ocx` | `OTHER_OCX` |
| 목록 안의 DLL 경로 `C:\OpenAPI\khopenapi.ocx` | `OTHER_OCX` |
| `None` | `UNKNOWN` |
| 빈 목록 | `UNKNOWN` |
| 빈 문자열 | `UNKNOWN` |
| `inspect_error`가 접근 거부 | `UNKNOWN` |
| `filename`은 `KHOpenAPI.ocx`이고 `str()`은 `<module object>`인 객체 | `CLEAN` |

마지막 행이 결함이다. `_normalize_modules`는 문자열도 딕셔너리도 아닌 항목을 `str(item)`으로 바꾼다. 그 문자열에 `khopenapi`가 없으면 검사를 마친 것으로 보고, 다른 근거가 없으면 `CLEAN_BASIS`를 붙인다. 모듈 객체를 읽지 못한 경우를 `UNKNOWN`으로 두지 않는다.

자신의 PID 77이 아니라 1이고, 자기 행에만 `KHOpenAPI.ocx`가 있으며 다른 행은 `notepad.exe`이면 결과는 `CLEAN`이었다. 검사한 PID 목록은 `[2]`이고 제외한 PID는 1이다. 자신의 PID만 제외하는 규칙은 이 합성 행에서 지켜졌다.

## 실패를 CLEAN으로 바꾸는 경로

`inspect_error`, 모듈 `None`, 빈 목록, 스캐너 예외는 `UNKNOWN`이다. `ensure_exclusive_environment`는 `CLEAN`이 아니거나 `CLEAN_BASIS:`가 없으면 실행을 막는다. 예외를 잡아 `CLEAN`을 반환하는 분기는 `classify_process_snapshot`과 `ensure_exclusive_environment`에 없다.

모듈 객체를 문자열로만 보고 `CLEAN`을 주는 분기는 있다. 검사 실패를 명시적으로 `CLEAN`으로 바꾸지는 않지만, 읽지 못한 모듈 표현을 검사 완료로 처리한다.

## 검사 시점

코드상 위치는 다음과 같다.

- `connect`는 `CommConnect` 전에 `BEFORE_CONNECT`를 검사한다. T15는 주입한 `UNKNOWN`에서 `CommConnect`가 Fake 호출 목록에 없음을 본다.
- `comm_rq_opt10081`은 장부 잠금 안의 콜백에서 `BEFORE_COMM_RQ`를 검사한 뒤에만 `CommRqData`를 호출한다. T16·T17은 연결 때는 `CLEAN`, 직전 검사는 `UNKNOWN`으로 바꾸고 `CommRqData`가 없음을 본다.
- `collect_stock`은 진입과 루프에서 `COLLECT`를 검사한다.
- CLI dry-run은 장부를 열기 전에 `DRY_RUN`을 검사한다. 이번 감사는 dry-run을 실행하지 않았다. 그 경로는 기본 스캐너를 부르기 때문이다.

T18은 감사 로그에 `BEFORE_CONNECT`, `CLEAN`, PID가 남는 것을 본다. 로그 경로는 보호 경로의 `scan_audit.jsonl`이다.

`UNKNOWN` 스캐너를 수집 시작 전에 바꿔 넣은 기존 시험은 `ProcessExclusionError`이고 Fake `CommRqData`는 없다.

## 결론

문자열, 경로, 빈 값, `None`, 접근 거부는 요구한 방향으로 판정된다. 연결 전 검사와 `CommRqData` 직전 검사는 코드와 Fake 시험에 있다. 모듈 객체를 읽지 않고 `CLEAN`을 주는 경로가 남아 있어 프로세스 검사 항목은 통과로 보지 않는다.

## data/scalp/analysis/stage33d_universe/D9_5_RUN_LOG.jsonl

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_RUN_LOG.jsonl
File name: D9_5_RUN_LOG.jsonl

{"event":"scope","mode":"read_only_audit","code_modified":false,"real_ocx":false}
{"event":"collector_unittest","command":"C:\\Python39-32\\python.exe -X utf8 -m unittest tests.test_daily_collector","tests":47,"elapsed_sec":11.240,"result":"OK"}
{"event":"full_regression","tests":438,"elapsed_sec":35.923,"result":"OK"}
{"event":"protected_hash_check","mismatch":0,"files":["main.py","tools/stage2c_safe_runner.py","order_safety.py"]}
{"event":"prior_reports","d9_4_hashes_unchanged":true}
{"event":"probe","name":"gateway_closure","closure_holds_raw":true,"sendorder_reached_raw":true}
{"event":"probe","name":"gateway_invoke_commrq","state":"DISCONNECTED","commrq_calls":1,"journal_lines":0}
{"event":"probe","name":"module_object","status":"CLEAN"}
{"event":"probe","name":"damaged_stamp","open":"ALLOWED"}
{"event":"probe","name":"full_wipe_reinstall","open":"LedgerNotInitialized","reinstall":"CREATED","can_issue":true,"last_seq":0}
{"event":"probe","name":"two_collectors","max_per_hour":1,"status_a":"OK","status_b":"OK","commrq_a":1,"commrq_b":1,"journal_seqs":[1,2,1,2]}
{"event":"probe","name":"two_processes","max_per_hour":1,"proc1":"OK 1","proc2":"OK 1","observed_journal_seqs":[1,1]}
{"event":"probe","name":"journal_fsync_failure","poison":"JOURNAL_WRITE_FAILED","retry":"BLOCKED"}
{"event":"not_executed","items":["default_process_scanner","GetTickCount64","SystemClock","CLI dry-run","QAxWidget","CommConnect","CommRqData","CommTerminate","SendOrder","Kiwoom login","KOA Studio"]}
{"event":"decision","verdict":"NEEDS_FIXES","real_tr_approved":false,"implementation_approved":false,"live_account_approved":false}

## data/scalp/analysis/stage33d_universe/D9_5_TEST_EVIDENCE.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_5_TEST_EVIDENCE.csv
File name: D9_5_TEST_EVIDENCE.csv

test,uses_real_budget,uses_real_guard,checks_fake_calls,what_the_assertion_actually_checks,gap
test_01_normal_response_and_trading_value_parsing,yes,yes,yes,raw trading value preserved and status PROVISIONAL; recalculation changes assumed value only,Does not exercise rate limits or OCX isolation.
test_14_guard_blocks_sendorder_disallowed_tr_account_and_commterminate,yes,yes,yes,dynamic_call rejects SendOrder CommTerminate SetRealReg ACCNO USER_ID and opw00018; those names never reach Fake OCX,Guard constructed without a process scanner. Does not call gateway.invoke directly.
test_d92_login_state_machine_blocks_until_mock_confirmed,yes,yes,yes,CommConnect absent before confirm; CommRqData absent before TR_ALLOWED; gubun 0 blocks; mock path reaches CommRqData; SendOrder still blocked,Uses arm_mock_session. Does not try require_mock_server=False.
test_d92_header_failure_poisons_and_blocks_next_tr,yes,yes,yes,header OSError poisons budget; second comm_rq raises BudgetPoisonedError; CommRqData count stays 0; hour count stays 1,Covers header failure not journal fsync failure.
test_d92_restart_and_monotonic_recovery_ignore_wall_jump,yes,no,no,reopened budget still counts the prior intent after wall clock +3600s and refuses HOUR_LIMIT,Does not construct SystemClock.
test_d92_reboot_starts_quiet_hold_without_deleting_history,yes,no,no,after boot id change attempts stay 1 hour count becomes 0 and quiet hold blocks the next intent,Does not check the hour window after the hold expires.
test_d94_t01_collector_does_not_store_raw_ocx,yes,yes,no,walks __dict__ and finds no raw Fake OCX; collector has no _ocx or ocx,Does not inspect invoke or bind_signal closures. Audit probe found the Fake OCX in both closures.
test_d94_t02_dynamiccall_only_inside_gateway,no,no,no,AST count of dynamicCall is 0 in daily_collector.py and 1 in daily_guard.py,Does not prove invoke enforces login state or the journal.
test_d94_t03_external_dynamiccall_blocked,yes,yes,yes,dynamic_call SendOrder and gateway.invoke CommTerminate raise; neither name reaches Fake OCX,Does not call gateway.invoke with opt10081 CommRqData.
test_d94_t04_no_ocx_accessor,yes,yes,no,dir() of collector and guard has no get_ocx raw_ocx ocx _ocx,Closure access is outside dir().
test_d94_t05_deleted_journal_stays_blocked,yes,no,no,missing journal raises LedgerMissingBlocked and reinstall raises AlreadyInitialized,Does not delete the protected witnesses.
test_d94_t08_backup_restore_keeps_sequence,yes,no,no,corrupt journal blocks open; restore returns seq 2; next intent is seq 3; recovery history contains RESTORE_BACKUP,Does not assert attempts_for_stock after restore. Audit probe saw attempts remain 1.
test_d94_t09_t10_concurrent_intents_have_unique_sequences,yes,no,no,two threads on one budget object record seq 1 and 2 with no errors,Raises max_per_second to 5. Does not open a second budget object or a second process.
test_d94_t11_same_stock_concurrent_request_blocked,yes,no,no,two threads on one budget object: one success and one INFLIGHT_DUPLICATE,Same object only.
test_d94_t12_lock_exception_is_fail_closed,yes,no,no,backup OSError poisons budget; lock_health balanced; next intent raises BudgetPoisonedError,Does not simulate LOCK_TIMEOUT.
test_d94_t13_t14_string_and_path_modules_detect_ocx,no,no,no,string module KHOpenAPI.ocx and dict path module return OTHER_OCX,Does not pass a module object whose str() hides the path.
test_d94_t15_scan_before_connect,yes,yes,yes,UNKNOWN scanner makes connect raise before CommConnect,Scanner is injected.
test_d94_t16_t17_rescan_before_comm_rq_blocks_tr,yes,yes,yes,second scan UNKNOWN raises and CommRqData is absent,Does not use the live scanner.
test_d94_t19_sendorder_still_blocked_after_tr_allowed,yes,yes,yes,after arm_mock_session SendOrder raises and is absent from Fake calls,Public dynamic_call path only.
audit_probe_two_collectors_hour_cap,yes,yes,yes,two collectors opened first then collect_stock with max_per_hour=1; both OK; each Fake OCX received one CommRqData; journal seq [1 2 1 2],Not part of the committed suite.
audit_probe_two_processes,yes,no,no,two processes both returned seq 1 under max_per_hour=1; one run left two journal lines both seq 1,Not part of the committed suite. Earlier runs left one line while both processes reported success.
audit_probe_full_wipe_reinstall,yes,no,no,after deleting ledger and witnesses normal open raises LedgerNotInitialized; confirmed reinstall creates last_seq 0 and can_issue_now is true,Not part of the committed suite.
audit_probe_gateway_invoke,yes,yes,yes,DISCONNECTED guard gateway.invoke sent opt10081 CommRqData to Fake OCX and journal line count stayed 0,Not part of the committed suite.

## data/scalp/analysis/stage33d_universe/D9_6_CROSS_PROCESS_LOCK_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_CROSS_PROCESS_LOCK_REPORT.md
File name: D9_6_CROSS_PROCESS_LOCK_REPORT.md

# D9.6 프로세스 간 장부 잠금

## 잠금

`tools/daily_collector/ledger_lock.py`가 Windows named mutex를 만든다. 이름은 정규화한 장부 디렉터리의 SHA256 앞 32자다. 같은 장부를 여는 프로세스는 같은 mutex를 기다린다. 잠금 파일 경로는 장부 디렉터리의 `cross_process.lock`으로 고정했다.

Budget 객체의 `threading.RLock`은 유지한다. 기록 경로는 스레드 잠금을 잡은 뒤 mutex를 잡는다. mutex를 얻지 못하면 `LOCK_TIMEOUT`으로 막고 호출을 허용하지 않는다.

잠금을 가진 프로세스가 죽으면 Windows가 mutex를 abandoned 상태로 넘긴다. 다음 프로세스는 잠금을 얻고 저널을 다시 읽는다. 저널이 깨져 있으면 호출하지 않는다.

## 예약 구간

`record_intent`와 `commit_intent_and_call`은 잠금 안에서 다음을 수행한다.

1. 최신 저널 다시 읽기
2. sequence와 줄 해시 검증
3. 1초, 60초, 60분 호출량 확인
4. 같은 종목의 미완료 요청 확인
5. `TR_INTENT` 기록과 fsync
6. sequence 증가

생성 때 읽어 둔 메모리 한도만으로 승인하지 않는다. `can_issue_now`도 같은 잠금 안에서 저널을 다시 읽는다.

## 다중 프로세스 시험

`max_per_hour=1`에서 프로세스 두 개가 같은 장부에 동시에 접근했다. OCX는 각 프로세스의 Fake 객체다.

- 성공 1, `HOUR_LIMIT` 거부 1
- Fake `CommRqData` 합계 1
- 저널 `TR_INTENT` 1건
- sequence 중복 0
- 다시 연 장부의 sequence가 저널과 일치

같은 종목을 두 프로세스가 요청하면 성공은 1건이고 `CommRqData`도 1건이다.

잠금 보유 프로세스를 강제 종료한 뒤 다른 프로세스가 mutex를 얻었고, 저널은 그대로 열렸다.

## data/scalp/analysis/stage33d_universe/D9_6_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_DECISION_REGISTER.md
File name: D9_6_DECISION_REGISTER.md

# D9.6 결정 장부

| 항목 | 결정 |
| --- | --- |
| 판정 | `REQUESTED_FIXES_CLOSED` |
| 실제 TR 시험 | 승인하지 않음 |
| 구현 승인 | 하지 않음 |
| D10 승인 | 하지 않음 |
| 실계좌 | 사용하지 않음 |
| 거래대금 | `PROVISIONAL` 유지 |
| 기존 보고서 | D1~D9.5 수정하지 않음 |
| 보호 파일 해시 | 불일치 0 |
| 회귀 | 458건 `OK` |

## 닫은 항목

- 두 프로세스가 같은 장부를 쓸 때 시간당 1건 한도와 sequence 중복 방지
- 스탬프 손상과 Registry 장부 경로 조작의 BLOCKED
- 설치 흔적 삭제 뒤 `initialize_install`의 재초기화 차단
- Gateway 직접 `CommRqData`의 상태 검사와 거부
- Collector·Guard·Gateway 공개 참조와 클로저에서 원본 OCX 미노출
- 모듈 객체와 `pathlib` 경로의 KHOpenAPI 탐지

## 승인하지 않는 이유

- 실제 OCX와 모의서버 응답은 아직 시험하지 않았다.
- Registry, 보호 경로, 백업을 모두 지우면 과거 호출을 복구할 수 없다.
- 새 PC와 전체 삭제 상태는 프로그램이 구분하지 못한다. 자동 신규 설치는 하지 않는다.

## data/scalp/analysis/stage33d_universe/D9_6_FILE_HASHES.csv

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_FILE_HASHES.csv
File name: D9_6_FILE_HASHES.csv

role,file,bytes,sha256
d9_6_output,D9_6_FIX_REPORT.md,2791,f0148cbab662b0e70005e3b06f931f08d4754b834e059a0ea51c71013e354e43
d9_6_output,D9_6_CROSS_PROCESS_LOCK_REPORT.md,1810,a561906b92a3e0ea06e7201bf8dcabf75f7626e02cf79c7384c675c20ce82611
d9_6_output,D9_6_INSTALL_STATE_INTEGRITY.md,2132,da03cfe51e99fec6c0fdcc5c07c902e1d1b0f84d4cba6e45ec12ea7d02b8c013
d9_6_output,D9_6_GATEWAY_STATE_AUDIT.md,1557,5ef2b8a8bc0911776e20224740158b2bb3e6b4dc84d7412b909a74bac8a45b1e
d9_6_output,D9_6_OCX_ISOLATION_REPORT.md,1274,2a0dc732287fe6f2825832d1043cbdd2c05e40f0d87523865aed91db177351d1
d9_6_output,D9_6_PROCESS_DETECTION_REPORT.md,1270,51809a0e0f27da8c533efa9f47a6277386d62c5f6a1b011515e57fa44002f90a
d9_6_output,D9_6_SECURITY_TEST_RESULTS.md,2819,73b88aa76acca641055c50b0446df8353f4b2b2a95d4d98d9c1504921af156f6
d9_6_output,D9_6_DECISION_REGISTER.md,1177,05827be84523448a0bad7ff3cbc63111dead3f97d8a4b55a8490cad081ea0dd6
d9_6_output,D9_6_RUN_LOG.jsonl,709,8b4d483d60b93a45cbf98db919be6e29e9e2bbd647b8d8fa0a5e950c014396ee
d9_6_source,tools/daily_collector/config.py,5129,30c654412a0e17cc90489cd4be2eabce307d29a45010fb73ce6d336954ee93ac
d9_6_source,tools/daily_collector/call_budget.py,53776,cfe20caa624c6e2179115ecc19017fa54ef6f691a82593afbbb20cbcab5e05d4
d9_6_source,tools/daily_collector/daily_guard.py,18388,2a37f78f975a499c80be154df67322972297c57b39b6d59e219925969ef34610
d9_6_source,tools/daily_collector/daily_collector.py,20253,10864a40cf4b1ef8de79b1b0a2c1140bc1615a7e2722884d646cda3d3219e6ae
d9_6_source,tools/daily_collector/ledger_lock.py,3368,434d0ab4972d2af6436883d068933c8dae47081439d680f581b2f2196666a171
d9_6_source,tools/daily_collector/run_daily_collection.py,7786,b79c3960b52a89d7844e9825e5f42f17d6c54903c4219a8670a6e767694ff74b
d9_6_source,tests/test_daily_collector.py,77580,b34baefc754098734c82a1c3f749971367b7213ca5061c1c1915332c92e01600
prior_check,D8 protected snapshots (main.py stage2c order_safety),3,mismatch=0

## data/scalp/analysis/stage33d_universe/D9_6_FIX_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_FIX_REPORT.md
File name: D9_6_FIX_REPORT.md

# D9.6 수정 보고

판정: `REQUESTED_FIXES_CLOSED`

실제 TR 시험, 구현 승인, D10 승인은 하지 않는다.

수정 범위는 `tools/daily_collector/`와 `tests/test_daily_collector.py`다. `main.py`, TradingEngine, `order_safety.py`, `tools/stage2c_safe_runner.py`, Stage2C Guard, Stage2D COLLECT_ONLY, 실시간 Collector, D1~D9.5 보고서는 수정하지 않았다.

거래대금 필드 `trading_value_raw`, `trading_value_assumed_krw`, `trading_value_unit_status`는 유지했다. 단위 상태는 `PROVISIONAL`이다. 순위, 확정 20일 평균, 유동성 그룹은 만들지 않았다.

## 수정

| 결함 | 조치 |
| --- | --- |
| 프로세스 간 장부 경쟁 | 장부 경로로 이름을 정한 Windows named mutex와 스레드 잠금을 함께 쓴다. 잠금 안에서 저널을 다시 읽고 sequence와 한도를 검사한 뒤 `TR_INTENT`를 fsync한다 |
| 전체 삭제 후 빈 장부 재설치 | `initialize_install`은 흔적이 남아 있어도, 흔적이 모두 없어도 새 장부를 만들지 않는다. 최초 설치는 `provision_first_install`만 수행한다 |
| 설치 기록 | Windows Registry의 설치 ID·장부 경로, 스탬프 무결성, 마커를 대조한다. 불일치는 BLOCKED |
| Gateway 직접 호출 | `invoke("CommRqData")`는 상태를 검사한 뒤에도 거부한다. 실제 호출은 예산 예약과 fsync 뒤의 `issue_opt10081`만 수행한다 |
| 원본 OCX | Collector와 Guard는 위젯을 받지 않는다. Gateway는 토큰만 가진다. 공개 객체와 클로저에서 원본을 찾지 못했다 |
| 모듈 객체 | `filename`, `path`, `name`, `module_name`, `module_path`, `pathlib.Path`를 대소문자 없이 검사한다. 구조를 모르면 `UNKNOWN` |

## 검증

- 수집기 시험 67건 `OK`. 기존 47건과 D9.6 20건.
- 전체 회귀 458건, 37.743초, `OK`. 기존 438건에 D9.6 20건이 더해진 수다.
- 보호 파일 해시 불일치 0.
- 다중 프로세스 시험은 `C:\Python39-32\python.exe`로 실제 OS 프로세스를 띄웠고, OCX는 Fake만 사용했다.
- 실제 OCX, 로그인, `CommConnect`, `CommRqData`, `CommTerminate`, `SendOrder`는 실행하지 않았다.

## 남는 한계

관리자가 Registry, 보호 경로, 백업을 모두 지우면 과거 호출은 복구되지 않는다. 그 상태는 새 PC와 구분되지 않는다. `initialize_install`은 그 상태를 신규 설치로 보지 않고 BLOCKED 처리한다. 운영자가 새 PC라고 확인한 `provision_first_install`만 빈 장부를 만들 수 있다. 이 확인이 전체 삭제와 새 PC를 증명하지는 못한다.

위젯을 만든 호출자는 자신이 만든 객체를 계속 가진다. Collector와 Gateway의 공개 참조로는 그 객체를 돌려주지 않는다.

## data/scalp/analysis/stage33d_universe/D9_6_GATEWAY_STATE_AUDIT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_GATEWAY_STATE_AUDIT.md
File name: D9_6_GATEWAY_STATE_AUDIT.md

# D9.6 Gateway 상태 검증

Gateway가 호출 조건을 직접 검사한다. 호출자가 미리 검사했다고 해서 통과시키지 않는다.

## 상태

- `CommConnect`는 `USER_CONFIRMED_MOCK`에서만 허용한다. 연결 전에 프로세스 검사를 한다.
- 로그인 성공은 `OnEventConnect`의 오류 코드 0과 `GetConnectState()==1`을 모두 요구한다.
- `GetServerGubun`이 정확히 `"1"`이어야 `MOCK_SERVER_CONFIRMED`가 된다. `"1"`이 아니면 `BLOCKED`다.
- TR은 `TR_ALLOWED`이고 로그인 이벤트와 모의서버 확인이 있을 때만 진행한다.

## CommRqData

`invoke("CommRqData")`는 상태를 검사한 뒤에도 거부한다. 직접 호출은 예산을 예약하지 않았기 때문이다.

실제 호출은 `issue_opt10081`만 한다. 이 함수는 다음을 확인한다.

- 로그인 성공, 모의서버 확인, `TR_ALLOWED`
- TR 코드 `opt10081`
- 종목 allowlist와 입력값
- `CommRqData` 직전 프로세스 검사
- Budget 잠금 안의 호출 예약과 `TR_INTENT` fsync

로그인 상태가 아니면 저널에 intent를 쓰지 않고 OCX도 호출하지 않는다.

## 시험

| 시험 | 결과 |
| --- | --- |
| T11 로그인 전 Gateway `CommRqData` | 거부. Fake 호출 없음. 저널 비어 있음 |
| T12 로그인 성공 전 TR | 거부. `CommRqData` 없음 |
| T13 서버 구분 확인 전 TR | 거부. `CommRqData` 없음 |
| T14 구분 `"0"` | `BLOCKED`. TR 없음 |
| T15 `TR_ALLOWED` 뒤에도 직접 `invoke` | 거부. `CommRqData` 없음 |

## data/scalp/analysis/stage33d_universe/D9_6_INSTALL_STATE_INTEGRITY.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_INSTALL_STATE_INTEGRITY.md
File name: D9_6_INSTALL_STATE_INTEGRITY.md

# D9.6 설치 상태 무결성

## 기록 위치

호출 저널은 프로젝트 저장소의 장부 디렉터리에 있다. 설치 증인과 백업은 프로젝트 밖 보호 경로에 있다. 설치 ID와 정규 장부 경로는 `HKCU\Software\CursorAI\DailyCollector`에 기록한다. 시험은 임시 하위 키를 쓰고 끝나면 지운다.

스탬프에는 `install_id`, `ledger_path`, `integrity`가 있다. `integrity`는 나머지 필드의 SHA256이다.

## 열 때 검사

open은 다음이 모두 맞을 때만 장부를 연다.

- 스탬프 JSON과 무결성 해시
- 보호 경로 레지스트리 파일, 스탬프, Windows Registry의 설치 ID
- 세 기록의 장부 경로와 지금 연 장부의 정규 경로
- 마커의 설치 ID와 장부 경로

스탬프가 깨지면 `LedgerCorruptError`다. Registry의 장부 경로를 바꾸면 `InstallUnverifiedBlocked`다. 다른 장부 경로를 열어 기존 이력을 건너뛸 수 없다.

## 재설치

`initialize_install`은 설치 흔적이 있으면 `AlreadyInitialized`, 흔적이 없으면 `InstallUnverifiedBlocked`다. 어느 경우에도 빈 장부를 만들지 않는다.

최초 설치는 `provision_first_install(confirmed=True, new_machine=True)`만 수행한다. 흔적이 하나라도 있으면 거부한다.

백업은 `witness_b/backup/call_journal.jsonl`에 있다. 복구 전에는 손상된 저널로 TR을 열 수 없다. 복구 뒤 마지막 sequence와 종목 시도 횟수가 유지된다.

## 시험

- T07 스탬프 손상: open 거부
- T08 Registry 장부 경로 조작: open 거부
- T09 저널, 보호 경로, Registry를 지운 뒤 `initialize_install`: `InstallUnverifiedBlocked`, 저널 파일 없음
- T10 백업 복구: sequence 1, 시도 횟수 1

## 한계

Registry, 보호 경로, 백업을 관리자가 모두 지우면 과거 호출은 복구되지 않는다. 그 빈 상태는 새 PC와 같다. 자동 재설치는 하지 않는다. 새 PC의 최초 설치는 운영자 확인이 있는 `provision_first_install`이다. 이 확인은 전체 삭제가 없었다는 증거가 아니다.

## data/scalp/analysis/stage33d_universe/D9_6_OCX_ISOLATION_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_OCX_ISOLATION_REPORT.md
File name: D9_6_OCX_ISOLATION_REPORT.md

# D9.6 OCX 격리

## 구조

원본 위젯은 `seal_ocx`가 프로세스 보관소에 넣고 토큰만 돌려준다. `DailyBarCollector`는 위젯을 받지 않고 Gateway를 받는다. `DailyBarGuard`와 `OcxGateway`는 토큰 문자열만 가진다. 위젯을 반환하는 getter는 없다.

`dynamicCall`은 보관소 함수 한 곳에서만 호출한다. 그 전에 허용 목록을 검사한다. `SendOrder`, `CommTerminate`, 계좌 조회는 이 관문에서 거부된다.

Gateway 메서드는 위젯을 클로저에 담지 않는다. 토큰으로 보관소를 찾는다.

## 시험

T16과 T17은 Collector, Guard, Gateway에서 시작해 `__dict__`, 클로저, bound method를 걷는다. Fake OCX 객체는 나오지 않았다. `ocx` 속성도 없다.

T18은 `dynamic_call`과 `gateway.invoke` 모두에서 `SendOrder`를 거부했고, Fake 호출 목록에 `SendOrder`가 없었다.

## 남는 범위

위젯을 만든 호출자는 자신이 만든 객체를 계속 가진다. 이번 수정은 Collector와 Gateway가 그 객체를 다시 내주지 않게 한 것이다. 같은 프로세스에서 보관소 구현을 직접 읽는 코드까지 운영체제가 막아 주지는 않는다. 실제 OCX는 이번 단계에서 만들지 않았다.

## data/scalp/analysis/stage33d_universe/D9_6_PROCESS_DETECTION_REPORT.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_PROCESS_DETECTION_REPORT.md
File name: D9_6_PROCESS_DETECTION_REPORT.md

# D9.6 프로세스 검사

기본 PowerShell 스캐너는 실행하지 않았다. 판정 함수에 합성 행을 넣었다.

## 표현

모듈 값으로 다음을 읽는다.

- 문자열
- `pathlib.Path`
- 딕셔너리의 `ModuleName`, `module_name`, `name`, `filename`, `module_path`, `path`
- 같은 이름의 속성을 가진 객체

비교는 소문자로 한다. `KHOpenAPI.ocx` 또는 경로에 `khopenapi`가 있으면 `OTHER_OCX`다.

속성을 읽을 수 없거나, 값이 `None`이거나, 접근 오류가 있으면 `UNKNOWN`이다. 검사 실패를 `CLEAN`으로 바꾸는 분기는 없다. `UNKNOWN`이면 실행을 막는다.

## 시점

- 수집기 생성 시 `COLLECTOR_START`
- `CommConnect` 전 `BEFORE_CONNECT`
- `CommRqData` 직전 `BEFORE_COMM_RQ`
- `collect_stock` 진입과 루프의 `COLLECT`

## 시험

| 시험 | 결과 |
| --- | --- |
| T19 `filename`에 `KHOpenAPI.ocx`가 있고 `str()`에는 없는 객체 | `OTHER_OCX` |
| T20 `pathlib.Path` 형태의 `khopenapi.ocx` | `OTHER_OCX` |
| T21 접근 거부 | `UNKNOWN` |
| T22 `UNKNOWN` | 연결과 TR 차단 |
| T23 연결 전 검사 | `CommConnect` 없음 |
| T24 `CommRqData` 직전 재검사 | 두 번째 검사가 `UNKNOWN`이면 `CommRqData` 없음 |

## data/scalp/analysis/stage33d_universe/D9_6_RUN_LOG.jsonl

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_RUN_LOG.jsonl
File name: D9_6_RUN_LOG.jsonl

{"event":"collector_unittest","tests":67,"elapsed_sec":14.107,"result":"OK"}
{"event":"full_regression","tests":458,"previous_baseline":438,"new_d96_methods":20,"elapsed_sec":37.743,"result":"OK"}
{"event":"multiprocess","python":"C:\\Python39-32\\python.exe","fake_ocx_only":true,"max_per_hour":1,"commrq_total":1,"intent_total":1,"duplicate_sequence":0}
{"event":"protected_hash_check","mismatch":0}
{"event":"not_executed","items":["QAxWidget","real OCX","CommConnect","CommRqData","CommTerminate","SendOrder","Kiwoom login","KOA Studio","default_process_scanner"]}
{"event":"decision","verdict":"REQUESTED_FIXES_CLOSED","real_tr_approved":false,"implementation_approved":false,"d10_approved":false}

## data/scalp/analysis/stage33d_universe/D9_6_SECURITY_TEST_RESULTS.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_6_SECURITY_TEST_RESULTS.md
File name: D9_6_SECURITY_TEST_RESULTS.md

# D9.6 보안 시험 결과

명령:

`C:\Python39-32\python.exe -X utf8 -m unittest tests.test_daily_collector`

수집기 67건, 14.107초, `OK`.

전체 16개 모듈 458건, 37.743초, `OK`. 기존 438건이 포함된다.

T01~T06은 실제 OS 프로세스 두 개 또는 강제 종료한 프로세스를 사용한다. OCX는 Fake다.

| 시험 | 메서드 | 결과 |
| --- | --- | --- |
| T01 두 프로세스 동시 예약 | `test_d96_t01_t02_t03_two_processes_one_reservation` | 통과 |
| T02 `max_per_hour=1`에서 성공 1건 | 같은 메서드 | 통과 |
| T03 sequence 중복 없음 | 같은 메서드 | 통과 |
| T04 같은 종목 두 프로세스 | `test_d96_t04_same_stock_two_processes_blocked` | 통과 |
| T05 강제 종료 후 잠금 복구 | `test_d96_t05_killed_lock_holder_releases_mutex` | 통과 |
| T06 장부 손상 없음 | `test_d96_t06_two_process_journal_stays_valid` | 통과 |
| T07 스탬프 손상 | `test_d96_t07_damaged_stamp_blocked` | 통과 |
| T08 Registry 경로 조작 | `test_d96_t08_registry_ledger_path_tamper_blocked` | 통과 |
| T09 흔적 삭제 후 재초기화 | `test_d96_t09_deleted_traces_cannot_reinitialize` | 통과 |
| T10 백업 복구 | `test_d96_t10_backup_restore_keeps_sequence` | 통과 |
| T11 로그인 전 Gateway TR | `test_d96_t11_t15_gateway_direct_commrq_checks_state` | 통과 |
| T12 로그인 성공 전 TR | `test_d96_t12_tr_blocked_before_login_success` | 통과 |
| T13 서버 확인 전 TR | `test_d96_t13_tr_blocked_before_server_check` | 통과 |
| T14 구분 `"1"` 아님 | `test_d96_t14_non_mock_server_blocks_tr` | 통과 |
| T15 직접 호출 상태 검증 | T11과 같은 메서드 | 통과 |
| T16 외부 원본 접근 | `test_d96_t16_t17_public_graph_has_no_raw_ocx` | 통과 |
| T17 클로저 유출 | 같은 메서드 | 통과 |
| T18 `SendOrder` | `test_d96_t18_sendorder_blocked_on_every_public_path` | 통과 |
| T19 모듈 객체 | `test_d96_t19_module_object_path_detected` | 통과 |
| T20 `pathlib` 경로 | `test_d96_t20_pathlib_module_detected` | 통과 |
| T21 권한 오류 | `test_d96_t21_permission_error_is_unknown` | 통과 |
| T22 `UNKNOWN`에서 TR 차단 | `test_d96_t22_unknown_blocks_tr` | 통과 |
| T23 연결 전 검사 | `test_d96_t23_scan_before_connect` | 통과 |
| T24 `CommRqData` 직전 검사 | `test_d96_t24_scan_immediately_before_commrq` | 통과 |

보호 파일 해시:

| 파일 | sha256 |
| --- | --- |
| `main.py` | `c39ff277a94b92b9463e69754d1da78ebfb4687e2404074ffbc41403e24db008` |
| `tools/stage2c_safe_runner.py` | `1ee6a6e83d7818b90af276438087457858b8a31d02296b41b0aea2855e34911c` |
| `order_safety.py` | `5f4ddd88bdd6453a69dbbaba23ae5efc3888b451b252c62e145efe623202ea60` |

불일치 0. 실제 OCX 호출 0건. `SendOrder` 호출 0건.

## data/scalp/analysis/stage33d_universe/D9_DECISION_REGISTER.md

Original path: C:\cursorAI_work\data\scalp\analysis\stage33d_universe\D9_DECISION_REGISTER.md
File name: D9_DECISION_REGISTER.md

# D9 결정 장부

| ID | 결정 | 상태 | 근거 |
| --- | --- | --- | --- |
| D9-DEC-01 | `tools/daily_collector/` 독립 패키지로 `opt10081` 일봉 수집기 구현 | 완료 | 기존 `main.py`·실시간 Collector·Stage2C Guard와 완전 분리 |
| D9-DEC-02 | `TRADING_VALUE_UNIT = "KRW"`, `TRADING_VALUE_UNIT_STATUS = "PROVISIONAL"` 잠정 설정 | 적용 (잠정) | `trading_value_raw` 불변 보존, 단위 확정 시 설정 변경만으로 재계산 가능 |
| D9-DEC-03 | 테스트 러너로 표준 `unittest` 사용 | 적용 | 기존 Python 3.9.12 32-bit 환경에 `pytest` 미설치, 환경 변경 금지 준수 |
| D9-DEC-04 | 실제 OCX 초기화·로그인·TR 호출 비활성화 유지 | 유지 (`BLOCKED`) | 별도의 사용자 명시적 단일 TR 시험 승인 전까지 실행 금지 |
| D9-DEC-05 | 모의투자→실서버 자동 전환 기능 미구현 | 유지 | 서버 전환은 사용자 별도 승인 사항 |
| D9-DEC-06 | 기존 D1~D8.6 문서 및 보호 파일(`main.py`, `order_safety.py`, `stage2c_safe_runner.py`) 미수정 | 검증 완료 | 해시 및 `git status` 확인 |

