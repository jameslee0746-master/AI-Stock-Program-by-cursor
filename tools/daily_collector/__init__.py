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
