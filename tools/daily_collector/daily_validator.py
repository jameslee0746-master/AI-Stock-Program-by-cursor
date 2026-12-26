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
            isinstance(b.high_price, int)
            and isinstance(b.close_price, int)
            and b.high_price < b.close_price
        ):
            errors.append(f"ROW_{i}:HIGH_LT_CLOSE:{b.high_price}<{b.close_price}")

        if (
            isinstance(b.low_price, int)
            and isinstance(b.open_price, int)
            and b.low_price > b.open_price
        ):
            errors.append(f"ROW_{i}:LOW_GT_OPEN:{b.low_price}>{b.open_price}")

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
