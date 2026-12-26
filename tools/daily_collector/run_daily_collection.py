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
