"""Persistent rolling TR call budget, install anchor, and process exclusion.

The journal is the only call history. The header is rebuilt from the journal.
A missing ledger is never recreated during a normal open. First-time setup is
initialize_install(), which is refused unless the caller passes confirmed=True.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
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
ALLOWED_TR_RESULT_FETCH_STATUSES = frozenset(
    {
        "OK",
        "EMPTY",
        "TIMEOUT",
        "TR_ERROR",
        "RATE_LIMITED",
        "QUERY_RESTRICTED",
        "FETCH_FAILED_FINAL",
        "RESPONSE_PROCESSING_FAILED",
        "FETCH_FAILED",
    }
)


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


class UnresolvedIntentError(BudgetError):
    """Raised when a TR_INTENT has no matching TR_RESULT. Manual recovery is required."""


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


def _require_exact_int(value: object, field: str, *, minimum: Optional[int] = None) -> int:
    if type(value) is not int:
        raise LedgerCorruptError(f"{field} must be an exact int")
    if minimum is not None and value < minimum:
        raise LedgerCorruptError(f"{field} is below the allowed minimum")
    return value


def _require_exact_str(value: object, field: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise LedgerCorruptError(f"{field} must be an exact str")
    if not allow_empty and value == "":
        raise LedgerCorruptError(f"{field} must not be empty")
    return value


def _require_number(value: object, field: str) -> float:
    if type(value) is bool or type(value) not in (int, float):
        raise LedgerCorruptError(f"{field} must be a non-bool number")
    number = float(value)
    if not math.isfinite(number):
        raise LedgerCorruptError(f"{field} must be a finite number")
    return number


def _require_timestamp(value: object, field: str) -> float:
    number = _require_number(value, field)
    if number < 0:
        raise LedgerCorruptError(f"{field} must not be a negative epoch time")
    return number


def _require_utc_timestamp(value: object, field: str) -> str:
    text = _require_exact_str(value, field)
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise LedgerCorruptError(f"{field} is not a valid ISO 8601 UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise LedgerCorruptError(f"{field} must include a UTC timezone")
    if parsed.utcoffset().total_seconds() != 0:
        raise LedgerCorruptError(f"{field} must use UTC offset 0")
    return text


def _require_allowed_fetch_status(value: object, field: str = "TR_RESULT.fetch_status") -> str:
    status = _require_exact_str(value, field)
    if status not in ALLOWED_TR_RESULT_FETCH_STATUSES:
        raise LedgerCorruptError(f"{field} is not an allowed fetch_status")
    return status


def _require_seq(value: object, expected: int, idx: int) -> int:
    if type(value) is not int or value <= 0 or value != expected:
        raise LedgerCorruptError(f"sequence mismatch at line {idx}")
    return value


def _validate_tr_intent_record(rec: Dict[str, object]) -> None:
    _require_exact_str(rec.get("request_id"), "TR_INTENT.request_id")
    _require_exact_str(rec.get("stock_code"), "TR_INTENT.stock_code")
    call_class = _require_exact_str(rec.get("call_class"), "TR_INTENT.call_class")
    if call_class not in ("INITIAL", "RETRY", "CONTINUATION"):
        raise LedgerCorruptError("TR_INTENT.call_class is invalid")
    _require_exact_int(rec.get("attempt_no"), "TR_INTENT.attempt_no", minimum=1)
    _require_timestamp(rec.get("started_at_ts"), "TR_INTENT.started_at_ts")
    _require_exact_int(rec.get("started_monotonic_ms"), "TR_INTENT.started_monotonic_ms", minimum=0)
    _require_exact_str(rec.get("boot_id"), "TR_INTENT.boot_id")
    _require_exact_str(rec.get("screen_no"), "TR_INTENT.screen_no")
    _require_exact_str(rec.get("tr_code"), "TR_INTENT.tr_code")
    _require_exact_str(rec.get("base_date"), "TR_INTENT.base_date")
    _require_exact_str(rec.get("adjust_flag"), "TR_INTENT.adjust_flag")
    _require_exact_int(rec.get("prev_next"), "TR_INTENT.prev_next")
    _require_exact_str(rec.get("parent_request_id"), "TR_INTENT.parent_request_id", allow_empty=True)
    _require_utc_timestamp(rec.get("request_started_at_utc"), "TR_INTENT.request_started_at_utc")
    counts = _require_exact_str(rec.get("counts_toward_budget"), "TR_INTENT.counts_toward_budget")
    if counts != "Y":
        raise LedgerCorruptError("TR_INTENT.counts_toward_budget must be Y")
    _require_exact_int(rec.get("seq"), "TR_INTENT.seq", minimum=1)
    _require_exact_str(rec.get("line_sha256"), "TR_INTENT.line_sha256")


def _validate_tr_result_record(rec: Dict[str, object]) -> None:
    _require_exact_str(rec.get("request_id"), "TR_RESULT.request_id")
    comm_rq_return = rec.get("comm_rq_return")
    if comm_rq_return is not None and type(comm_rq_return) is not int:
        raise LedgerCorruptError("TR_RESULT.comm_rq_return must be None or an exact int")
    _require_allowed_fetch_status(rec.get("fetch_status"), "TR_RESULT.fetch_status")
    _require_exact_str(rec.get("fail_reason"), "TR_RESULT.fail_reason", allow_empty=True)
    _require_exact_int(rec.get("repeat_cnt"), "TR_RESULT.repeat_cnt", minimum=0)
    _require_exact_str(rec.get("prev_next_received"), "TR_RESULT.prev_next_received")
    _require_exact_str(rec.get("msg_category"), "TR_RESULT.msg_category", allow_empty=True)
    _require_timestamp(rec.get("result_recorded_at_ts"), "TR_RESULT.result_recorded_at_ts")
    _require_exact_int(rec.get("result_monotonic_ms"), "TR_RESULT.result_monotonic_ms", minimum=0)
    _require_utc_timestamp(rec.get("result_recorded_at_utc"), "TR_RESULT.result_recorded_at_utc")
    counts = _require_exact_str(rec.get("counts_toward_budget"), "TR_RESULT.counts_toward_budget")
    if counts != "N":
        raise LedgerCorruptError("TR_RESULT.counts_toward_budget must be N")
    _require_exact_int(rec.get("seq"), "TR_RESULT.seq", minimum=1)
    _require_exact_str(rec.get("line_sha256"), "TR_RESULT.line_sha256")


def _validate_journal_record(rec: Dict[str, object]) -> None:
    rtype = rec.get("record_type")
    if type(rtype) is not str or rtype == "":
        raise LedgerCorruptError("record_type must be a non-empty exact str")
    if rtype == "TR_INTENT":
        _validate_tr_intent_record(rec)
    elif rtype == "TR_RESULT":
        _validate_tr_result_record(rec)


def _parse_journal_line(raw: str, idx: int, expected_seq: int) -> Dict[str, object]:
    try:
        rec = json.loads(raw)
    except Exception as exc:
        raise LedgerCorruptError(f"partial or invalid journal line {idx}: {exc}") from exc
    if not isinstance(rec, dict):
        raise LedgerCorruptError(f"sequence mismatch at line {idx}")
    _require_seq(rec.get("seq"), expected_seq, idx)
    digest = rec.get("line_sha256")
    if type(digest) is not str or digest != _line_hash(rec):
        raise LedgerCorruptError(f"checksum mismatch at seq {rec.get('seq')}")
    _validate_journal_record(rec)
    return rec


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
        rec = _parse_journal_line(raw, idx, seq + 1)
        seq = rec["seq"]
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
            rec = _parse_journal_line(raw, idx, seq + 1)
            seq = rec["seq"]
            self._ingest(rec)
        self._last_seq = seq
        self._validate_loaded_result_order()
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
            rec = _parse_journal_line(raw, idx, seq + 1)
            seq = rec["seq"]
            self._ingest(rec)
        self._last_seq = seq
        self._validate_loaded_result_order()
        self._rewrite_header()
        self._apply_boot_hold()
        self._apply_loaded_anomaly()

    def _ingest(self, rec: Dict[str, object]) -> None:
        _validate_journal_record(rec)
        rtype = rec.get("record_type")
        if rtype == "TR_INTENT":
            self._intents.append(
                IntentRecord(
                    seq=rec["seq"],
                    request_id=rec["request_id"],
                    stock_code=rec["stock_code"],
                    call_class=rec["call_class"],
                    attempt_no=rec["attempt_no"],
                    wall_ts=float(rec["started_at_ts"]),
                    mono_ms=rec["started_monotonic_ms"],
                    boot_id=rec["boot_id"],
                    screen_no=rec["screen_no"],
                    tr_code=rec["tr_code"],
                    base_date=rec["base_date"],
                    adjust_flag=rec["adjust_flag"],
                    prev_next=rec["prev_next"],
                )
            )
        elif rtype == "TR_RESULT":
            self._results_by_req[rec["request_id"]] = rec
            mono = rec["result_monotonic_ms"]
            if self._last_result_mono_ms is None or mono > self._last_result_mono_ms:
                self._last_result_mono_ms = mono
        elif rtype == "STOP":
            self._stopped_reason = str(rec.get("stop_reason") or "UNKNOWN")
        elif rtype == "CLOCK_ANOMALY":
            self._anomaly_open = True
        elif rtype == "CLOCK_ANOMALY_ACK":
            self._anomaly_open = False

    def _validate_loaded_result_order(self) -> None:
        seen_intents = set()
        seen_results = set()
        text = self.journal_path.read_text(encoding="utf-8")
        seq = 0
        for idx, raw in enumerate([line for line in text.splitlines() if line.strip()], start=1):
            rec = _parse_journal_line(raw, idx, seq + 1)
            seq = rec["seq"]
            rtype = rec.get("record_type")
            if rtype == "TR_INTENT":
                request_id = rec["request_id"]
                if request_id in seen_intents:
                    raise LedgerCorruptError(f"duplicate TR_INTENT request_id {request_id}")
                seen_intents.add(request_id)
            elif rtype == "TR_RESULT":
                request_id = rec["request_id"]
                if request_id not in seen_intents:
                    raise LedgerCorruptError(f"TR_RESULT without matching TR_INTENT {request_id}")
                if request_id in seen_results:
                    raise LedgerCorruptError(f"duplicate TR_RESULT request_id {request_id}")
                seen_results.add(request_id)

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
        _validate_journal_record(rec)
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

    def assert_no_unresolved_intents(self) -> None:
        """Reload the journal under the cross-process lock and refuse unresolved TR_INTENT."""
        self._acquire_or_fail()
        try:
            self._assert_no_unresolved_intents_unlocked()
        finally:
            self._release()

    def _journal_records_unlocked(self) -> List[Dict[str, object]]:
        if not self.journal_path.exists():
            raise LedgerMissingBlocked("journal missing during unresolved-intent scan")
        text = self.journal_path.read_text(encoding="utf-8")
        if text and any(not line.strip() for line in text.splitlines()):
            raise LedgerCorruptError("blank line in journal")
        records: List[Dict[str, object]] = []
        seq = 0
        for idx, raw in enumerate([line for line in text.splitlines() if line.strip()], start=1):
            rec = _parse_journal_line(raw, idx, seq + 1)
            seq = rec["seq"]
            records.append(rec)
        if seq != self._last_seq:
            raise LedgerCorruptError("journal sequence changed during unresolved-intent scan")
        return records

    def _validate_intent_result_pairs_unlocked(self) -> List[str]:
        intent_ids: List[str] = []
        seen_intents = set()
        seen_results = set()
        for rec in self._journal_records_unlocked():
            rtype = rec.get("record_type")
            if rtype == "TR_INTENT":
                _validate_tr_intent_record(rec)
                request_id = rec.get("request_id")
                if type(request_id) is not str or request_id == "":
                    raise LedgerCorruptError("TR_INTENT request_id is missing")
                if request_id in seen_intents:
                    raise LedgerCorruptError(f"duplicate TR_INTENT request_id {request_id}")
                seen_intents.add(request_id)
                intent_ids.append(request_id)
            elif rtype == "TR_RESULT":
                _validate_tr_result_record(rec)
                request_id = rec.get("request_id")
                if type(request_id) is not str or request_id == "":
                    raise LedgerCorruptError("TR_RESULT request_id is missing")
                if request_id not in seen_intents:
                    raise LedgerCorruptError(f"TR_RESULT without matching TR_INTENT {request_id}")
                if request_id in seen_results:
                    raise LedgerCorruptError(f"duplicate TR_RESULT request_id {request_id}")
                seen_results.add(request_id)
        return [request_id for request_id in intent_ids if request_id not in seen_results]

    def _assert_no_unresolved_intents_unlocked(self) -> None:
        unresolved = self._validate_intent_result_pairs_unlocked()
        memory_unresolved = [
            it.request_id for it in self._intents if it.request_id not in self._results_by_req
        ]
        if unresolved != memory_unresolved:
            raise LedgerCorruptError("journal unresolved TR_INTENT list does not match reloaded state")
        if unresolved:
            raise UnresolvedIntentError(
                "unresolved TR_INTENT requires manual recovery: " + ",".join(unresolved)
            )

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
        require_no_unresolved: bool = False,
    ) -> IntentRecord:
        self._acquire_or_fail()
        try:
            if require_no_unresolved:
                self._assert_no_unresolved_intents_unlocked()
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
        fetch_status = _require_allowed_fetch_status(fetch_status)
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
    evidence = {
        "pids": inspected,
        "self_pid": self_pid,
        "unknown_pids": list(unknown),
        "examined_pid_count": len(rows),
        "inspected_pid_count": len(inspected),
        "unknown_pid_count": len(unknown),
        "khopenapi_found": "OTHER_OCX" in hits,
    }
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


def scan_windows_processes(self_pid: Optional[int] = None) -> Dict[str, object]:
    """Run the read-only Windows scanner and return timing plus PID counts.

    Access failures stay UNKNOWN. A failed inspection is never rewritten as CLEAN.
    This function does not initialize OCX or log in.
    """
    started = datetime.now().astimezone().isoformat()
    started_mono = time.monotonic()
    result = default_process_scanner(self_pid)
    status, rules, evidence = _normalize_scan_result(result)
    if status == "CLEAN" and not any(str(rule).startswith("CLEAN_BASIS:") for rule in rules):
        status = "UNKNOWN"
        rules = ["MISSING_CLEAN_BASIS", *rules]
    ended = datetime.now().astimezone().isoformat()
    return {
        "started_at": started,
        "ended_at": ended,
        "elapsed_sec": round(time.monotonic() - started_mono, 3),
        "status": status,
        "rules": rules,
        "examined_pid_count": int(evidence.get("examined_pid_count") or 0),
        "inspected_pid_count": int(evidence.get("inspected_pid_count") or len(evidence.get("pids") or [])),
        "unknown_pid_count": int(evidence.get("unknown_pid_count") or len(evidence.get("unknown_pids") or [])),
        "khopenapi_found": bool(evidence.get("khopenapi_found")),
        "self_pid": evidence.get("self_pid"),
        "ocx_initialized": False,
        "login_attempted": False,
    }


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
