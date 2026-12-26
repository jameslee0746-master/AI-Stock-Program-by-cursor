"""SQLite + append-only raw JSONL storage for standalone opt10081 daily bars.

Guarantees:
- Raw responses are appended to raw/opt10081_raw.jsonl and raw_responses SQLite table (never overwritten).
- Re-collecting the same (source, stock_code, trade_date, adjusted_price_flag) does NOT overwrite
  the existing daily_bars row:
    * Identical values -> recorded as unchanged/duplicate observation.
    * Changed values -> original row preserved verbatim; new observation recorded in daily_bars_history.
- Recalculating trading_value_assumed_krw for a new unit reads trading_value_raw without modifying raw.
- CSV export writes to exports/ for downstream analysis.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .config import TRADING_VALUE_UNIT, TRADING_VALUE_UNIT_STATUS
from .daily_parser import ParsedDailyBar, compute_assumed_krw

VALUE_COMPARE_FIELDS = (
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "volume",
    "trading_value_raw",
    "fetch_status",
)

EXPORT_COLUMNS = (
    "source",
    "stock_code",
    "stock_name",
    "trade_date",
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "volume",
    "trading_value_raw",
    "trading_value_assumed_krw",
    "trading_value_unit_status",
    "adjusted_price_flag",
    "fetch_timestamp",
    "fetch_status",
    "request_id",
)


class DailyBarStorage:
    """SQLite primary store + append-only raw JSONL + CSV exporter."""

    def __init__(self, storage_root: Path) -> None:
        self.storage_root = Path(storage_root)
        self.db_path = self.storage_root / "daily_bars.db"
        self.raw_dir = self.storage_root / "raw"
        self.exports_dir = self.storage_root / "exports"
        self.raw_jsonl_path = self.raw_dir / "opt10081_raw.jsonl"
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS raw_responses (
                    raw_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    base_date TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    repeat_cnt INTEGER NOT NULL,
                    prev_next TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_bars (
                    bar_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open_price INTEGER,
                    high_price INTEGER,
                    low_price INTEGER,
                    close_price INTEGER,
                    volume INTEGER,
                    trading_value_raw TEXT,
                    trading_value_assumed_krw INTEGER,
                    trading_value_unit_status TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    fetch_status TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    UNIQUE(source, stock_code, trade_date, adjusted_price_flag)
                );

                CREATE TABLE IF NOT EXISTS daily_bars_quarantine (
                    quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    response_stock_code_raw TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open_price INTEGER,
                    high_price INTEGER,
                    low_price INTEGER,
                    close_price INTEGER,
                    volume INTEGER,
                    trading_value_raw TEXT,
                    trading_value_assumed_krw INTEGER,
                    trading_value_unit_status TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    fetch_status TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    parse_errors_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_bars_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    open_price INTEGER,
                    high_price INTEGER,
                    low_price INTEGER,
                    close_price INTEGER,
                    volume INTEGER,
                    trading_value_raw TEXT,
                    trading_value_assumed_krw INTEGER,
                    trading_value_unit_status TEXT NOT NULL,
                    adjusted_price_flag TEXT NOT NULL,
                    fetch_timestamp TEXT NOT NULL,
                    fetch_status TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    change_type TEXT NOT NULL,
                    changed_fields_json TEXT NOT NULL
                );
                """
            )

    def append_raw_response(
        self,
        *,
        request_id: str,
        source: str,
        stock_code: str,
        base_date: str,
        adjusted_price_flag: str,
        fetch_timestamp: str,
        repeat_cnt: int,
        prev_next: str,
        raw_rows: List[Dict[str, str]],
    ) -> None:
        record = {
            "request_id": request_id,
            "source": source,
            "stock_code": stock_code,
            "base_date": base_date,
            "adjusted_price_flag": adjusted_price_flag,
            "fetch_timestamp": fetch_timestamp,
            "repeat_cnt": repeat_cnt,
            "prev_next": prev_next,
            "rows": raw_rows,
        }
        payload_json = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with open(self.raw_jsonl_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(payload_json + "\n")
            f.flush()
            os.fsync(f.fileno())

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO raw_responses (
                    request_id, source, stock_code, base_date, adjusted_price_flag,
                    fetch_timestamp, repeat_cnt, prev_next, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    source,
                    stock_code,
                    base_date,
                    adjusted_price_flag,
                    fetch_timestamp,
                    int(repeat_cnt),
                    str(prev_next),
                    payload_json,
                ),
            )

    def _quarantine_reason(self, bar: ParsedDailyBar, expected_stock_code: Optional[str]) -> Optional[str]:
        if bar.fetch_status != "OK" or bar.parse_errors:
            return "PARSE_ERROR"
        if expected_stock_code and bar.stock_code != expected_stock_code:
            return "STOCK_CODE_MISMATCH"
        if not bar.trade_date:
            return "MISSING_TRADE_DATE"
        prices = (bar.open_price, bar.high_price, bar.low_price, bar.close_price)
        if any(not isinstance(price, int) or price <= 0 for price in prices):
            return "PRICE_INVALID"
        if (
            bar.high_price < bar.low_price
            or bar.high_price < bar.open_price
            or bar.high_price < bar.close_price
            or bar.low_price > bar.open_price
            or bar.low_price > bar.close_price
        ):
            return "PRICE_ANOMALY"
        if bar.volume is None or bar.volume < 0:
            return "MISSING_OR_INVALID_VOLUME"
        if bar.trading_value_raw is None or not str(bar.trading_value_raw).strip():
            return "MISSING_TRADING_VALUE"
        if bar.trading_value_assumed_krw is None:
            return "UNPARSEABLE_TRADING_VALUE"
        return None

    def _insert_quarantine(self, conn: sqlite3.Connection, bar: ParsedDailyBar, reason: str) -> None:
        raw_code = ""
        if isinstance(bar.raw_fields, dict):
            raw_code = str(bar.raw_fields.get("종목코드", ""))
        conn.execute(
            """
            INSERT INTO daily_bars_quarantine (
                source, stock_code, response_stock_code_raw, stock_name, trade_date,
                open_price, high_price, low_price, close_price, volume,
                trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                adjusted_price_flag, fetch_timestamp, fetch_status, request_id,
                reason, parse_errors_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bar.source,
                bar.stock_code,
                raw_code,
                bar.stock_name,
                bar.trade_date or "",
                bar.open_price,
                bar.high_price,
                bar.low_price,
                bar.close_price,
                bar.volume,
                bar.trading_value_raw,
                bar.trading_value_assumed_krw,
                bar.trading_value_unit_status,
                bar.adjusted_price_flag,
                bar.fetch_timestamp,
                bar.fetch_status,
                bar.request_id,
                reason,
                json.dumps(bar.parse_errors, ensure_ascii=False),
            ),
        )

    def save_bars(
        self,
        bars: Sequence[ParsedDailyBar],
        *,
        expected_stock_code: Optional[str] = None,
    ) -> Dict[str, int]:
        """Insert only fully validated OK rows. Failed rows go to quarantine, never daily_bars.

        Duplicate keys with identical values -> counted as unchanged.
        Duplicate keys with different values -> original row kept intact, new row logged in history.
        """
        stats = {
            "inserted": 0,
            "unchanged": 0,
            "history_changed": 0,
            "invalid_date_history": 0,
            "quarantined": 0,
        }
        date_counts: Dict[str, int] = {}
        for bar in bars:
            if bar.trade_date:
                date_counts[bar.trade_date] = date_counts.get(bar.trade_date, 0) + 1
        with self._connect() as conn:
            for b in bars:
                reason = self._quarantine_reason(b, expected_stock_code)
                if reason is None and b.trade_date and date_counts.get(b.trade_date, 0) > 1:
                    reason = "DUPLICATE_TRADE_DATE"
                if reason is not None:
                    self._insert_quarantine(conn, b, reason)
                    stats["quarantined"] += 1
                    if reason == "MISSING_TRADE_DATE":
                        stats["invalid_date_history"] += 1
                    continue
                if not b.trade_date:
                    conn.execute(
                        """
                        INSERT INTO daily_bars_history (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id,
                            change_type, changed_fields_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, "",
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                            "MISSING_TRADE_DATE", json.dumps(b.parse_errors, ensure_ascii=False),
                        ),
                    )
                    stats["invalid_date_history"] += 1
                    continue

                existing = conn.execute(
                    """
                    SELECT * FROM daily_bars
                    WHERE source = ? AND stock_code = ? AND trade_date = ? AND adjusted_price_flag = ?
                    """,
                    (b.source, b.stock_code, b.trade_date, b.adjusted_price_flag),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO daily_bars (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, b.trade_date,
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                        ),
                    )
                    stats["inserted"] += 1
                    continue

                changed: Dict[str, Dict[str, object]] = {}
                for col in VALUE_COMPARE_FIELDS:
                    old_val = existing[col]
                    new_val = getattr(b, col)
                    if old_val != new_val:
                        changed[col] = {"old": old_val, "new": new_val}

                if not changed:
                    stats["unchanged"] += 1
                else:
                    # Preserve original daily_bars row verbatim; record change in daily_bars_history.
                    conn.execute(
                        """
                        INSERT INTO daily_bars_history (
                            source, stock_code, stock_name, trade_date,
                            open_price, high_price, low_price, close_price, volume,
                            trading_value_raw, trading_value_assumed_krw, trading_value_unit_status,
                            adjusted_price_flag, fetch_timestamp, fetch_status, request_id,
                            change_type, changed_fields_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.source, b.stock_code, b.stock_name, b.trade_date,
                            b.open_price, b.high_price, b.low_price, b.close_price, b.volume,
                            b.trading_value_raw, b.trading_value_assumed_krw, b.trading_value_unit_status,
                            b.adjusted_price_flag, b.fetch_timestamp, b.fetch_status, b.request_id,
                            "VALUE_CHANGED", json.dumps(changed, ensure_ascii=False),
                        ),
                    )
                    stats["history_changed"] += 1
        return stats

    def recalculate_assumed_krw(
        self,
        *,
        new_unit: str = TRADING_VALUE_UNIT,
        new_status: str = TRADING_VALUE_UNIT_STATUS,
    ) -> int:
        """Recalculate trading_value_assumed_krw from preserved trading_value_raw without touching raw."""
        if not str(new_status).startswith("PROVISIONAL"):
            raise ValueError("trading_value_unit_status must stay PROVISIONAL")
        updated = 0
        with self._connect() as conn:
            rows = conn.execute("SELECT bar_id, trading_value_raw FROM daily_bars").fetchall()
            for row in rows:
                krw, _ = compute_assumed_krw(row["trading_value_raw"], unit=new_unit)
                conn.execute(
                    """
                    UPDATE daily_bars
                    SET trading_value_assumed_krw = ?, trading_value_unit_status = ?
                    WHERE bar_id = ?
                    """,
                    (krw, new_status, row["bar_id"]),
                )
                updated += 1
        return updated

    def fetch_bars(self, stock_code: Optional[str] = None) -> List[Dict[str, object]]:
        with self._connect() as conn:
            if stock_code:
                rows = conn.execute(
                    "SELECT * FROM daily_bars WHERE stock_code = ? ORDER BY trade_date ASC",
                    (stock_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_bars ORDER BY stock_code ASC, trade_date ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def fetch_quarantine(self, stock_code: Optional[str] = None) -> List[Dict[str, object]]:
        with self._connect() as conn:
            if stock_code:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_quarantine WHERE stock_code = ? ORDER BY quarantine_id ASC",
                    (stock_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_quarantine ORDER BY quarantine_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def fetch_history(self, stock_code: Optional[str] = None) -> List[Dict[str, object]]:
        with self._connect() as conn:
            if stock_code:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_history WHERE stock_code = ? ORDER BY history_id ASC",
                    (stock_code,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_bars_history ORDER BY history_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def count_raw_responses(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0])

    def export_csv(self, filename: str, stock_code: Optional[str] = None) -> Path:
        out_path = self.exports_dir / filename
        rows = self.fetch_bars(stock_code=stock_code)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        return out_path
