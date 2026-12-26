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
ALLOWED_RQ_NAME_PREFIX = ALLOWED_RQ_NAME + "_"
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
