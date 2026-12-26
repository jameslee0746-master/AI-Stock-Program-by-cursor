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
_STOCK_CODE_RE = re.compile(r"^\d{6}$")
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


def normalize_response_stock_code(raw: str) -> Optional[str]:
    """Normalize only an allowed response form. Never substitutes the requested code."""
    text = (raw or "").strip()
    if text.startswith("A") and len(text) == 7 and text[1:].isdigit():
        text = text[1:]
    if _STOCK_CODE_RE.match(text):
        return text
    return None


def parse_response_stock_code(raw: str, requested_stock_code: str, errors: List[str]) -> str:
    """Keep the response code. Empty or mismatched codes are parse errors."""
    original = "" if raw is None else str(raw)
    stripped = original.strip()
    if not stripped:
        errors.append("MISSING_RESPONSE_STOCK_CODE")
        return ""
    normalized = normalize_response_stock_code(stripped)
    if normalized is None:
        errors.append(f"INVALID_RESPONSE_STOCK_CODE:{original!r}")
        return stripped
    if normalized != requested_stock_code:
        errors.append(f"RESPONSE_STOCK_CODE_MISMATCH:requested={requested_stock_code}:response={normalized}")
    return normalized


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

        response_code = parse_response_stock_code(raw_copy.get("종목코드", ""), requested_stock_code, errors)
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
                stock_code=response_code,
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
