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

from tools.daily_collector import daily_guard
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
    scan_windows_processes,
    delete_test_registry_key,
    initialize_install,
    provision_first_install,
    interpret_open_process,
    restore_ledger_from_backup,
    witness_paths,
)
from tools.daily_collector.config import DailyCollectorConfig, KOA_OUTPUT_FIELDS
from tools.daily_collector.daily_collector import DailyBarCollector
from tools.daily_collector.daily_guard import DailyBarGuard, DailyGuardViolation, build_gateway
from tools.daily_collector.daily_parser import compute_assumed_krw, parse_opt10081_rows
from tools.daily_collector.daily_storage import DailyBarStorage
from tools.daily_collector.daily_validator import validate_daily_bars
from tools.daily_collector.run_daily_collection import main as cli_main


class FakeSignal:
    def __init__(self) -> None:
        self._slots: List[Callable[..., Any]] = []

    def connect(self, fn: Callable[..., Any]) -> None:
        self._slots.append(fn)

    def disconnect(self, fn: Callable[..., Any]) -> None:
        if fn in self._slots:
            self._slots.remove(fn)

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
            if getattr(self, "fail_repeat_cnt", False):
                raise RuntimeError("GetRepeatCnt failed")
            return len(self._current_rows)
        if name == "GetCommData":
            _tr, _rq, idx, field = args
            fail_at = getattr(self, "fail_comm_data_at", None)
            if fail_at is not None and int(idx) == int(fail_at):
                raise RuntimeError(f"GetCommData failed at index {idx}")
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

    def rewind_wall(self, sec: float) -> None:
        self.now -= sec

    def advance_mono_only(self, sec: float) -> None:
        self._mono += int(round(sec * 1000.0))

    def rewind_mono(self, sec: float) -> None:
        self._mono -= int(round(sec * 1000.0))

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


class DailyCollectorD97Tests(_CollectorFixture, unittest.TestCase):
    def _armed(self) -> tuple:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx)
        guard.arm_mock_session()
        return ocx, guard

    def test_d97_vault_dynamic_bypass_is_blocked(self) -> None:
        ocx, guard = self._armed()
        token = next(key for key, value in daily_guard._VAULT.items() if value is ocx)
        before = list(ocx.calls)
        with self.assertRaises(DailyGuardViolation):
            daily_guard._vault_dynamic(token, "SendOrder(QString)", ("x",))
        with self.assertRaises(DailyGuardViolation):
            daily_guard._vault_dynamic(
                token,
                "CommRqData(QString, QString, int, QString)",
                ("주식일봉차트조회", "opt10081", 0, "7101"),
            )
        self.assertEqual(ocx.calls, before)
        self.assertFalse(hasattr(guard._gateway, "_token"))
        self.assertIsNone(getattr(guard._gateway, "_token", None))

    def test_d97_gateway_token_bypass_and_order_paths_blocked(self) -> None:
        ocx, guard = self._armed()
        token = next(key for key, value in daily_guard._VAULT.items() if value is ocx)

        class AllowAll:
            def authorize(self, method: str, args: tuple) -> None:
                del method, args

        for method, args in (
            ("SendOrder", ("x",)),
            ("SendOrderFO", ("x",)),
            ("SendOrderCredit", ("x",)),
        ):
            with self.assertRaises(DailyGuardViolation):
                daily_guard._execute_allowed(token, method, args, AllowAll())
            with self.assertRaises(DailyGuardViolation):
                guard._gateway.invoke(method + "()", args)
            with self.assertRaises(DailyGuardViolation):
                guard.dynamic_call(method + "()", *args)
        reached = [sig.split("(", 1)[0] for sig, _ in ocx.calls]
        self.assertFalse(any(name.startswith("SendOrder") for name in reached))

    def test_d97_raw_ocx_accessor_blocked(self) -> None:
        ocx = FakeKiwoomOCX()
        collector = self._make_collector(ocx)
        for obj in (collector, collector.guard, collector.guard._gateway):
            names = [name.lower() for name in dir(obj)]
            self.assertFalse(any(name in names for name in ("get_ocx", "raw_ocx", "ocx", "_ocx", "_token")))
        self.assertIs(daily_guard._VAULT[next(k for k, v in daily_guard._VAULT.items() if v is ocx)], ocx)

    def test_d97_response_stock_code_match_mismatch_and_missing(self) -> None:
        matched = parse_opt10081_rows(
            [_make_row("20261218", code="A005930")],
            requested_stock_code="005930",
            fetch_timestamp="t",
            request_id="r1",
        )
        self.assertEqual(matched[0].stock_code, "005930")
        self.assertEqual(matched[0].fetch_status, "OK")
        self.assertEqual(matched[0].raw_fields["종목코드"], "A005930")

        mismatched = parse_opt10081_rows(
            [_make_row("20261218", code="000660")],
            requested_stock_code="005930",
            fetch_timestamp="t",
            request_id="r2",
        )
        self.assertEqual(mismatched[0].stock_code, "000660")
        self.assertEqual(mismatched[0].fetch_status, "PARSE_ERROR")
        self.assertTrue(any("RESPONSE_STOCK_CODE_MISMATCH" in err for err in mismatched[0].parse_errors))

        missing = parse_opt10081_rows(
            [_make_row("20261218", code="")],
            requested_stock_code="005930",
            fetch_timestamp="t",
            request_id="r3",
        )
        self.assertEqual(missing[0].stock_code, "")
        self.assertNotEqual(missing[0].stock_code, "005930")
        self.assertEqual(missing[0].fetch_status, "PARSE_ERROR")
        self.assertIn("MISSING_RESPONSE_STOCK_CODE", missing[0].parse_errors)

    def test_d97_bad_rows_stay_out_of_daily_bars_and_raw_is_kept(self) -> None:
        cases = [
            [_make_row("20261218", code="000660")],
            [_make_row("20261218", code="")],
            [_make_row("20261218", high_p="69000", low_p="71000")],
            [_make_row("20261218", volume="")],
        ]
        for index, rows in enumerate(cases):
            self.root = Path(self._tmp.name) / f"daily_bars_case_{index}"
            self.protected = Path(self._tmp.name) / f"protected_case_{index}"
            self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name + f"_{index}"
            ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": rows}])
            col = self._make_collector(ocx)
            res = col.collect_stock("005930", "20261218")
            self.assertEqual(res.status, "PARSE_ERROR")
            self.assertEqual(col.storage.fetch_bars("005930"), [])
            self.assertGreaterEqual(len(col.storage.fetch_quarantine()), 1)
            self.assertEqual(col.storage.count_raw_responses(), 1)
            raw = col.storage.raw_jsonl_path.read_text(encoding="utf-8")
            self.assertIn('"rows"', raw)
            self.assertEqual(col.storage.fetch_bars(), [])
            delete_test_registry_key(self.registry_key)

    def test_d97_tr_correlation_rejects_mismatch_and_late_response(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        col = self._make_collector(ocx, tr_timeout_sec=0.05)
        col._pending_tr = {
            "request_id": "req-a",
            "expected_rq_name": "주식일봉차트조회",
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7101",
            "received": False,
            "rows": [],
        }
        col._on_receive_tr_data("7102", "주식일봉차트조회", "opt10081", "x", "0")
        self.assertFalse(col._pending_tr["received"])
        col._on_receive_tr_data("7101", "다른요청", "opt10081", "x", "0")
        self.assertFalse(col._pending_tr["received"])
        col._on_receive_tr_data("7101", "주식일봉차트조회", "opt10080", "x", "0")
        self.assertFalse(col._pending_tr["received"])
        audit = col._tr_audit_path.read_text(encoding="utf-8")
        self.assertIn("SCREEN_NO", audit)
        self.assertIn("RQ_NAME", audit)
        self.assertIn("TR_CODE", audit)

        col._discard_pending("TIMEOUT")
        col._pending_tr = {
            "request_id": "req-b",
            "expected_rq_name": "주식일봉차트조회",
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7103",
            "received": False,
            "rows": [],
        }
        col._on_receive_tr_data("7101", "주식일봉차트조회", "opt10081", "x", "0")
        self.assertFalse(col._pending_tr["received"])
        self.assertEqual(col._pending_tr["request_id"], "req-b")

    def test_d97_monotonic_timeout_ignores_wall_clock_jumps(self) -> None:
        ocx = FakeKiwoomOCX()
        col = self._make_collector(ocx, tr_timeout_sec=1.0)
        col._pending_tr = {
            "request_id": "req-mono",
            "expected_rq_name": "주식일봉차트조회",
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7101",
            "received": False,
            "rows": [],
        }

        def pump_wall_forward(_sec: float) -> None:
            self.clock.advance_wall_only(5.0)
            self.clock.advance_mono_only(0.2)

        col._pump_events = pump_wall_forward
        self.assertFalse(col._wait_for_tr_response(1.0))
        self.assertIsNone(col._pending_tr)

        col._pending_tr = {
            "request_id": "req-back",
            "expected_rq_name": "주식일봉차트조회",
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7102",
            "received": False,
            "rows": [],
        }

        def pump_wall_back(_sec: float) -> None:
            self.clock.rewind_wall(30.0)
            self.clock.advance_mono_only(0.2)

        col._pump_events = pump_wall_back
        start_mono = self.clock.mono_ms()
        self.assertFalse(col._wait_for_tr_response(1.0))
        self.assertGreaterEqual(self.clock.mono_ms() - start_mono, 1000)
        self.assertIsNone(col._pending_tr)

    def test_d97_real_windows_process_scanner_result_is_not_rewritten(self) -> None:
        report = scan_windows_processes()
        self.assertIn(report["status"], ("CLEAN", "UNKNOWN", "MAIN_PY", "KOA_STUDIO", "OTHER_OCX"))
        self.assertGreaterEqual(int(report["examined_pid_count"]), 1)
        self.assertGreaterEqual(int(report["inspected_pid_count"]), 0)
        self.assertGreaterEqual(int(report["unknown_pid_count"]), 0)
        self.assertIn("started_at", report)
        self.assertIn("ended_at", report)
        self.assertFalse(report["ocx_initialized"])
        self.assertFalse(report["login_attempted"])
        if int(report["unknown_pid_count"]) > 0:
            self.assertEqual(report["status"], "UNKNOWN")
            self.assertFalse(any(str(rule).startswith("CLEAN_BASIS:") for rule in report["rules"]))
        status, rules, evidence = classify_process_snapshot(
            [{"pid": 8, "name": "System", "path": "", "cmdline": "", "modules": None, "inspect_error": "Access is denied"}],
            self_pid=1,
        )
        self.assertEqual(status, "UNKNOWN")
        self.assertTrue(any(str(rule).startswith("UNINSPECTABLE:") for rule in rules))
        self.assertEqual(evidence["unknown_pid_count"], 1)


class DailyCollectorD971Tests(_CollectorFixture, unittest.TestCase):
    def test_d971_allowall_gate_cannot_bypass_commrq_or_budget(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._guard(ocx)
        guard.arm_mock_session()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        token = next(key for key, value in daily_guard._VAULT.items() if value is ocx)
        journal_before = guard._budget.journal_path.read_text(encoding="utf-8")

        class AllowAll:
            def authorize(self, method: str, args: tuple) -> None:
                del method, args

        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(
                token,
                "CommRqData",
                (daily_guard.make_rq_name("req-bypass"), "opt10081", 0, "7101"),
                AllowAll(),
            )
        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(
                token,
                "CommRqData",
                (daily_guard.make_rq_name("req-bypass"), "opt10081", 0, "7101"),
            )
        self.assertNotIn("CommRqData", [sig.split("(", 1)[0] for sig, _ in ocx.calls])
        journal_after = guard._budget.journal_path.read_text(encoding="utf-8")
        self.assertEqual(journal_after, journal_before)
        self.assertNotIn("TR_INTENT", journal_after)

        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(token, "SendOrder", ("x",), AllowAll())
        self.assertNotIn("SendOrder", [sig.split("(", 1)[0] for sig, _ in ocx.calls])

    def test_d971_ohlc_cases_are_not_saved_as_normal_bars(self) -> None:
        cases = [
            _make_row("20261218", open_p="70000", high_p="71000", low_p="69000", close_p="72000"),
            _make_row("20261218", open_p="70000", high_p="73000", low_p="71000", close_p="72000"),
        ]
        for index, row in enumerate(cases):
            self.root = Path(self._tmp.name) / f"ohlc_case_{index}"
            self.protected = Path(self._tmp.name) / f"ohlc_protected_{index}"
            self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name + f"_ohlc_{index}"
            ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [row]}])
            col = self._make_collector(ocx)
            res = col.collect_stock("005930", "20261218")
            self.assertEqual(res.status, "PARSE_ERROR")
            self.assertEqual(col.storage.fetch_bars(), [])
            quarantined = col.storage.fetch_quarantine()
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(quarantined[0]["reason"], "PRICE_ANOMALY")
            delete_test_registry_key(self.registry_key)

    def test_d971_late_response_does_not_complete_next_request_even_if_screen_reused(self) -> None:
        ocx = FakeKiwoomOCX()
        col = self._make_collector(ocx)
        rq_a = daily_guard.make_rq_name("req-a")
        rq_b = daily_guard.make_rq_name("req-b")
        col._pending_tr = {
            "request_id": "req-a",
            "expected_rq_name": rq_a,
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7101",
            "received": False,
            "rows": [],
        }
        col._discard_pending("TIMEOUT")
        self.assertIn(rq_a, col._discarded_rq_names)
        col._pending_tr = {
            "request_id": "req-b",
            "expected_rq_name": rq_b,
            "expected_tr_code": "opt10081",
            "expected_screen_no": "7101",
            "received": False,
            "rows": [],
        }
        col._on_receive_tr_data("7101", rq_a, "opt10081", "x", "0")
        self.assertFalse(col._pending_tr["received"])
        self.assertEqual(col._pending_tr["request_id"], "req-b")
        audit = col._tr_audit_path.read_text(encoding="utf-8")
        self.assertIn("DISCARDED_RQ_NAME", audit)

    def test_d971_screen_pool_does_not_reuse_and_exhausts(self) -> None:
        ocx = FakeKiwoomOCX()
        guard = self._guard(ocx)
        seen = [guard.allocate_screen_no() for _ in range(50)]
        self.assertEqual(len(set(seen)), 50)
        with self.assertRaises(DailyGuardViolation) as caught:
            guard.allocate_screen_no()
        self.assertIn("SCREEN_POOL_EXHAUSTED", str(caught.exception))


class DailyCollectorD972Tests(_CollectorFixture, unittest.TestCase):
    def _ready_guard(self, ocx: FakeKiwoomOCX) -> DailyBarGuard:
        budget = self._open_budget(
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=100,
            min_interval_sec=0.0,
        )
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        return guard

    def _issue(self, guard: DailyBarGuard, request_id: str, screen_no: Optional[str] = None) -> str:
        kwargs = {
            "request_id": request_id,
            "rq_name": "주식일봉차트조회",
            "tr_code": "opt10081",
            "prev_next": 0,
            "call_class": "INITIAL",
        }
        if screen_no is not None:
            kwargs["screen_no"] = screen_no
        _ret, used = guard.comm_rq_opt10081(**kwargs)
        if guard.tr_state == "WAITING_RESPONSE":
            guard.process_tr_response(used, guard._gateway._active_rq_name, "opt10081")
        guard._budget.record_result(request_id=request_id, fetch_status="OK", comm_rq_return=0)
        self.clock.advance(1.1)
        return used

    def _intent_count(self, guard: DailyBarGuard) -> int:
        text = guard._budget.journal_path.read_text(encoding="utf-8")
        return text.count("TR_INTENT")

    def _commrq_count(self, ocx: FakeKiwoomOCX) -> int:
        return sum(1 for sig, _args in ocx.calls if sig.startswith("CommRqData"))

    def test_d972_case_a_reuse_7101_after_7102_is_blocked(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]} for _ in range(3)])
        guard = self._ready_guard(ocx)
        self.assertEqual(self._issue(guard, "req-a1", "7101"), "7101")
        self.assertEqual(self._issue(guard, "req-a2", "7102"), "7102")
        before_intents = self._intent_count(guard)
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-a3",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
                screen_no="7101",
            )
        self.assertEqual(self._commrq_count(ocx), 2)
        self.assertEqual(self._intent_count(guard), before_intents)

    def test_d972_case_b_reuse_after_three_screens_is_blocked(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]} for _ in range(4)])
        guard = self._ready_guard(ocx)
        for index, screen in enumerate(("7101", "7102", "7103"), start=1):
            self._issue(guard, f"req-b{index}", screen)
        before_intents = self._intent_count(guard)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.issue_opt10081(
                request_id="req-b4",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
                screen_no="7101",
            )
        self.assertEqual(self._commrq_count(ocx), 3)
        self.assertEqual(self._intent_count(guard), before_intents)

    def test_d972_case_c_pool_exhaustion_blocks_before_budget(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]} for _ in range(51)])
        guard = self._ready_guard(ocx)
        for index in range(50):
            self._issue(guard, f"req-c{index}")
        before_intents = self._intent_count(guard)
        before_calls = self._commrq_count(ocx)
        with self.assertRaises(DailyGuardViolation) as caught:
            guard.comm_rq_opt10081(
                request_id="req-c51",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
        self.assertIn("SCREEN_POOL_EXHAUSTED", str(caught.exception))
        self.assertEqual(self._commrq_count(ocx), before_calls)
        self.assertEqual(self._intent_count(guard), before_intents)

    def test_d972_case_d_guard_and_gateway_reuse_paths_blocked(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]} for _ in range(3)])
        guard = self._ready_guard(ocx)
        self._issue(guard, "req-d1", "7101")
        self._issue(guard, "req-d2", "7102")
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-d3",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="RETRY",
                screen_no="7101",
            )
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.issue_opt10081(
                request_id="req-d4",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="RETRY",
                screen_no="7102",
            )
        self.assertEqual(self._commrq_count(ocx), 2)

    def test_d972_shutdown_releases_vault_and_refuses_active_tr(self) -> None:
        baseline = len(daily_guard._VAULT)
        held = []
        for index in range(5):
            ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
            guard = self._ready_guard(ocx)
            held.append(ocx)
            self.assertTrue(any(value is ocx for value in daily_guard._VAULT.values()))
            guard.comm_rq_opt10081(
                request_id=f"req-d972-shutdown-{index}",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="INITIAL",
            )
            self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
            with self.assertRaises(DailyGuardViolation):
                guard.shutdown()
            self.assertTrue(any(value is ocx for value in daily_guard._VAULT.values()))
            guard.timeout_tr_request()
            guard._budget.record_result(
                request_id=f"req-d972-shutdown-{index}",
                fetch_status="TIMEOUT",
                comm_rq_return=0,
            )
            self.clock.advance(1.1)
            guard.shutdown()
            self.assertFalse(any(value is ocx for value in daily_guard._VAULT.values()))
            self.assertEqual(len(daily_guard._INTERNAL_GATES), len(daily_guard._VAULT))
        self.assertEqual(len(daily_guard._VAULT), baseline)
        self.assertEqual(len(held), 5)


class DailyCollectorD973Tests(_CollectorFixture, unittest.TestCase):
    def _ready(self, ocx: FakeKiwoomOCX, on_tr: Optional[Callable[..., Any]] = None, on_msg: Optional[Callable[..., Any]] = None) -> DailyBarGuard:
        budget = self._open_budget(
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
            min_interval_sec=0.0,
        )
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        guard.bind_events(on_tr or (lambda *args: None), on_msg or (lambda *args: None))
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        return guard

    def _vault_holds(self, ocx: FakeKiwoomOCX) -> bool:
        return any(value is ocx for value in daily_guard._VAULT.values())

    def test_d973_async_wait_refuses_shutdown_until_timeout(self) -> None:
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "timeout": True},
                {"ret": 0, "timeout": True},
            ]
        )
        guard = self._ready(ocx)
        self.assertEqual(guard.tr_state, "IDLE")
        gates_before = len(daily_guard._INTERNAL_GATES)
        guard.comm_rq_opt10081(
            request_id="req-wait",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        self.assertEqual(sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData")), 1)
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        with self.assertRaises(DailyGuardViolation):
            guard.shutdown()
        self.assertTrue(self._vault_holds(ocx))
        self.assertEqual(len(daily_guard._INTERNAL_GATES), gates_before)
        old_rq = daily_guard.make_rq_name("req-wait")
        guard.timeout_tr_request(old_rq)
        self.assertEqual(guard.tr_state, "IDLE")
        self.assertIn(old_rq, guard._gateway._discarded_rq_names)
        self.assertIsNone(guard._gateway._active_rq_name)
        guard._budget.record_result(request_id="req-wait", fetch_status="TIMEOUT", comm_rq_return=0)
        self.clock.advance(1.1)
        guard.comm_rq_opt10081(
            request_id="req-next",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="RETRY",
        )
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        self.assertNotEqual(guard._gateway._active_rq_name, old_rq)
        guard.timeout_tr_request(old_rq)
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        self.assertEqual(guard._gateway._active_rq_name, daily_guard.make_rq_name("req-next"))
        guard.process_tr_response(guard._gateway._last_screen_no, guard._gateway._active_rq_name, "opt10081")
        self.assertEqual(guard.tr_state, "IDLE")
        guard.shutdown()
        self.assertFalse(self._vault_holds(ocx))
        self.assertEqual(len(daily_guard._INTERNAL_GATES), len(daily_guard._VAULT))

    def test_d973_async_delayed_response_completes_then_allows_shutdown(self) -> None:
        rows = [_make_row("20261218")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        col = self._make_collector(ocx, tr_timeout_sec=2.0, min_interval_sec=0.0)
        observed = {"waiting": False, "refused": False}

        def pump(_sec: float) -> None:
            self.assertEqual(col.guard.tr_state, "WAITING_RESPONSE")
            observed["waiting"] = True
            with self.assertRaises(DailyGuardViolation):
                col.shutdown()
            observed["refused"] = True
            self.assertTrue(self._vault_holds(ocx))
            pending = col._pending_tr
            self.assertIsNotNone(pending)
            ocx._current_rows = list(rows)
            ocx.OnReceiveTrData.emit(
                pending["expected_screen_no"],
                pending["expected_rq_name"],
                "opt10081",
                "주식일봉차트조회",
                "0",
            )

        col._pump_events = pump
        res = col.collect_stock("005930", "20261218")
        self.assertTrue(observed["waiting"])
        self.assertTrue(observed["refused"])
        self.assertEqual(res.status, "OK")
        self.assertEqual(col.guard.tr_state, "IDLE")
        col.shutdown()
        self.assertFalse(self._vault_holds(ocx))

    def test_d973_timeout_then_late_response_does_not_attach_to_next_request(self) -> None:
        rows = [_make_row("20261218")]
        ocx = FakeKiwoomOCX(
            scripted_responses=[
                {"ret": 0, "timeout": True},
                {"ret": 0, "timeout": True},
            ]
        )
        col = self._make_collector(ocx, tr_timeout_sec=0.05, min_interval_sec=0.0)
        first = {"rq": None, "screen": None}

        def pump(_sec: float) -> None:
            pending = col._pending_tr
            if pending is None:
                return
            if first["rq"] is None:
                self.assertEqual(col.guard.tr_state, "WAITING_RESPONSE")
                with self.assertRaises(DailyGuardViolation):
                    col.shutdown()
                first["rq"] = pending["expected_rq_name"]
                first["screen"] = pending["expected_screen_no"]
                self.clock.advance(0.06)
                return
            self.assertEqual(col.guard.tr_state, "WAITING_RESPONSE")
            ocx._current_rows = list(rows)
            ocx.OnReceiveTrData.emit(first["screen"], first["rq"], "opt10081", "주식일봉차트조회", "0")
            self.assertFalse(col._pending_tr["received"])
            self.assertEqual(col._pending_tr["expected_rq_name"], pending["expected_rq_name"])
            ocx.OnReceiveTrData.emit(
                pending["expected_screen_no"],
                pending["expected_rq_name"],
                "opt10081",
                "주식일봉차트조회",
                "0",
            )

        col._pump_events = pump
        res = col.collect_stock("005930", "20261218", wait_for_budget=True)
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.attempts_used, 2)
        self.assertIn(first["rq"], col._discarded_rq_names)
        self.assertEqual(col.guard.tr_state, "IDLE")
        audit = col._tr_audit_path.read_text(encoding="utf-8")
        self.assertIn("DISCARDED_RQ_NAME", audit)
        col.shutdown()

    def test_d973_sync_response_returns_to_idle(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col = self._make_collector(ocx)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(col.guard.tr_state, "IDLE")
        col.shutdown()
        self.assertFalse(self._vault_holds(ocx))

    def test_d973_shutdown_disconnects_signals_and_stops_callbacks(self) -> None:
        baseline_vault = len(daily_guard._VAULT)
        baseline_gates = len(daily_guard._INTERNAL_GATES)
        hits = {"tr": 0, "msg": 0, "connect": 0}

        def on_tr(*_args: Any) -> None:
            hits["tr"] += 1

        def on_msg(*_args: Any) -> None:
            hits["msg"] += 1

        for _ in range(5):
            ocx = FakeKiwoomOCX()
            guard = self._ready(ocx, on_tr=on_tr, on_msg=on_msg)
            self.assertEqual(len(ocx.OnEventConnect._slots), 1)
            self.assertEqual(len(ocx.OnReceiveTrData._slots), 1)
            self.assertEqual(len(ocx.OnReceiveMsg._slots), 1)
            bound_tr = ocx.OnReceiveTrData._slots[0]
            bound_msg = ocx.OnReceiveMsg._slots[0]
            bound_connect = ocx.OnEventConnect._slots[0]
            guard.shutdown()
            self.assertEqual(ocx.OnEventConnect._slots, [])
            self.assertEqual(ocx.OnReceiveTrData._slots, [])
            self.assertEqual(ocx.OnReceiveMsg._slots, [])
            self.assertNotIn(bound_tr, ocx.OnReceiveTrData._slots)
            self.assertNotIn(bound_msg, ocx.OnReceiveMsg._slots)
            self.assertNotIn(bound_connect, ocx.OnEventConnect._slots)
            ocx.OnReceiveTrData.emit("7101", "주식일봉차트조회", "opt10081", "x", "0")
            ocx.OnReceiveMsg.emit("7101", "주식일봉차트조회", "opt10081", "ok")
            ocx.OnEventConnect.emit(0)
            self.assertEqual(hits, {"tr": 0, "msg": 0, "connect": 0})
            self.assertFalse(self._vault_holds(ocx))
            self.assertEqual(len(daily_guard._VAULT), baseline_vault)
            self.assertEqual(len(daily_guard._INTERNAL_GATES), baseline_gates)
        self.assertEqual(hits, {"tr": 0, "msg": 0, "connect": 0})

    def test_d973_disconnect_failure_does_not_count_as_shutdown(self) -> None:
        class StickySignal(FakeSignal):
            def disconnect(self, fn: Callable[..., Any]) -> None:
                raise RuntimeError("still connected")

        ocx = FakeKiwoomOCX()
        guard = self._ready(ocx)
        sticky = StickySignal()
        sticky._slots = list(ocx.OnReceiveTrData._slots)
        ocx.OnReceiveTrData = sticky
        with self.assertRaises(DailyGuardViolation):
            guard.shutdown()
        self.assertTrue(self._vault_holds(ocx))
        self.assertEqual(len(sticky._slots), 1)
        self.assertFalse(guard._gateway._closed)

    def test_d973_invalid_screen_formats_are_rejected_before_budget(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        guard = self._ready(ocx)
        before_screens = set(guard._gateway._consumed_screens) | set(guard._gateway._allocated_screens)
        before_intents = guard._budget.journal_path.read_text(encoding="utf-8").count("TR_INTENT")
        for bad in ("07101", "7101 ", "7101.0", "７１０１", "-7101", "710"):
            with self.assertRaises(DailyGuardViolation):
                guard.comm_rq_opt10081(
                    request_id="req-bad-" + bad,
                    rq_name="주식일봉차트조회",
                    tr_code="opt10081",
                    prev_next=0,
                    call_class="INITIAL",
                    screen_no=bad,
                )
        self.assertEqual(sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData")), 0)
        self.assertEqual(guard._budget.journal_path.read_text(encoding="utf-8").count("TR_INTENT"), before_intents)
        after_screens = set(guard._gateway._consumed_screens) | set(guard._gateway._allocated_screens)
        self.assertEqual(after_screens, before_screens)
        self.assertEqual(guard.tr_state, "IDLE")
        ret, used = guard.comm_rq_opt10081(
            request_id="req-ok-screen",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
            screen_no="7101",
        )
        self.assertEqual(ret, 0)
        self.assertEqual(used, "7101")
        guard.process_tr_response(used, guard._gateway._active_rq_name, "opt10081")


class PyQtKiwoomOCX(FakeKiwoomOCX):
    """Fake OCX surface backed by real PyQt5 signals. Does not create QAxWidget."""

    def __init__(self, **kwargs: Any) -> None:
        from PyQt5.QtCore import QObject, pyqtSignal

        class _Bridge(QObject):
            OnEventConnect = pyqtSignal(int)
            OnReceiveTrData = pyqtSignal(str, str, str, str, str)
            OnReceiveMsg = pyqtSignal(str, str, str, str)

        super().__init__(**kwargs)
        self._qt = _Bridge()
        self.OnEventConnect = self._qt.OnEventConnect
        self.OnReceiveTrData = self._qt.OnReceiveTrData
        self.OnReceiveMsg = self._qt.OnReceiveMsg

    def receivers_of(self, signal_name: str) -> int:
        signal = getattr(self._qt, signal_name)
        return int(self._qt.receivers(signal))


class DailyCollectorD974Tests(_CollectorFixture, unittest.TestCase):
    def _ready(self, ocx: FakeKiwoomOCX) -> DailyBarGuard:
        budget = self._open_budget(
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
            min_interval_sec=0.0,
        )
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        guard.bind_events(lambda *args: None, lambda *args: None)
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        return guard

    def _vault_holds(self, ocx: Any) -> bool:
        return any(value is ocx for value in daily_guard._VAULT.values())

    def _commrq_count(self, ocx: FakeKiwoomOCX) -> int:
        return sum(1 for sig, _args in ocx.calls if sig.startswith("CommRqData"))

    def _assert_processing_failure(self, col: DailyBarCollector, ocx: FakeKiwoomOCX, res: Any) -> None:
        self.assertEqual(res.status, "RESPONSE_PROCESSING_FAILED")
        self.assertEqual(res.attempts_used, 1)
        self.assertEqual(col.guard.tr_state, "BLOCKED")
        self.assertEqual(col.guard.last_response_result, "RESPONSE_PROCESSING_FAILED")
        self.assertIsNotNone(col._pending_tr)
        self.assertTrue(col._pending_tr.get("callback_error"))
        self.assertFalse(col._pending_tr.get("received"))
        self.assertEqual(col.storage.fetch_bars(), [])
        self.assertEqual(self._commrq_count(ocx), 1)
        journal = col.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("RESPONSE_PROCESSING_FAILED", journal)
        audit = col._tr_audit_path.read_text(encoding="utf-8")
        self.assertIn("RESPONSE_PROCESSING_FAILED", audit)
        self.assertIn(col._pending_tr["request_id"], audit)
        retry = col.collect_stock("005930", "20261218")
        self.assertEqual(retry.status, "RESPONSE_PROCESSING_FAILED")
        self.assertEqual(self._commrq_count(ocx), 1)
        with self.assertRaises(DailyGuardViolation):
            col.guard.comm_rq_opt10081(
                request_id="req-after-fail",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="RETRY",
            )
        self.assertEqual(self._commrq_count(ocx), 1)

    def test_d974_get_repeat_cnt_failure_is_not_completed(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        ocx.fail_repeat_cnt = True
        col = self._make_collector(ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self._assert_processing_failure(col, ocx, res)

    def test_d974_first_get_comm_data_failure_is_not_completed(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218"), _make_row("20261217")]}])
        ocx.fail_comm_data_at = 0
        col = self._make_collector(ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self._assert_processing_failure(col, ocx, res)

    def test_d974_mid_get_comm_data_failure_is_not_completed(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218"), _make_row("20261217")]}])
        ocx.fail_comm_data_at = 1
        col = self._make_collector(ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self._assert_processing_failure(col, ocx, res)
        self.assertNotEqual(col.guard.tr_state, "IDLE")

    def test_d974_async_processing_failure_stops_wait_and_blocks(self) -> None:
        rows = [_make_row("20261218"), _make_row("20261217")]
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        ocx.fail_comm_data_at = 1
        col = self._make_collector(ocx, tr_timeout_sec=2.0, min_interval_sec=0.0)

        def pump(_sec: float) -> None:
            pending = col._pending_tr
            ocx._current_rows = list(rows)
            ocx.OnReceiveTrData.emit(
                pending["expected_screen_no"],
                pending["expected_rq_name"],
                "opt10081",
                "주식일봉차트조회",
                "0",
            )

        col._pump_events = pump
        res = col.collect_stock("005930", "20261218")
        self._assert_processing_failure(col, ocx, res)

    def test_d974_blocked_shutdown_keeps_vault_and_gate(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        ocx.fail_repeat_cnt = True
        col = self._make_collector(ocx, min_interval_sec=0.0)
        col.collect_stock("005930", "20261218")
        gates_before = len(daily_guard._INTERNAL_GATES)
        with self.assertRaises(DailyGuardViolation):
            col.shutdown()
        self.assertTrue(self._vault_holds(ocx))
        self.assertEqual(len(daily_guard._INTERNAL_GATES), gates_before)
        self.assertEqual(col.guard.tr_state, "BLOCKED")
        with self.assertRaises(DailyGuardViolation):
            col.guard.arm_mock_session()
        with self.assertRaises(DailyGuardViolation):
            col.guard.connect()

    def test_d974_waiting_shutdown_refused_and_success_shutdown_allowed(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        guard = self._ready(ocx)
        guard.comm_rq_opt10081(
            request_id="req-wait-d974",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        with self.assertRaises(DailyGuardViolation):
            guard.shutdown()
        self.assertTrue(self._vault_holds(ocx))
        guard.timeout_tr_request()
        self.assertEqual(guard.tr_state, "IDLE")
        self.assertEqual(guard.last_response_result, "RESPONSE_TIMEOUT")
        guard._budget.record_result(request_id="req-wait-d974", fetch_status="TIMEOUT", comm_rq_return=0)
        self.clock.advance(2.0)
        guard.shutdown()
        self.assertFalse(self._vault_holds(ocx))

        ocx_ok = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col = self._make_collector(ocx_ok, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(col.guard.tr_state, "IDLE")
        self.assertEqual(col.guard.last_response_result, "RESPONSE_OK")
        col.shutdown()
        self.assertFalse(self._vault_holds(ocx_ok))

    def test_d974_invalid_response_does_not_complete_or_change_pending(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        col = self._make_collector(ocx, tr_timeout_sec=2.0, min_interval_sec=0.0)
        observed = {}

        def pump(_sec: float) -> None:
            pending = col._pending_tr
            observed["request_id"] = pending["request_id"]
            ocx.OnReceiveTrData.emit("7199", pending["expected_rq_name"], "opt10081", "주식일봉차트조회", "0")
            self.assertFalse(pending["received"])
            self.assertEqual(col._pending_tr["request_id"], observed["request_id"])
            self.assertEqual(col.guard.tr_state, "WAITING_RESPONSE")
            with self.assertRaises(DailyGuardViolation):
                col.shutdown()
            col.guard.timeout_tr_request(pending["expected_rq_name"])
            col._pending_tr["received"] = True
            col._pending_tr["rows"] = []
            col._pending_tr["repeat_cnt"] = 0
            col._pending_tr["prev_next"] = "0"

        col._pump_events = pump
        col.collect_stock("005930", "20261218")
        self.assertEqual(col.guard.tr_state, "IDLE")

    def test_d974_idle_completed_and_timed_out_responses_are_rejected(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}, {"ret": 0, "timeout": True}])
        guard = self._ready(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._enter_tr_response("opt10081", "주식일봉차트조회_deadbeef", "7101")
        self.assertEqual(guard.tr_state, "IDLE")
        _ret, screen = guard.comm_rq_opt10081(
            request_id="req-complete",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        rq_name = guard._gateway._active_rq_name
        guard._enter_tr_response("opt10081", rq_name, screen)
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")
        cnt = guard.get_repeat_cnt("opt10081", rq_name)
        for index in range(cnt):
            for field_name in KOA_OUTPUT_FIELDS:
                guard.get_comm_data("opt10081", rq_name, index, field_name)
        guard._exit_tr_response()
        guard._complete_tr_request()
        self.assertEqual(guard.tr_state, "IDLE")
        with self.assertRaises(DailyGuardViolation):
            guard._enter_tr_response("opt10081", rq_name, screen)
        guard._budget.record_result(request_id="req-complete", fetch_status="OK", comm_rq_return=0)
        self.clock.advance(1.1)
        _ret, screen = guard.comm_rq_opt10081(
            request_id="req-timeout",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="RETRY",
        )
        old_rq = daily_guard.make_rq_name("req-timeout")
        guard.timeout_tr_request(old_rq)
        self.assertEqual(guard.tr_state, "IDLE")
        with self.assertRaises(DailyGuardViolation):
            guard._enter_tr_response("opt10081", old_rq, screen)
        self.assertIn(old_rq, guard._gateway._discarded_rq_names)

    def test_d974_sync_and_async_state_transitions(self) -> None:
        seen = []
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col = self._make_collector(ocx, min_interval_sec=0.0)
        original = col._on_receive_tr_data

        def wrapped(*args: Any) -> None:
            seen.append(col.guard.tr_state)
            original(*args)
            seen.append(col.guard.tr_state)

        ocx.OnReceiveTrData._slots = []
        col.guard.bind_events(wrapped, col._on_receive_msg)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(seen[0], "SENDING")
        self.assertEqual(seen[-1], "IDLE")
        self.assertEqual(col.guard.last_response_result, "RESPONSE_OK")
        self.clock.advance(2.0)

        rows = [_make_row("20261218")]
        ocx2 = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "timeout": True}])
        col2 = self._make_collector(ocx2, tr_timeout_sec=2.0, min_interval_sec=0.0)
        states = []

        def pump(_sec: float) -> None:
            states.append(col2.guard.tr_state)
            pending = col2._pending_tr
            ocx2._current_rows = list(rows)
            ocx2.OnReceiveTrData.emit(
                pending["expected_screen_no"],
                pending["expected_rq_name"],
                "opt10081",
                "주식일봉차트조회",
                "0",
            )
            states.append(col2.guard.tr_state)

        col2._pump_events = pump
        res2 = col2.collect_stock("005930", "20261218")
        self.assertEqual(res2.status, "OK")
        self.assertEqual(states[0], "WAITING_RESPONSE")
        self.assertEqual(states[-1], "IDLE")

    def test_d974_pyqt_signal_connect_disconnect_and_no_accumulation(self) -> None:
        from PyQt5.QtCore import QCoreApplication

        app = QCoreApplication.instance()
        if app is None:
            app = QCoreApplication([])
        baseline_vault = len(daily_guard._VAULT)
        baseline_gates = len(daily_guard._INTERNAL_GATES)
        hits = {"tr": 0, "msg": 0, "connect": 0}

        def on_tr(*_args: Any) -> None:
            hits["tr"] += 1

        def on_msg(*_args: Any) -> None:
            hits["msg"] += 1

        for _ in range(5):
            ocx = PyQtKiwoomOCX()
            guard = self._guard(ocx)
            guard.arm_mock_session()
            guard.bind_events(on_tr, on_msg)
            self.assertGreaterEqual(ocx.receivers_of("OnEventConnect"), 1)
            self.assertGreaterEqual(ocx.receivers_of("OnReceiveTrData"), 1)
            self.assertGreaterEqual(ocx.receivers_of("OnReceiveMsg"), 1)
            ocx.OnReceiveTrData.emit("7101", "주식일봉차트조회", "opt10081", "x", "0")
            ocx.OnReceiveMsg.emit("7101", "주식일봉차트조회", "opt10081", "ok")
            self.assertEqual(hits["tr"], 1)
            self.assertEqual(hits["msg"], 1)
            guard.shutdown()
            self.assertEqual(ocx.receivers_of("OnEventConnect"), 0)
            self.assertEqual(ocx.receivers_of("OnReceiveTrData"), 0)
            self.assertEqual(ocx.receivers_of("OnReceiveMsg"), 0)
            ocx.OnReceiveTrData.emit("7101", "주식일봉차트조회", "opt10081", "x", "0")
            ocx.OnReceiveMsg.emit("7101", "주식일봉차트조회", "opt10081", "ok")
            ocx.OnEventConnect.emit(0)
            self.assertEqual(hits["tr"], 1)
            self.assertEqual(hits["msg"], 1)
            hits["tr"] = 0
            hits["msg"] = 0
            self.assertFalse(self._vault_holds(ocx))
            self.assertEqual(len(daily_guard._VAULT), baseline_vault)
            self.assertEqual(len(daily_guard._INTERNAL_GATES), baseline_gates)
        self.assertIsNotNone(app)

    def test_d974_pyqt_disconnect_failure_refuses_shutdown(self) -> None:
        from PyQt5.QtCore import QCoreApplication

        if QCoreApplication.instance() is None:
            QCoreApplication([])

        class FailingDisconnect:
            def __init__(self, real: Any) -> None:
                self._real = real

            def connect(self, slot: Any) -> None:
                self._real.connect(slot)

            def disconnect(self, slot: Any) -> None:
                raise RuntimeError("pyqt disconnect failed")

            def emit(self, *args: Any) -> None:
                self._real.emit(*args)

        ocx = PyQtKiwoomOCX()
        guard = self._guard(ocx)
        guard.arm_mock_session()
        guard.bind_events(lambda *args: None, lambda *args: None)
        ocx.OnReceiveTrData = FailingDisconnect(ocx._qt.OnReceiveTrData)
        with self.assertRaises(DailyGuardViolation):
            guard.shutdown()
        self.assertTrue(self._vault_holds(ocx))
        self.assertFalse(guard._gateway._closed)
        self.assertGreaterEqual(ocx.receivers_of("OnReceiveTrData"), 1)


class DailyCollectorD975Tests(_CollectorFixture, unittest.TestCase):
    def _ready_waiting(self, rows: Optional[List[Dict[str, str]]] = None) -> Tuple[FakeKiwoomOCX, DailyBarGuard, str, str]:
        payload = list(rows or [_make_row("20261218"), _make_row("20261217")])
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": payload}])
        budget = self._open_budget(
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
            min_interval_sec=0.0,
        )
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        guard.bind_events(lambda *args: None, lambda *args: None)
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        _ret, screen = guard.comm_rq_opt10081(
            request_id="req-d975",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        return ocx, guard, screen, str(guard._gateway._active_rq_name)

    def _read_all(self, guard: DailyBarGuard, rq_name: str, row_count: int) -> None:
        for index in range(row_count):
            for field_name in KOA_OUTPUT_FIELDS:
                guard.get_comm_data("opt10081", rq_name, index, field_name)

    def test_d975_rq_name_identity_is_required(self) -> None:
        _ocx, guard, screen, rq_name = self._ready_waiting()
        with self.assertRaises(TypeError):
            guard._enter_tr_response("opt10081")  # type: ignore[misc]
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.enter_tr_response("opt10081", "", screen)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.enter_tr_response("opt10081", "주식일봉차트조회_ffffffff", screen)
        self.assertEqual(guard.tr_state, "WAITING_RESPONSE")
        guard._enter_tr_response("opt10081", rq_name, screen)
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")
        guard.timeout_tr_request(rq_name)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.enter_tr_response("opt10081", rq_name, screen)
        self.assertIn(rq_name, guard._gateway._discarded_rq_names)

    def test_d975_complete_requires_full_extraction(self) -> None:
        _ocx, guard, screen, rq_name = self._ready_waiting()
        guard._enter_tr_response("opt10081", rq_name, screen)
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")

        cnt = guard.get_repeat_cnt("opt10081", rq_name)
        self.assertEqual(cnt, 2)
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()
        self.assertNotEqual(guard.tr_state, "IDLE")

        self._read_all(guard, rq_name, 1)
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()
        self.assertNotEqual(guard.tr_state, "IDLE")

        guard.get_comm_data("opt10081", rq_name, 1, KOA_OUTPUT_FIELDS[0])
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()
        self.assertNotEqual(guard.tr_state, "IDLE")

        for field_name in KOA_OUTPUT_FIELDS[1:3]:
            guard.get_comm_data("opt10081", rq_name, 1, field_name)
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")
        with self.assertRaises(DailyGuardViolation):
            guard.shutdown()

        for field_name in KOA_OUTPUT_FIELDS[3:]:
            guard.get_comm_data("opt10081", rq_name, 1, field_name)
        guard._complete_tr_request()
        self.assertEqual(guard.tr_state, "IDLE")
        self.assertEqual(guard.last_response_result, "RESPONSE_OK")
        with self.assertRaises(DailyGuardViolation):
            guard._complete_tr_request()

    def test_d975_empty_string_fields_are_successful_reads(self) -> None:
        row = _make_row("20261218")
        row["종목정보"] = ""
        row["수정주가이벤트"] = ""
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [row]}])
        col = self._make_collector(ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(col.guard.tr_state, "IDLE")
        self.assertEqual(col.guard.last_response_result, "RESPONSE_OK")
        raw_lines = col.storage.raw_jsonl_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), 1)
        payload = json.loads(raw_lines[0])
        self.assertEqual(payload["rows"][0]["종목정보"], "")
        self.assertEqual(payload["rows"][0]["수정주가이벤트"], "")
        bars = col.storage.fetch_bars()
        self.assertEqual(len(bars), 1)

    def test_d975_comm_data_exception_blocks_complete_and_new_tr(self) -> None:
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218"), _make_row("20261217")]}])
        ocx.fail_comm_data_at = 1
        col = self._make_collector(ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "RESPONSE_PROCESSING_FAILED")
        self.assertEqual(col.guard.tr_state, "BLOCKED")
        self.assertEqual(col.storage.fetch_bars(), [])
        with self.assertRaises(DailyGuardViolation):
            col.guard._complete_tr_request()
        with self.assertRaises(DailyGuardViolation):
            col.shutdown()
        before = sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData"))
        retry = col.collect_stock("005930", "20261218")
        self.assertEqual(retry.status, "RESPONSE_PROCESSING_FAILED")
        after = sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData"))
        self.assertEqual(after, before)
        self.assertEqual(before, 1)


class DailyCollectorD976Tests(_CollectorFixture, unittest.TestCase):
    def _ready_processing(
        self, rows: Optional[List[Dict[str, str]]] = None
    ) -> Tuple[FakeKiwoomOCX, DailyBarGuard, str, str]:
        payload = list(rows or [_make_row("20261218"), _make_row("20261217")])
        ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": payload}])
        budget = self._open_budget(
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
            min_interval_sec=0.0,
        )
        guard = self._guard(ocx, budget)
        guard.arm_mock_session()
        guard.bind_events(lambda *args: None, lambda *args: None)
        guard.set_input_value("종목코드", "005930")
        guard.set_input_value("기준일자", "20261218")
        guard.set_input_value("수정주가구분", "1")
        _ret, screen = guard.comm_rq_opt10081(
            request_id="req-d976",
            rq_name="주식일봉차트조회",
            tr_code="opt10081",
            prev_next=0,
            call_class="INITIAL",
        )
        rq_name = str(guard._gateway._active_rq_name)
        guard._enter_tr_response("opt10081", rq_name, screen)
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")
        return ocx, guard, screen, rq_name

    def _read_calls(self, ocx: FakeKiwoomOCX) -> List[Tuple[str, Tuple[Any, ...]]]:
        return [
            (sig, args)
            for sig, args in ocx.calls
            if sig.startswith("GetRepeatCnt") or sig.startswith("GetCommData")
        ]

    def _token_for(self, ocx: FakeKiwoomOCX) -> str:
        return next(key for key, value in daily_guard._VAULT.items() if value is ocx)

    def _assert_no_untracked_reads(self, ocx: FakeKiwoomOCX, before: List[Tuple[str, Tuple[Any, ...]]]) -> None:
        self.assertEqual(self._read_calls(ocx), before)

    def _read_all(self, guard: DailyBarGuard, rq_name: str, row_count: int) -> None:
        for index in range(row_count):
            for field_name in KOA_OUTPUT_FIELDS:
                guard.get_comm_data("opt10081", rq_name, index, field_name)

    def test_d976_invoke_get_repeat_cnt_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke("GetRepeatCnt(QString, QString)", ("opt10081", rq_name))
        with self.assertRaises(DailyGuardViolation):
            guard.dynamic_call("GetRepeatCnt(QString, QString)", "opt10081", rq_name)
        self._assert_no_untracked_reads(ocx, before)
        self.assertEqual(guard._gateway._response_read_log, [])
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")

    def test_d976_invoke_get_comm_data_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        guard.get_repeat_cnt("opt10081", rq_name)
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                ("opt10081", rq_name, 0, KOA_OUTPUT_FIELDS[0]),
            )
        with self.assertRaises(DailyGuardViolation):
            guard.dynamic_call(
                "GetCommData(QString, QString, int, QString)",
                "opt10081",
                rq_name,
                0,
                KOA_OUTPUT_FIELDS[0],
            )
        self._assert_no_untracked_reads(ocx, before)
        tracked = [row for row in guard._gateway._response_read_log if row["field_name"]]
        self.assertEqual(tracked, [])
        self.assertEqual(guard.tr_state, "RESPONSE_PROCESSING")

    def test_d976_wrong_rq_name_get_repeat_cnt_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke("GetRepeatCnt(QString, QString)", ("opt10081", "rq_WRONG"))
        with self.assertRaises(DailyGuardViolation):
            guard.get_repeat_cnt("opt10081", "rq_WRONG")
        token = self._token_for(ocx)
        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(token, "GetRepeatCnt", ("opt10081", "rq_WRONG"))
        self._assert_no_untracked_reads(ocx, before)
        self.assertEqual(guard._gateway._response_read_log, [])
        self.assertEqual(rq_name, guard._gateway._response_rq_name)

    def test_d976_wrong_rq_name_get_comm_data_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        guard.get_repeat_cnt("opt10081", rq_name)
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                ("opt10081", "rq_WRONG", 0, KOA_OUTPUT_FIELDS[0]),
            )
        with self.assertRaises(DailyGuardViolation):
            guard.get_comm_data("opt10081", "rq_WRONG", 0, KOA_OUTPUT_FIELDS[0])
        token = self._token_for(ocx)
        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(
                token,
                "GetCommData",
                ("opt10081", "rq_WRONG", 0, KOA_OUTPUT_FIELDS[0]),
            )
        self._assert_no_untracked_reads(ocx, before)
        tracked_fields = [row for row in guard._gateway._response_read_log if row["field_name"]]
        self.assertEqual(tracked_fields, [])

    def test_d976_invalid_index_get_comm_data_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        cnt = guard.get_repeat_cnt("opt10081", rq_name)
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                ("opt10081", rq_name, cnt, KOA_OUTPUT_FIELDS[0]),
            )
        with self.assertRaises(DailyGuardViolation):
            guard.get_comm_data("opt10081", rq_name, cnt, KOA_OUTPUT_FIELDS[0])
        self._assert_no_untracked_reads(ocx, before)
        self.assertEqual(guard.tr_state, "BLOCKED")
        self.assertEqual(guard.last_response_result, "RESPONSE_PROCESSING_FAILED")
        before_tr = sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData"))
        with self.assertRaises(DailyGuardViolation):
            guard.comm_rq_opt10081(
                request_id="req-d976-after-index",
                rq_name="주식일봉차트조회",
                tr_code="opt10081",
                prev_next=0,
                call_class="RETRY",
            )
        after_tr = sum(1 for sig, _ in ocx.calls if sig.startswith("CommRqData"))
        self.assertEqual(after_tr, before_tr)
        self.assertEqual(guard.tr_state, "BLOCKED")

    def test_d976_disallowed_field_name_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        guard.get_repeat_cnt("opt10081", rq_name)
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                ("opt10081", rq_name, 0, "허용되지않은필드"),
            )
        with self.assertRaises(DailyGuardViolation):
            guard.get_comm_data("opt10081", rq_name, 0, "허용되지않은필드")
        self._assert_no_untracked_reads(ocx, before)
        self.assertEqual(guard.tr_state, "BLOCKED")
        tracked_fields = [row for row in guard._gateway._response_read_log if row.get("read_success") and row["field_name"]]
        self.assertEqual(tracked_fields, [])

    def test_d976_wrong_argument_count_is_blocked(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        before = self._read_calls(ocx)
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke("GetRepeatCnt(QString, QString)", ("opt10081",))
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke(
                "GetCommData(QString, QString, int, QString)",
                ("opt10081", rq_name, 0),
            )
        token = self._token_for(ocx)
        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(token, "GetRepeatCnt", ("opt10081",))
        with self.assertRaises(DailyGuardViolation):
            daily_guard._execute_allowed(token, "GetCommData", ("opt10081", rq_name, 0))
        self._assert_no_untracked_reads(ocx, before)
        self.assertEqual(guard._gateway._response_read_log, [])

    def test_d976_tracked_read_repeat_cnt_path(self) -> None:
        ocx, guard, screen, rq_name = self._ready_processing()
        before = self._read_calls(ocx)
        cnt = guard.get_repeat_cnt("opt10081", rq_name)
        self.assertEqual(cnt, 2)
        after = self._read_calls(ocx)
        self.assertEqual(len(after), len(before) + 1)
        self.assertTrue(after[-1][0].startswith("GetRepeatCnt"))
        self.assertEqual(after[-1][1], ("opt10081", rq_name))
        log = guard._gateway._response_read_log
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["request_id"], "req-d976")
        self.assertEqual(log[0]["rq_name"], rq_name)
        self.assertEqual(log[0]["screen_no"], screen)
        self.assertEqual(log[0]["tr_code"], "opt10081")
        self.assertIsNone(log[0]["row_index"])
        self.assertEqual(log[0]["field_name"], "")
        self.assertTrue(log[0]["read_success"])
        self.assertTrue(guard._gateway._repeat_cnt_read)

    def test_d976_tracked_read_comm_data_path(self) -> None:
        ocx, guard, screen, rq_name = self._ready_processing()
        guard.get_repeat_cnt("opt10081", rq_name)
        before = self._read_calls(ocx)
        value = guard.get_comm_data("opt10081", rq_name, 0, "일자")
        self.assertEqual(value, "20261218")
        after = self._read_calls(ocx)
        self.assertEqual(len(after), len(before) + 1)
        self.assertTrue(after[-1][0].startswith("GetCommData"))
        self.assertEqual(after[-1][1], ("opt10081", rq_name, 0, "일자"))
        log = [row for row in guard._gateway._response_read_log if row["field_name"] == "일자"]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["request_id"], "req-d976")
        self.assertEqual(log[0]["rq_name"], rq_name)
        self.assertEqual(log[0]["screen_no"], screen)
        self.assertEqual(log[0]["tr_code"], "opt10081")
        self.assertEqual(log[0]["row_index"], 0)
        self.assertEqual(log[0]["field_name"], "일자")
        self.assertTrue(log[0]["read_success"])

    def test_d976_full_read_then_complete_and_collector_path(self) -> None:
        ocx, guard, _screen, rq_name = self._ready_processing()
        with self.assertRaises(DailyGuardViolation):
            guard._gateway.invoke("GetRepeatCnt(QString, QString)", ("opt10081", rq_name))
        cnt = guard.get_repeat_cnt("opt10081", rq_name)
        self._read_all(guard, rq_name, cnt)
        expected_reads = 1 + (cnt * len(KOA_OUTPUT_FIELDS))
        success_reads = [row for row in guard._gateway._response_read_log if row["read_success"]]
        self.assertEqual(len(success_reads), expected_reads)
        for row in success_reads:
            self.assertEqual(row["request_id"], "req-d976")
            self.assertEqual(row["rq_name"], rq_name)
            self.assertEqual(row["tr_code"], "opt10081")
            self.assertTrue(row["screen_no"])
        guard._complete_tr_request()
        self.assertEqual(guard.tr_state, "IDLE")
        self.assertEqual(guard.last_response_result, "RESPONSE_OK")
        guard._budget.record_result(request_id="req-d976", fetch_status="OK", comm_rq_return=0)
        self.clock.advance(1.1)

        collector_ocx = FakeKiwoomOCX(scripted_responses=[{"ret": 0, "rows": [_make_row("20261218")]}])
        col = self._make_collector(collector_ocx, min_interval_sec=0.0)
        res = col.collect_stock("005930", "20261218")
        self.assertEqual(res.status, "OK")
        self.assertEqual(col.guard.tr_state, "IDLE")
        self.assertEqual(col.guard.last_response_result, "RESPONSE_OK")
        collector_reads = [
            row for row in col.guard._gateway._response_read_log if row["read_success"]
        ]
        self.assertEqual(len(collector_reads), 1 + len(KOA_OUTPUT_FIELDS))
        self.assertEqual(col.storage.fetch_bars()[0]["trade_date"], "20261218")


if __name__ == "__main__":
    unittest.main()
