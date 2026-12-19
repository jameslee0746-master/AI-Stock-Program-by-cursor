"""Fake/Mock OCX test suite for the standalone opt10081 daily-bar collector (Stage3.3D-9).

Covers every required scenario without initializing any real Kiwoom OCX, without
logging in, and without importing main.py / TradingEngine / order_safety / Stage2C Guard.
"""
from __future__ import annotations

import json
import os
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
    LedgerCorruptError,
    LedgerMissingBlocked,
    LedgerNotInitialized,
    PersistentCallBudget,
    ProcessExclusionError,
    QuietHoldError,
    _line_hash,
    classify_process_snapshot,
    initialize_install,
    interpret_open_process,
    restore_ledger_from_backup,
    witness_paths,
)
from tools.daily_collector.config import DailyCollectorConfig
from tools.daily_collector.daily_collector import DailyBarCollector
from tools.daily_collector.daily_guard import DailyBarGuard, DailyGuardViolation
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

    def dynamicCall(self, signature: str, *args: Any) -> Any:
        self.calls.append((signature, args))
        name = signature.split("(", 1)[0].strip()
        if name == "CommConnect":
            self.connected = 1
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
        self.clock = FakeClock()

    def tearDown(self) -> None:
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        self._tmp.cleanup()

    def _open_budget(self, quiet_hold_sec: float = 0.0, **budget_kw: Any) -> PersistentCallBudget:
        ledger = self.root / "state" / "rate_ledger"
        journal = ledger / PersistentCallBudget.JOURNAL_NAME
        registry = witness_paths(self.protected)["registry"]
        if not registry.exists() and not journal.exists():
            initialize_install(
                ledger,
                self.protected,
                self.clock,
                confirmed=True,
                quiet_hold_sec=quiet_hold_sec,
            )
        return PersistentCallBudget(
            ledger,
            protected_root=self.protected,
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
            allow_continuation=allow_continuation,
            max_per_minute=max_per_minute,
            max_per_hour=max_per_hour,
            min_interval_sec=min_interval_sec,
            tr_timeout_sec=tr_timeout_sec,
        )
        if not witness_paths(self.protected)["registry"].exists():
            initialize_install(
                cfg.ledger_dir,
                self.protected,
                self.clock,
                confirmed=True,
                quiet_hold_sec=cfg.first_run_quiet_hold_sec,
            )
            self.clock.advance(cfg.first_run_quiet_hold_sec + 1.0)
        budget = PersistentCallBudget(
            cfg.ledger_dir,
            protected_root=self.protected,
            clock=self.clock,
            min_interval_sec=cfg.min_interval_sec,
            max_per_second=cfg.max_per_second,
            max_per_minute=cfg.max_per_minute,
            max_per_hour=cfg.max_per_hour,
            max_attempts_per_stock=cfg.max_attempts_per_stock,
            quiet_hold_sec=cfg.first_run_quiet_hold_sec,
        )
        hostile = process_scanner is not _clean_scanner
        collector = DailyBarCollector(
            ocx=ocx,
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
        guard = DailyBarGuard(ocx, budget, ["005930"])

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
        return DailyBarGuard(
            ocx,
            budget or self._open_budget(),
            ["005930"],
            process_scanner=_clean_scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )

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
        initialize_install(other_ledger, other_protected, self.clock, confirmed=True, quiet_hold_sec=0.0)
        marker = witness_paths(other_protected)["marker"]
        journal_only = other_ledger / PersistentCallBudget.JOURNAL_NAME
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.SetFileAttributesW(str(marker), 0x80)
        marker.unlink()
        with self.assertRaises(LedgerMissingBlocked):
            PersistentCallBudget(other_ledger, protected_root=other_protected, clock=self.clock)
        self.assertTrue(journal_only.exists())

        fresh_ledger = Path(self._tmp.name) / "empty_ledger"
        fresh_protected = Path(self._tmp.name) / "empty_protected"
        with self.assertRaises(LedgerNotInitialized):
            PersistentCallBudget(fresh_ledger, protected_root=fresh_protected, clock=self.clock)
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
    def _guard(self, ocx: FakeKiwoomOCX, budget: Optional[PersistentCallBudget] = None) -> DailyBarGuard:
        return DailyBarGuard(
            ocx,
            budget or self._open_budget(),
            ["005930"],
            process_scanner=_clean_scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )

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
        guard = DailyBarGuard(
            ocx,
            self._open_budget(),
            ["005930"],
            process_scanner=lambda: ("UNKNOWN", ["UNINSPECTABLE:4"]),
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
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
        guard = DailyBarGuard(
            ocx,
            self._open_budget(),
            ["005930"],
            process_scanner=scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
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
        guard = DailyBarGuard(
            ocx,
            self._open_budget(),
            ["005930"],
            process_scanner=scanner,
            audit_path=witness_paths(self.protected)["scan_audit"],
        )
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


if __name__ == "__main__":
    unittest.main()
