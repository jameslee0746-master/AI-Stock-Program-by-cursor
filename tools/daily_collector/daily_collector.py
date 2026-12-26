"""Standalone opt10081 daily-bar collector orchestrating Guard, Budget, Parser, Validator, and Storage.

Works identically with Fake/Mock OCX (unit tests) or a real Kiwoom OCX (only when
explicitly approved and constructed outside this module). Never imports main.py,
TradingEngine, order_safety.py, or Stage2C Guard.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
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
    ALLOWED_TR_CODE,
    DATA_SOURCE_KIWOOM_OPT10081,
    DailyCollectorConfig,
)
from .daily_guard import DailyBarGuard, DailyGuardViolation, make_rq_name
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
        self._discarded_requests: List[Dict[str, Any]] = []
        self._discarded_rq_names = set()
        self._last_msg_category: str = ""
        self._tr_audit_path = Path(self.config.logs_dir) / "tr_audit.jsonl"
        self.guard.bind_events(self._on_receive_tr_data, self._on_receive_msg)

    def _audit_tr(self, event: str, **fields: Any) -> None:
        record = {"event": event, "at_utc": datetime.now(timezone.utc).isoformat(), **fields}
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(self._tr_audit_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _discard_pending(self, reason: str) -> None:
        pending = self._pending_tr
        self._pending_tr = None
        if pending is None:
            return
        discarded = {
            "request_id": pending.get("request_id"),
            "expected_rq_name": pending.get("expected_rq_name"),
            "expected_tr_code": pending.get("expected_tr_code"),
            "expected_screen_no": pending.get("expected_screen_no"),
            "reason": reason,
        }
        rq_name = str(pending.get("expected_rq_name") or "")
        if rq_name:
            self._discarded_rq_names.add(rq_name)
        self._discarded_requests.append(discarded)
        self._audit_tr("PENDING_DISCARDED", **discarded)
        if reason == "TIMEOUT":
            self.guard.timeout_tr_request(rq_name)
        else:
            self.guard.fail_tr_request()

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
        received = {
            "screen_no": str(screen_no or "").strip(),
            "rq_name": str(rq_name or "").strip(),
            "tr_code": str(tr_code or "").strip(),
        }
        pending = self._pending_tr
        if pending is None:
            self._audit_tr("UNMATCHED_TR_RESPONSE", reason="NO_PENDING_REQUEST", result="RESPONSE_REJECTED", **received)
            return
        mismatches = []
        if received["screen_no"] != str(pending.get("expected_screen_no") or ""):
            mismatches.append("SCREEN_NO")
        if received["rq_name"] != str(pending.get("expected_rq_name") or ""):
            mismatches.append("RQ_NAME")
        if received["tr_code"].lower() != str(pending.get("expected_tr_code") or "").lower():
            mismatches.append("TR_CODE")
        if received["rq_name"] in self._discarded_rq_names:
            mismatches.append("DISCARDED_RQ_NAME")
        if mismatches:
            self._audit_tr(
                "TR_RESPONSE_MISMATCH",
                request_id=pending.get("request_id"),
                expected_screen_no=pending.get("expected_screen_no"),
                expected_rq_name=pending.get("expected_rq_name"),
                expected_tr_code=pending.get("expected_tr_code"),
                mismatches=mismatches,
                result="RESPONSE_REJECTED",
                **received,
            )
            return
        try:
            extracted = self.guard.process_tr_response(
                received["screen_no"],
                received["rq_name"],
                received["tr_code"],
            )
        except DailyGuardViolation as exc:
            if self.guard.tr_state == "BLOCKED":
                error = str(self.guard.callback_error or exc)
                pending["callback_error"] = error
                pending["response_result"] = "RESPONSE_PROCESSING_FAILED"
                pending["received"] = False
                pending["rows"] = []
                self._audit_tr(
                    "RESPONSE_PROCESSING_FAILED",
                    request_id=pending.get("request_id"),
                    rq_name=pending.get("expected_rq_name"),
                    error=error,
                    result="RESPONSE_PROCESSING_FAILED",
                )
                return
            self._audit_tr(
                "TR_RESPONSE_REJECTED",
                request_id=pending.get("request_id"),
                expected_rq_name=pending.get("expected_rq_name"),
                result="RESPONSE_REJECTED",
                error=str(exc),
                **received,
            )
            return
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            pending["callback_error"] = error
            pending["response_result"] = "RESPONSE_PROCESSING_FAILED"
            pending["received"] = False
            pending["rows"] = []
            if self.guard.tr_state != "BLOCKED":
                self.guard.fail_response_processing(error)
            self._audit_tr(
                "RESPONSE_PROCESSING_FAILED",
                request_id=pending.get("request_id"),
                rq_name=pending.get("expected_rq_name"),
                error=error,
                result="RESPONSE_PROCESSING_FAILED",
            )
            return
        if self._pending_tr is not pending:
            self._audit_tr("TR_RESPONSE_MISMATCH", reason="PENDING_REPLACED", request_id=pending.get("request_id"))
            self.guard.fail_response_processing("PENDING_REPLACED")
            pending["callback_error"] = "PENDING_REPLACED"
            pending["response_result"] = "RESPONSE_PROCESSING_FAILED"
            pending["received"] = False
            pending["rows"] = []
            return
        pending["received"] = True
        pending["repeat_cnt"] = int(extracted["repeat_cnt"])
        pending["prev_next"] = str(prev_next or "0").strip()
        pending["rows"] = list(extracted["rows"])
        pending["response_result"] = "RESPONSE_OK"

    def _clock_mono_ms(self) -> int:
        mono = getattr(self._clock, "mono_ms", None)
        if not callable(mono):
            raise RuntimeError("TR timeout requires a monotonic clock")
        return int(mono())

    def _clock_boot_id(self) -> str:
        boot = getattr(self._clock, "boot_id", None)
        if not callable(boot):
            raise RuntimeError("TR timeout requires a boot id")
        return str(boot())

    def _wait_for_tr_response(self, timeout_sec: float) -> bool:
        start_mono = self._clock_mono_ms()
        start_boot = self._clock_boot_id()
        deadline = start_mono + int(round(float(timeout_sec) * 1000.0))
        while self._pending_tr is not None and not self._pending_tr["received"]:
            if self._pending_tr.get("callback_error"):
                return False
            if self._clock_boot_id() != start_boot:
                self._audit_tr(
                    "TR_WAIT_BOOT_CHANGED",
                    request_id=self._pending_tr.get("request_id"),
                    start_boot=start_boot,
                    observed_boot=self._clock_boot_id(),
                )
                self._discard_pending("BOOT_CHANGED")
                return False
            now = self._clock_mono_ms()
            if now < start_mono:
                self._audit_tr(
                    "TR_WAIT_MONOTONIC_BACKWARD",
                    request_id=self._pending_tr.get("request_id"),
                    start_mono=start_mono,
                    observed_mono=now,
                )
                self._discard_pending("MONOTONIC_BACKWARD")
                return False
            if now >= deadline:
                self._discard_pending("TIMEOUT")
                return False
            if self._pump_events is not None:
                self._pump_events(0.05)
            else:
                self._sleep(0.01)
            if self._pending_tr is not None and self._pending_tr.get("callback_error"):
                return False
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

        if self.guard.tr_state == "BLOCKED":
            return StockCollectionResult(
                stock_code=stock_code,
                base_date=base_date,
                status="RESPONSE_PROCESSING_FAILED",
                attempts_used=attempts_used,
                fail_reason=self.guard.callback_error or "GATEWAY_BLOCKED",
                request_ids=request_ids,
            )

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
            rq_name = make_rq_name(req_id)
            self._pending_tr = {
                "request_id": req_id,
                "expected_rq_name": rq_name,
                "expected_tr_code": ALLOWED_TR_CODE,
                "expected_screen_no": None,
                "received": False,
                "repeat_cnt": 0,
                "prev_next": "0",
                "rows": [],
            }

            self.guard.set_input_value("종목코드", stock_code)
            self.guard.set_input_value("기준일자", base_date)
            self.guard.set_input_value("수정주가구분", self._fixed_adjust_flag)

            screen_no = self.guard.allocate_screen_no()
            self._pending_tr["expected_screen_no"] = str(screen_no)
            try:
                ret, screen_no = self.guard.comm_rq_opt10081(
                    request_id=req_id,
                    rq_name=rq_name,
                    tr_code=ALLOWED_TR_CODE,
                    prev_next=prev_next_arg,
                    call_class=call_class,
                    parent_request_id=parent_req_id,
                    screen_no=screen_no,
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

            if self._pending_tr is not None and self._pending_tr.get("callback_error"):
                return self._fail_response_processing(stock_code, base_date, req_id, ret, attempts_used, request_ids)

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
                self.guard.fail_tr_request()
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
                self.guard.fail_tr_request()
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
                self.guard.fail_tr_request()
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
            if self._pending_tr is not None and self._pending_tr.get("callback_error"):
                return self._fail_response_processing(stock_code, base_date, req_id, ret, attempts_used, request_ids)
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
            storage_stats = self.storage.save_bars(parsed_bars, expected_stock_code=stock_code)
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

    def _fail_response_processing(
        self,
        stock_code: str,
        base_date: str,
        request_id: str,
        comm_rq_return: int,
        attempts_used: int,
        request_ids: List[str],
    ) -> StockCollectionResult:
        pending = self._pending_tr or {}
        error = str(pending.get("callback_error") or self.guard.callback_error or "RESPONSE_PROCESSING_FAILED")
        self.budget.record_result(
            request_id=request_id,
            fetch_status="RESPONSE_PROCESSING_FAILED",
            comm_rq_return=comm_rq_return,
            fail_reason=error,
            msg_category=self._last_msg_category,
        )
        self._audit_tr(
            "RESPONSE_PROCESSING_FAILED",
            request_id=request_id,
            rq_name=pending.get("expected_rq_name"),
            error=error,
            result="RESPONSE_PROCESSING_FAILED",
        )
        return StockCollectionResult(
            stock_code=stock_code,
            base_date=base_date,
            status="RESPONSE_PROCESSING_FAILED",
            attempts_used=attempts_used,
            fail_reason=error,
            request_ids=request_ids,
        )

    def shutdown(self) -> None:
        self.guard.shutdown()
