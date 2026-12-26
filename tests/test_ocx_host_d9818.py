"""D9.8.18 journal fetch_status allowlist and timestamp validation.

Fake Host and Named Pipe only. Never creates QAxWidget or calls Kiwoom APIs.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from tools.daily_collector.call_budget import (
    ALLOWED_TR_RESULT_FETCH_STATUSES,
    LedgerCorruptError,
    PersistentCallBudget,
    _line_hash,
    delete_test_registry_key,
    provision_first_install,
)
from tools.ocx_host.parent import FakeHostParent, IpcBlockedError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = __import__("sys").executable

ALLOWED_STATUSES = (
    "OK",
    "EMPTY",
    "TIMEOUT",
    "TR_ERROR",
    "RATE_LIMITED",
    "QUERY_RESTRICTED",
    "FETCH_FAILED_FINAL",
    "RESPONSE_PROCESSING_FAILED",
    "FETCH_FAILED",
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._mono = 10_000_000
        self._boot = "boot-d9818-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot


class D9818JournalSemanticTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parents: List[FakeHostParent] = []
        provision_first_install(
            self.root / "state" / "rate_ledger",
            self.protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=0.0,
            registry_key=self.registry_key,
        )
        self.budget = self._open_budget()

    def tearDown(self) -> None:
        for parent in self.parents:
            try:
                parent.kill_host(operator_approved=True)
            except Exception:
                pass
            try:
                parent.host_shutdown_confirmed = True
                parent.pending_request_id = None
                parent.pending_tr = None
                parent._reserved_intent = None
                parent._reservation_sent = False
                if parent.state in ("TR_PENDING", "TR_INTENT_WRITING"):
                    parent.state = "BLOCKED"
                parent.close()
            except Exception:
                pass
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        delete_test_registry_key(self.registry_key)
        self._tmp.cleanup()

    def _open_budget(self) -> PersistentCallBudget:
        return PersistentCallBudget(
            self.root / "state" / "rate_ledger",
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=0.0,
            min_interval_sec=0.0,
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
        )

    def _parent(self, budget: Optional[PersistentCallBudget] = None) -> FakeHostParent:
        parent = FakeHostParent(
            budget=budget or self.budget,
            allowed_stock_codes=["005930"],
            work_dir=self.work,
            timeout_sec=2.0,
            python_exe=PYTHON,
        )
        self.parents.append(parent)
        return parent

    def _ready_parent(self) -> FakeHostParent:
        parent = self._parent()
        parent.start_host()
        parent.prepare_mock_session()
        self.assertEqual(parent.state, "MOCK_CONFIRMED")
        return parent

    def _journal(self) -> str:
        return self.budget.journal_path.read_text(encoding="utf-8")

    def _records(self) -> List[Dict[str, Any]]:
        return [json.loads(line) for line in self._journal().splitlines() if line.strip()]

    def _write_records(self, records: List[Dict[str, Any]]) -> None:
        lines = []
        for rec in records:
            payload = dict(rec)
            payload["line_sha256"] = _line_hash(payload)
            lines.append(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        self.budget.journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _record_intent(self, request_id: str) -> None:
        self.budget.record_intent(
            request_id=request_id,
            stock_code="005930",
            base_date="20261218",
            adjust_flag="1",
            screen_no="7101",
            tr_code="opt10081",
            call_class="INITIAL",
        )

    def _complete_result(self, request_id: str, fetch_status: str = "OK") -> Dict[str, Any]:
        return self.budget.record_result(
            request_id=request_id,
            fetch_status=fetch_status,
            comm_rq_return=0,
        )

    def _append_raw_record(self, payload: Dict[str, Any]) -> None:
        rec = dict(payload)
        rec["line_sha256"] = _line_hash(rec)
        line = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self.budget.journal_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")

    def _complete_fields(self, request_id: str, fetch_status: str = "OK") -> Dict[str, Any]:
        return {
            "record_type": "TR_RESULT",
            "request_id": request_id,
            "comm_rq_return": 0,
            "fetch_status": fetch_status,
            "fail_reason": "",
            "repeat_cnt": 0,
            "prev_next_received": "0",
            "msg_category": "",
            "result_recorded_at_ts": self.clock.wall(),
            "result_monotonic_ms": self.clock.mono_ms(),
            "result_recorded_at_utc": "2026-12-24T00:00:00+00:00",
            "counts_toward_budget": "N",
        }

    def _assert_load_corrupt(self) -> None:
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def _assert_parent_blocked_without_attach(self, budget: Optional[PersistentCallBudget] = None) -> FakeHostParent:
        parent = self._parent(budget=budget)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with patch("tools.ocx_host.parent.connect_pipe") as connect_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.start_host()
                with self.assertRaises(IpcBlockedError):
                    parent.connect_existing(r"\\.\pipe\unused-d9818", b"0123456789abcdef")
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(connect_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        self.assertIn("LedgerCorruptError", parent.last_error)
        return parent

    def _accept_status(self, status: str) -> None:
        self.assertIn(status, ALLOWED_TR_RESULT_FETCH_STATUSES)
        request_id = "req-d9818-" + status.lower()
        self._record_intent(request_id)
        recorded = self._complete_result(request_id, status)
        self.assertEqual(recorded["fetch_status"], status)
        reopened = self._open_budget()
        self.assertEqual(reopened.missing_result_request_ids(), [])
        reopened.assert_no_unresolved_intents()

    def _reject_status_on_journal(self, status: str) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open", status)
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def _rewrite_intent_field(self, field: str, value: Any) -> None:
        self._record_intent("req-d9818-intent")
        records = self._records()
        records[0][field] = value
        self._write_records(records)

    def _rewrite_result_field(self, field: str, value: Any) -> None:
        self._record_intent("req-d9818-result")
        self._complete_result("req-d9818-result")
        records = self._records()
        records[1][field] = value
        self._write_records(records)

    def test_d9818_01_ok_status_accepted(self) -> None:
        self._accept_status("OK")

    def test_d9818_02_empty_status_accepted(self) -> None:
        self._accept_status("EMPTY")

    def test_d9818_03_timeout_status_accepted(self) -> None:
        self._accept_status("TIMEOUT")

    def test_d9818_04_tr_error_status_accepted(self) -> None:
        self._accept_status("TR_ERROR")

    def test_d9818_05_rate_limited_status_accepted(self) -> None:
        self._accept_status("RATE_LIMITED")

    def test_d9818_06_query_restricted_status_accepted(self) -> None:
        self._accept_status("QUERY_RESTRICTED")

    def test_d9818_07_fetch_failed_final_status_accepted(self) -> None:
        self._accept_status("FETCH_FAILED_FINAL")

    def test_d9818_08_response_processing_failed_status_accepted(self) -> None:
        self._accept_status("RESPONSE_PROCESSING_FAILED")

    def test_d9818_09_parent_fetch_failed_status_accepted(self) -> None:
        self._accept_status("FETCH_FAILED")

    def test_d9818_10_unrecognized_status_rejected(self) -> None:
        self._reject_status_on_journal("UNRECOGNIZED_STATUS")

    def test_d9818_11_made_up_success_rejected(self) -> None:
        self._reject_status_on_journal("MADE_UP_SUCCESS")

    def test_d9818_12_lowercase_ok_rejected(self) -> None:
        self._reject_status_on_journal("ok")

    def test_d9818_13_empty_status_rejected(self) -> None:
        self._reject_status_on_journal("")

    def test_d9818_14_record_result_rejects_bad_status_before_append(self) -> None:
        self._record_intent("req-d9818-pre")
        before = self._journal()
        with self.assertRaises(LedgerCorruptError):
            self.budget.record_result(request_id="req-d9818-pre", fetch_status="UNRECOGNIZED_STATUS")
        self.assertEqual(self._journal(), before)
        self.assertNotIn("TR_RESULT", self._journal())
        self.assertEqual(self.budget.missing_result_request_ids(), ["req-d9818-pre"])

    def test_d9818_15_checksum_valid_disallowed_status_rejected(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        rec["line_sha256"] = _line_hash(rec)
        self.assertEqual(rec["line_sha256"], _line_hash(rec))
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9818_16_disallowed_status_does_not_resolve_intent(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open", "MADE_UP_SUCCESS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        with self.assertRaises(LedgerCorruptError):
            self.budget.assert_no_unresolved_intents()
        self.assertIn("req-open", self._journal())
        self.assertIn("MADE_UP_SUCCESS", self._journal())

    def test_d9818_17_new_budget_load_raises_on_disallowed_status(self) -> None:
        self._record_intent("req-open")
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        self._assert_load_corrupt()

    def test_d9818_18_parent_restart_blocked_on_disallowed_status(self) -> None:
        self._record_intent("req-open")
        live_budget = self.budget
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        parent = self._assert_parent_blocked_without_attach(budget=live_budget)
        self.assertTrue(parent.manual_recovery_required)

    def test_d9818_19_disallowed_status_popen_zero(self) -> None:
        self._record_intent("req-open")
        live_budget = self.budget
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        parent = self._parent(budget=live_budget)
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent.start_host()
        self.assertEqual(popen_mock.call_count, 0)

    def test_d9818_20_disallowed_status_connect_pipe_zero(self) -> None:
        self._record_intent("req-open")
        live_budget = self.budget
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        parent = self._parent(budget=live_budget)
        with patch("tools.ocx_host.parent.connect_pipe") as connect_mock:
            with self.assertRaises(IpcBlockedError):
                parent.connect_existing(r"\\.\pipe\unused-d9818", b"0123456789abcdef")
        self.assertEqual(connect_mock.call_count, 0)

    def test_d9818_21_disallowed_status_forbids_new_intent(self) -> None:
        parent = self._ready_parent()
        self._record_intent("req-open")
        rec = self._complete_fields("req-open", "UNRECOGNIZED_STATUS")
        rec["seq"] = 2
        self._append_raw_record(rec)
        with patch.object(self.budget, "record_intent", wraps=self.budget.record_intent) as record_mock:
            with patch("tools.ocx_host.parent.send_message") as send_mock:
                with self.assertRaises(IpcBlockedError):
                    parent.request_opt10081(
                        request_id="req-d9818-new",
                        stock_code="005930",
                        base_date="20261218",
                    )
        self.assertEqual(record_mock.call_count, 0)
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertNotIn("req-d9818-new", self._journal())

    def test_d9818_22_intent_started_at_ts_nan_rejected(self) -> None:
        self._rewrite_intent_field("started_at_ts", float("nan"))
        self._assert_load_corrupt()

    def test_d9818_23_intent_started_at_ts_pos_inf_rejected(self) -> None:
        self._rewrite_intent_field("started_at_ts", float("inf"))
        self._assert_load_corrupt()

    def test_d9818_24_intent_started_at_ts_neg_inf_rejected(self) -> None:
        self._rewrite_intent_field("started_at_ts", float("-inf"))
        self._assert_load_corrupt()

    def test_d9818_25_intent_started_at_ts_negative_rejected(self) -> None:
        self._rewrite_intent_field("started_at_ts", -1.0)
        self._assert_load_corrupt()

    def test_d9818_26_result_recorded_at_ts_nan_rejected(self) -> None:
        self._rewrite_result_field("result_recorded_at_ts", float("nan"))
        self._assert_load_corrupt()

    def test_d9818_27_result_recorded_at_ts_pos_inf_rejected(self) -> None:
        self._rewrite_result_field("result_recorded_at_ts", float("inf"))
        self._assert_load_corrupt()

    def test_d9818_28_result_recorded_at_ts_neg_inf_rejected(self) -> None:
        self._rewrite_result_field("result_recorded_at_ts", float("-inf"))
        self._assert_load_corrupt()

    def test_d9818_29_integer_timestamp_accepted(self) -> None:
        self._record_intent("req-d9818-int-ts")
        self._complete_result("req-d9818-int-ts")
        records = self._records()
        records[0]["started_at_ts"] = 1700000000
        records[1]["result_recorded_at_ts"] = 1700000001
        self._write_records(records)
        reopened = self._open_budget()
        reopened.assert_no_unresolved_intents()

    def test_d9818_30_float_timestamp_accepted(self) -> None:
        self._record_intent("req-d9818-float-ts")
        self._complete_result("req-d9818-float-ts")
        records = self._records()
        records[0]["started_at_ts"] = 1700000000.25
        records[1]["result_recorded_at_ts"] = 1700000001.5
        self._write_records(records)
        reopened = self._open_budget()
        reopened.assert_no_unresolved_intents()

    def test_d9818_31_utc_plus_zero_accepted(self) -> None:
        self._record_intent("req-d9818-utc")
        self._complete_result("req-d9818-utc")
        records = self._records()
        records[0]["request_started_at_utc"] = "2026-12-24T00:00:00+00:00"
        records[1]["result_recorded_at_utc"] = "2026-12-24T00:00:01+00:00"
        self._write_records(records)
        reopened = self._open_budget()
        reopened.assert_no_unresolved_intents()

    def test_d9818_32_utc_z_format_accepted(self) -> None:
        self._record_intent("req-d9818-z")
        self._complete_result("req-d9818-z")
        records = self._records()
        records[0]["request_started_at_utc"] = "2026-12-24T00:00:00Z"
        records[1]["result_recorded_at_utc"] = "2026-12-24T00:00:01Z"
        self._write_records(records)
        reopened = self._open_budget()
        reopened.assert_no_unresolved_intents()

    def test_d9818_33_naive_datetime_rejected(self) -> None:
        self._rewrite_intent_field("request_started_at_utc", "2026-12-24T00:00:00")
        self._assert_load_corrupt()
        self.tearDown()
        self.setUp()
        self._rewrite_result_field("result_recorded_at_utc", "2026-12-24T00:00:00")
        self._assert_load_corrupt()

    def test_d9818_34_not_a_date_rejected(self) -> None:
        self._rewrite_intent_field("request_started_at_utc", "not-a-date")
        self._assert_load_corrupt()
        self.tearDown()
        self.setUp()
        self._rewrite_result_field("result_recorded_at_utc", "not-a-date")
        self._assert_load_corrupt()

    def test_d9818_35_empty_utc_rejected(self) -> None:
        self._rewrite_intent_field("request_started_at_utc", "")
        self._assert_load_corrupt()
        self.tearDown()
        self.setUp()
        self._rewrite_result_field("result_recorded_at_utc", "")
        self._assert_load_corrupt()

    def test_d9818_36_non_utc_offset_rejected(self) -> None:
        self._rewrite_intent_field("request_started_at_utc", "2026-12-24T09:00:00+09:00")
        self._assert_load_corrupt()
        self.tearDown()
        self.setUp()
        self._rewrite_result_field("result_recorded_at_utc", "2026-12-24T09:00:00+09:00")
        self._assert_load_corrupt()

    def test_d9818_37_intent_and_result_utc_both_validated(self) -> None:
        self._record_intent("req-d9818-both-utc")
        records = self._records()
        self.assertTrue(records[0]["request_started_at_utc"].endswith("+00:00"))
        self._complete_result("req-d9818-both-utc")
        records = self._records()
        self.assertTrue(records[1]["result_recorded_at_utc"].endswith("+00:00"))
        records[0]["request_started_at_utc"] = "2026-12-24T00:00:00+00:00"
        records[1]["result_recorded_at_utc"] = "bogus"
        self._write_records(records)
        self._assert_load_corrupt()

    def test_d9818_38_normal_intent_record_and_load(self) -> None:
        self._record_intent("req-d9818-intent")
        rec = self._records()[0]
        self.assertEqual(rec["record_type"], "TR_INTENT")
        self.assertEqual(rec["counts_toward_budget"], "Y")
        self.assertIs(type(rec["seq"]), int)
        reopened = self._open_budget()
        self.assertEqual(reopened.missing_result_request_ids(), ["req-d9818-intent"])

    def test_d9818_39_normal_result_record_and_load(self) -> None:
        self._record_intent("req-d9818-ok")
        recorded = self._complete_result("req-d9818-ok")
        self.assertEqual(recorded["record_type"], "TR_RESULT")
        reopened = self._open_budget()
        self.assertEqual(reopened.missing_result_request_ids(), [])
        reopened.assert_no_unresolved_intents()

    def test_d9818_40_unresolved_intent_still_blocked(self) -> None:
        self._record_intent("req-d9818-open")
        parent = self._parent(budget=self._open_budget())
        with patch("tools.ocx_host.parent.subprocess.Popen") as popen_mock:
            with self.assertRaises(IpcBlockedError):
                parent.start_host()
        self.assertEqual(popen_mock.call_count, 0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)

    def test_d9818_41_completed_tr_allows_next_request(self) -> None:
        parent = self._ready_parent()
        first = parent.request_opt10081(
            request_id="req-d9818-ok-1",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(first["payload"]["result"], "OK")
        second = parent.request_opt10081(
            request_id="req-d9818-ok-2",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(second["payload"]["result"], "OK")

    def test_d9818_42_collector_statuses_remain_compatible(self) -> None:
        for status in ALLOWED_STATUSES:
            if status == "FETCH_FAILED":
                continue
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                self._accept_status(status)

    def test_d9818_43_sequence_and_checksum_still_enforced(self) -> None:
        self._record_intent("req-d9818-seq")
        records = self._records()
        records[0]["seq"] = True
        self._write_records(records)
        self._assert_load_corrupt()
        self.tearDown()
        self.setUp()
        self._record_intent("req-d9818-hash")
        text = self._journal().replace("005930", "999999")
        self.budget.journal_path.write_text(text, encoding="utf-8")
        with self.assertRaises(LedgerCorruptError):
            self._open_budget()

    def test_d9818_44_whitespace_status_rejected(self) -> None:
        self._reject_status_on_journal(" OK")
        self.tearDown()
        self.setUp()
        self._reject_status_on_journal("OK ")


if __name__ == "__main__":
    unittest.main()
