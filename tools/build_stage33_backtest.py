"""Stage3.3 offline backtest. No orders, OCX, or training.

Thresholds are the Stage3.2C/E bins. Horizon choice uses the first 12 days only.
Fills are the next quote after the signal: buy at ask, sell at bid.
Spread is inside those prices and is not subtracted again.
"""
from __future__ import annotations

import bisect
import csv
import hashlib
import importlib.util
import json
import math
import os
from collections import defaultdict
from datetime import datetime, time
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCALP = os.path.join(ROOT, "data", "scalp")
OUT = os.path.join(SCALP, "analysis", "stage33_backtest")
MANIFEST_32E = os.path.join(SCALP, "analysis", "stage32e_integrated", "DATASET_20DAY_MANIFEST.csv")
STAGE32E_DIR = os.path.join(SCALP, "analysis", "stage32e_integrated")

HORIZONS = (1, 5, 10, 30, 60)
DELAYS = (0, 1, 2)
SLIPS = (0, 1, 2)
MIN_TRAIN_TRADES = 100
MIN_TRAIN_DAYS = 8
MAX_DAY_SHARE = 0.50

TRAIN = ("D1", "D2", "D3", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D13", "D14")
VAL = ("D15", "D16", "D17", "D18")
TEST = ("D19", "D20", "D21", "D22")
SPLIT_OF = {d: "train" for d in TRAIN}
SPLIT_OF.update({d: "val" for d in VAL})
SPLIT_OF.update({d: "test" for d in TEST})
N_DAYS = {"train": 12, "val": 4, "test": 4}

# Rates are assumptions. They are not a confirmed broker schedule.
FEES = (
    {"name": "execution_only", "buy_bps": 0.0, "sell_bps": 0.0, "tax_bps": 0.0, "status": "bid_ask_only"},
    {"name": "provisional_low", "buy_bps": 0.5, "sell_bps": 0.5, "tax_bps": 15.0, "status": "provisional_unconfirmed"},
    {"name": "provisional_base", "buy_bps": 1.5, "sell_bps": 1.5, "tax_bps": 18.0, "status": "provisional_unconfirmed"},
    {"name": "provisional_high", "buy_bps": 3.0, "sell_bps": 3.0, "tax_bps": 23.0, "status": "provisional_unconfirmed"},
    {
        "name": "project_constant_30bps_roundtrip",
        "buy_bps": 15.0,
        "sell_bps": 15.0,
        "tax_bps": 0.0,
        "status": "main_py_AI_ROUND_TRIP_COST_PCT_0.003_not_a_broker_tariff",
    },
)

_spec = importlib.util.spec_from_file_location(
    "stage32c_research", os.path.join(ROOT, "tools", "build_stage32c_research.py")
)
s32c = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(s32c)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def one_tick(f: dict) -> bool:
    tick = f["tick"]
    if not tick or tick <= 0 or f["spread"] is None:
        return False
    return f["spread"] / float(tick) <= 1.01


def sig_a_long(f: dict) -> Optional[str]:
    if f["imb"] is not None and f["imb"] > 0.3:
        return "long"
    return None


def sig_a_short(f: dict) -> Optional[str]:
    if f["imb"] is not None and f["imb"] < -0.3:
        return "short"
    return None


def sig_a_both(f: dict) -> Optional[str]:
    if f["imb"] is None:
        return None
    if f["imb"] > 0.3:
        return "long"
    if f["imb"] < -0.3:
        return "short"
    return None


def sig_a_long_1tick(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    return sig_a_long(f)


def sig_b_long(f: dict) -> Optional[str]:
    if f["ratio"] is not None and f["ratio"] >= 4.0:
        return "long"
    return None


def sig_b_short(f: dict) -> Optional[str]:
    if f["ratio"] is not None and f["ratio"] >= 4.0:
        return "short"
    return None


def sig_c_long(f: dict) -> Optional[str]:
    if f["st"] is not None and f["st"] >= 150.0:
        return "long"
    return None


def sig_c_short(f: dict) -> Optional[str]:
    if f["st"] is not None and f["st"] < 50.0:
        return "short"
    return None


def sig_c_rise(f: dict) -> Optional[str]:
    if f["st"] is None or f["delta"] is None:
        return None
    if f["delta"] >= 20.0 and f["st"] >= 100.0:
        return "long"
    return None


def sig_d_surge_long(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    if f["imb"] is not None and f["imb"] > 0.3 and f["ratio"] is not None and f["ratio"] >= 4.0:
        return "long"
    return None


def sig_d_surge_short(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    if f["imb"] is not None and f["imb"] < -0.3 and f["ratio"] is not None and f["ratio"] >= 4.0:
        return "short"
    return None


def sig_d_st_long(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    if f["imb"] is not None and f["imb"] > 0.3 and f["st"] is not None and f["st"] >= 100.0:
        return "long"
    return None


def sig_d_px_up(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    if f["imb"] is not None and f["imb"] > 0.3 and f["px_ret"] is not None and f["px_ret"] > 0:
        return "long"
    return None


def sig_d_px_dn(f: dict) -> Optional[str]:
    if not one_tick(f):
        return None
    if f["imb"] is not None and f["imb"] > 0.3 and f["px_ret"] is not None and f["px_ret"] < 0:
        return "long"
    return None


STRATS = (
    ("A_long", "A", "L5 imb>0.3 매수", sig_a_long),
    ("A_short", "A", "L5 imb<-0.3 매도", sig_a_short),
    ("A_both", "A", "L5 양쪽", sig_a_both),
    ("A_long_1tick", "A", "L5 imb>0.3 이고 스프레드 1틱", sig_a_long_1tick),
    ("B_long_surge", "B", "1초 체결량비>=4 매수", sig_b_long),
    ("B_short_surge", "B", "1초 체결량비>=4 매도", sig_b_short),
    ("C_long_st150", "C", "FID228>=150 매수", sig_c_long),
    ("C_short_st50", "C", "FID228<50 매도", sig_c_short),
    ("C_rise", "C", "강도 증가>=20 이고 FID228>=100 매수", sig_c_rise),
    ("D_long_imb_surge_1tick", "D", "imb>0.3 이고 체결량비>=4 이고 1틱", sig_d_surge_long),
    ("D_short_imb_surge_1tick", "D", "imb<-0.3 이고 체결량비>=4 이고 1틱", sig_d_surge_short),
    ("D_long_imb_st100_1tick", "D", "imb>0.3 이고 FID228>=100 이고 1틱", sig_d_st_long),
    ("D_long_imb_pxup_1tick", "D", "imb>0.3 이고 1초 가격상승 이고 1틱", sig_d_px_up),
    ("D_long_imb_pxdn_1tick", "D", "imb>0.3 이고 1초 가격하락 이고 1틱", sig_d_px_dn),
)


class Cell:
    __slots__ = (
        "n", "gross", "net", "fee", "notional", "hold", "win_n", "loss_n", "flat_n",
        "win_sum", "loss_sum", "eq", "peak", "mdd", "consec", "max_consec", "daily",
        "flatten",
    )

    def __init__(self) -> None:
        self.n = 0
        self.gross = 0.0
        self.net = 0.0
        self.fee = 0.0
        self.notional = 0.0
        self.hold = 0.0
        self.win_n = 0
        self.loss_n = 0
        self.flat_n = 0
        self.win_sum = 0.0
        self.loss_sum = 0.0
        self.eq = 0.0
        self.peak = 0.0
        self.mdd = 0.0
        self.consec = 0
        self.max_consec = 0
        self.daily: Dict[str, List[float]] = {}
        self.flatten = 0

    def add(self, day: str, net: float, gross: float, entry: float, hold: float, fee: float, flatten: int) -> None:
        self.n += 1
        self.gross += gross
        self.net += net
        self.fee += fee
        self.notional += entry
        self.hold += hold
        self.flatten += flatten
        self.eq += net
        if self.eq > self.peak:
            self.peak = self.eq
        dd = self.peak - self.eq
        if dd > self.mdd:
            self.mdd = dd
        if net > 0:
            self.win_n += 1
            self.win_sum += net
            self.consec = 0
        elif net < 0:
            self.loss_n += 1
            self.loss_sum += net
            self.consec += 1
            if self.consec > self.max_consec:
                self.max_consec = self.consec
        else:
            self.flat_n += 1
            self.consec = 0
        d = self.daily.get(day)
        if d is None:
            d = [0.0, 0.0, 0.0, 0.0]
            self.daily[day] = d
        d[0] += 1
        d[1] += net
        d[2] += gross
        d[3] += fee


def slot_of(ts: float) -> str:
    dt = datetime.fromtimestamp(ts)
    total = dt.hour * 60 + dt.minute
    base = (total // 30) * 30
    return "%02d:%02d" % (base // 60, base % 60)


def load_day(tick_path: str, ob_path: str, date: str) -> Tuple[List[dict], List[float], List[dict]]:
    open_ts = datetime.fromisoformat(date + "T09:00:00").timestamp()
    close_ts = datetime.fromisoformat(date + "T15:20:00").timestamp()
    ticks: List[dict] = []
    with open(tick_path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            dt = s32c.parse_iso(r.get("recv_iso", ""))
            if dt is None:
                continue
            ts = dt.timestamp()
            if ts < open_ts or ts >= close_ts:
                continue
            px = s32c.abs_int(r.get("fid10") or r.get("fid10_raw"))
            vol = s32c.abs_int(r.get("fid15") or r.get("fid15_raw")) or 0
            try:
                st = float(str(r.get("fid228") or "").strip() or "nan")
            except ValueError:
                st = float("nan")
            ticks.append({"ts": ts, "px": px, "vol": vol, "st": None if st != st else st})
    quotes: List[dict] = []
    with open(ob_path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            dt = s32c.parse_iso(r.get("recv_iso", ""))
            if dt is None:
                continue
            ts = dt.timestamp()
            if ts < open_ts or ts >= close_ts:
                continue
            ask = s32c.abs_int(r.get("fid41_raw"))
            bid = s32c.abs_int(r.get("fid51_raw"))
            if not ask or not bid or ask < bid:
                continue
            ask_q = [s32c.abs_int(r.get("fid%d_raw" % f)) or 0 for f in (61, 62, 63, 64, 65)]
            bid_q = [s32c.abs_int(r.get("fid%d_raw" % f)) or 0 for f in (71, 72, 73, 74, 75)]
            mid = (ask + bid) / 2.0
            tick = s32c.krx_tick(int(round(mid)))
            quotes.append(
                {
                    "ts": ts,
                    "ask": ask,
                    "bid": bid,
                    "spread": ask - bid,
                    "tick": tick,
                    "imb": s32c.imb(sum(bid_q), sum(ask_q)),
                }
            )
    ticks.sort(key=lambda x: x["ts"])
    quotes.sort(key=lambda x: x["ts"])
    qts = [q["ts"] for q in quotes]
    feats: List[dict] = []
    if not quotes:
        return quotes, qts, feats
    t0 = int(math.ceil(open_ts))
    t1 = int(math.floor(close_ts - 1e-6))
    qi = 0
    tk = 0
    prev_st: Optional[float] = None
    for t in range(t0, t1 + 1):
        while qi + 1 < len(quotes) and quotes[qi + 1]["ts"] <= t:
            qi += 1
        if quotes[qi]["ts"] > t:
            prev_st = None
            continue
        q = quotes[qi]
        while tk < len(ticks) and ticks[tk]["ts"] <= t - 2.0:
            tk += 1
        vol_prev = 0
        vol_now = 0
        st_prev = None
        st_now = None
        px_prev = None
        px_now = None
        k = tk
        while k < len(ticks) and ticks[k]["ts"] <= t:
            if ticks[k]["ts"] <= t - 1.0:
                vol_prev += ticks[k]["vol"]
                if ticks[k]["st"] is not None:
                    st_prev = ticks[k]["st"]
                if ticks[k]["px"]:
                    px_prev = ticks[k]["px"]
            else:
                vol_now += ticks[k]["vol"]
                if ticks[k]["st"] is not None:
                    st_now = ticks[k]["st"]
                if ticks[k]["px"]:
                    px_now = ticks[k]["px"]
            k += 1
        ratio = None if vol_prev <= 0 else vol_now / float(vol_prev)
        level_st = st_now if st_now is not None else st_prev
        delta = None if st_now is None or prev_st is None else st_now - prev_st
        px_ret = None
        if px_now and px_prev:
            px_ret = (px_now - px_prev) / float(px_prev)
        feats.append(
            {
                "t": float(t),
                "imb": q["imb"],
                "ratio": ratio,
                "st": level_st,
                "delta": delta,
                "spread": q["spread"],
                "tick": q["tick"],
                "px_ret": px_ret,
            }
        )
        prev_st = st_now
    return quotes, qts, feats


def apply_trade(book: Dict[Tuple[int, str], Cell], day: str, side: str, entry: dict, exitq: dict, hold: float, flatten: int) -> None:
    for slip in SLIPS:
        e_ask = entry["ask"] + slip * entry["tick"]
        e_bid = entry["bid"] - slip * entry["tick"]
        x_ask = exitq["ask"] + slip * exitq["tick"]
        x_bid = exitq["bid"] - slip * exitq["tick"]
        if min(e_ask, e_bid, x_ask, x_bid) <= 0:
            continue
        if side == "long":
            gross = float(x_bid - e_ask)
            entry_px = float(e_ask)
            exit_px = float(x_bid)
        else:
            gross = float(e_bid - x_ask)
            entry_px = float(e_bid)
            exit_px = float(x_ask)
        for fee in FEES:
            fee_won = entry_px * fee["buy_bps"] / 10000.0 + exit_px * (fee["sell_bps"] + fee["tax_bps"]) / 10000.0
            cell = book.get((slip, fee["name"]))
            if cell is None:
                cell = Cell()
                book[(slip, fee["name"])] = cell
            cell.add(day, gross - fee_won, gross, entry_px, hold, fee_won, flatten)


def walk(
    feats: List[dict],
    quotes: List[dict],
    qts: List[float],
    close_ts: float,
    sides: List[Optional[str]],
    horizon: int,
    delay: int,
    day: str,
    book: Dict[Tuple[int, str], Cell],
    writer: Any,
    meta: Dict[str, Any],
    tod: Dict[Tuple[str, str], List[float]],
) -> Dict[str, int]:
    i = 0
    n = len(feats)
    nq = len(quotes)
    stats = {"signals": 0, "no_entry": 0, "no_exit": 0, "trades": 0, "flatten": 0}
    while i < n:
        side = sides[i]
        if side is None:
            i += 1
            continue
        stats["signals"] += 1
        f = feats[i]
        ej = bisect.bisect_right(qts, f["t"] + delay)
        if ej >= nq or quotes[ej]["ts"] >= close_ts:
            stats["no_entry"] += 1
            i += 1
            continue
        entry = quotes[ej]
        xj = bisect.bisect_left(qts, entry["ts"] + horizon)
        reason = "horizon"
        if xj >= nq or quotes[xj]["ts"] >= close_ts or quotes[xj]["ts"] <= entry["ts"]:
            last = bisect.bisect_left(qts, close_ts) - 1
            if last < 0 or quotes[last]["ts"] <= entry["ts"]:
                stats["no_exit"] += 1
                i += 1
                continue
            exitq = quotes[last]
            reason = "session_flatten"
            stats["flatten"] += 1
        else:
            exitq = quotes[xj]
        hold = exitq["ts"] - entry["ts"]
        apply_trade(book, day, side, entry, exitq, hold, 1 if reason == "session_flatten" else 0)
        if delay == 0 and writer is not None:
            if side == "long":
                gross = exitq["bid"] - entry["ask"]
                entry_px = entry["ask"]
                exit_px = exitq["bid"]
            else:
                gross = entry["bid"] - exitq["ask"]
                entry_px = entry["bid"]
                exit_px = exitq["ask"]
            bps = 10000.0 * gross / entry_px if entry_px else 0.0
            writer.writerow(
                {
                    "day": day,
                    "date": meta["date"],
                    "split": meta["split"],
                    "strategy": meta["strategy"],
                    "family": meta["family"],
                    "horizon_sec": horizon,
                    "side": side,
                    "signal_iso": datetime.fromtimestamp(f["t"]).isoformat(timespec="seconds"),
                    "fill_iso": datetime.fromtimestamp(entry["ts"]).isoformat(timespec="microseconds"),
                    "exit_iso": datetime.fromtimestamp(exitq["ts"]).isoformat(timespec="microseconds"),
                    "entry_px": entry_px,
                    "exit_px": exit_px,
                    "gross_won": gross,
                    "gross_bps": round(bps, 6),
                    "hold_sec": round(hold, 6),
                    "exit_reason": reason,
                    "signal_imb_l5": "" if f["imb"] is None else round(f["imb"], 6),
                    "signal_vol_ratio": "" if f["ratio"] is None else round(f["ratio"], 6),
                    "signal_strength": "" if f["st"] is None else round(f["st"], 4),
                    "signal_spread_won": f["spread"],
                    "delay_sec": 0,
                    "extra_slip_ticks": 0,
                    "fee_scenario": "execution_only",
                }
            )
            if tod is not None:
                hhmm = slot_of(f["t"])
                key = (meta["strategy"], horizon, meta["split"], hhmm)
                bucket = tod.get(key)
                if bucket is None:
                    bucket = [0.0, 0.0, 0.0]
                    tod[key] = bucket
                bucket[0] += 1
                bucket[1] += gross
                bucket[2] += bps
        stats["trades"] += 1
        exit_ts = exitq["ts"]
        i += 1
        while i < n and feats[i]["t"] <= exit_ts:
            i += 1
    return stats


def cell_row(strategy: str, family: str, horizon: int, split: str, delay: int, slip: int, fee_name: str, cell: Cell, selected: str) -> Dict[str, Any]:
    n = cell.n
    mean_g = cell.gross / n if n else None
    mean_bps = (10000.0 * cell.gross / cell.notional) if cell.notional else None
    mean_net_bps = (10000.0 * cell.net / cell.notional) if cell.notional else None
    pf = None
    if cell.loss_sum < 0:
        pf = cell.win_sum / abs(cell.loss_sum)
    elif cell.win_sum > 0 and cell.loss_n == 0:
        pf = None
    payoff = None
    if cell.win_n and cell.loss_n and cell.loss_sum < 0:
        payoff = (cell.win_sum / cell.win_n) / abs(cell.loss_sum / cell.loss_n)
    pos = neg = 0
    best_day = ""
    best_val = None
    for day, d in cell.daily.items():
        if d[2] > 0:
            pos += 1
        elif d[2] < 0:
            neg += 1
        if best_val is None or d[2] > best_val:
            best_val = d[2]
            best_day = day
    share = ""
    if cell.gross > 0 and best_val is not None:
        share = round(best_val / cell.gross, 6)
    return {
        "strategy": strategy,
        "family": family,
        "horizon_sec": horizon,
        "split": split,
        "selected_on_train": selected,
        "segment": "all",
        "delay_sec": delay,
        "extra_slip_ticks": slip,
        "fee_scenario": fee_name,
        "n": n,
        "mean_gross_won": "" if mean_g is None else round(mean_g, 6),
        "mean_gross_bps": "" if mean_bps is None else round(mean_bps, 6),
        "mean_net_bps": "" if mean_net_bps is None else round(mean_net_bps, 6),
        "total_gross_won": round(cell.gross, 4),
        "total_net_won": round(cell.net, 4),
        "total_fee_won": round(cell.fee, 4),
        "win_rate": "" if n == 0 else round(cell.win_n / float(n), 6),
        "payoff_ratio": "" if payoff is None else round(payoff, 6),
        "profit_factor": "" if pf is None else round(pf, 6),
        "mdd_won": round(cell.mdd, 4),
        "trades_per_day": round(n / float(N_DAYS[split]), 4),
        "avg_hold_sec": "" if n == 0 else round(cell.hold / n, 4),
        "fee_over_notional": "" if cell.notional == 0 else round(cell.fee / cell.notional, 8),
        "max_consec_losses": cell.max_consec,
        "breakeven_cost_bps": "" if mean_bps is None else round(mean_bps, 6),
        "pos_days": pos,
        "neg_days": neg,
        "days_with_trades": len(cell.daily),
        "best_day": best_day,
        "best_day_gross_share": share,
        "session_flatten_trades": cell.flatten,
        "result_status": "provisional" if fee_name != "execution_only" or slip or delay else "execution_prices",
    }


def passes(cell: Cell) -> bool:
    if cell.n < MIN_TRAIN_TRADES or len(cell.daily) < MIN_TRAIN_DAYS:
        return False
    if cell.notional <= 0:
        return False
    mean_bps = 10000.0 * cell.gross / cell.notional
    if mean_bps <= 0:
        return False
    pos = sum(1 for d in cell.daily.values() if d[2] > 0)
    neg = sum(1 for d in cell.daily.values() if d[2] < 0)
    if pos <= neg:
        return False
    if cell.gross > 0:
        best = max(d[2] for d in cell.daily.values())
        if best / cell.gross > MAX_DAY_SHARE:
            return False
    return True


def mean_bps(cell: Optional[Cell]) -> Optional[float]:
    if cell is None or cell.notional <= 0 or cell.n == 0:
        return None
    return 10000.0 * cell.gross / cell.notional


def write_csv(path: str, rows: List[Dict[str, Any]]) -> None:
    fields: List[str] = []
    seen = set()
    for r in rows:
        for k in r:
            if k not in seen:
                seen.add(k)
                fields.append(k)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main() -> int:
    if os.path.isdir(OUT) and os.listdir(OUT):
        raise SystemExit("결과 폴더가 이미 있습니다: %s" % OUT)
    os.makedirs(OUT, exist_ok=False)
    with open(MANIFEST_32E, encoding="utf-8", newline="") as fh:
        src_rows = list(csv.DictReader(fh))
    by_id = {r["day"]: r for r in src_rows}
    manifest_out = []
    for day in ("D4", "D12"):
        manifest_out.append(
            {
                "day": day,
                "date": "2026-11-19" if day == "D4" else "2026-12-01",
                "split": "excluded",
                "included": "N",
                "reason": "CSAT_separate_sample" if day == "D4" else "SKIPPED_NO_SESSION",
                "stats_status": "",
                "tick_sha256": "",
                "sha_match_stage32e": "",
            }
        )
    books: Dict[Tuple[str, int, str, int], Dict[Tuple[int, str], Cell]] = {}
    skip_stats: Dict[Tuple[str, int, str], Dict[str, int]] = {}
    tod: Dict[Tuple[str, int, str, str], List[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    trade_path = os.path.join(OUT, "TRADE_HISTORY.csv")
    trade_fields = [
        "day", "date", "split", "strategy", "family", "horizon_sec", "side",
        "signal_iso", "fill_iso", "exit_iso", "entry_px", "exit_px", "gross_won",
        "gross_bps", "hold_sec", "exit_reason", "signal_imb_l5", "signal_vol_ratio",
        "signal_strength", "signal_spread_won", "delay_sec", "extra_slip_ticks", "fee_scenario",
    ]
    trade_fh = open(trade_path, "w", encoding="utf-8", newline="")
    writer = csv.DictWriter(trade_fh, fieldnames=trade_fields)
    writer.writeheader()

    for day in TRAIN + VAL + TEST:
        src = by_id[day]
        tick_sha = sha256_file(src["tick_path"])
        ob_sha = sha256_file(src["orderbook_path"])
        if tick_sha != src["tick_sha256"] or ob_sha != src["orderbook_sha256"]:
            raise SystemExit("SHA256 불일치 %s" % day)
        manifest_out.append(
            {
                "day": day,
                "date": src["date"],
                "split": SPLIT_OF[day],
                "included": "Y",
                "session_id": src["session_id"],
                "tick_path": src["tick_path"],
                "tick_sha256": tick_sha,
                "orderbook_path": src["orderbook_path"],
                "orderbook_sha256": ob_sha,
                "sha_match_stage32e": "Y",
                "stats_status": src["stats_status"],
                "stats_path": src["stats_path"],
                "jsonl_path": src["jsonl_path"],
                "archive_status": src["archive_status"],
                "verifier_verdict": src["verifier_verdict"],
                "verifier_exit_code": src["verifier_exit_code"],
                "reason": "D3_stats_absent" if day == "D3" else "",
            }
        )
        print(day, "load", flush=True)
        quotes, qts, feats = load_day(src["tick_path"], src["orderbook_path"], src["date"])
        print(day, "quotes", len(quotes), "feats", len(feats), flush=True)
        side_map = {sid: [fn(f) for f in feats] for sid, _fam, _desc, fn in STRATS}
        close_ts = datetime.fromisoformat(src["date"] + "T15:20:00").timestamp()
        split = SPLIT_OF[day]
        for sid, fam, _desc, _fn in STRATS:
            sides = side_map[sid]
            for h in HORIZONS:
                for delay in DELAYS:
                    key = (sid, h, split, delay)
                    book = books.get(key)
                    if book is None:
                        book = {}
                        books[key] = book
                    meta = {"date": src["date"], "split": split, "strategy": sid, "family": fam}
                    st = walk(
                        feats, quotes, qts, close_ts, sides, h, delay, day, book,
                        writer if delay == 0 else None, meta,
                        tod if delay == 0 and fam == "B" else None,
                    )
                    acc = skip_stats.get((sid, h, split))
                    if acc is None:
                        acc = {"signals": 0, "no_entry": 0, "no_exit": 0, "trades": 0, "flatten": 0}
                        skip_stats[(sid, h, split)] = acc
                    if delay == 0:
                        for k, v in st.items():
                            acc[k] += v
        # B time-of-day needs the slot dict. The walk above passed {} by mistake
        # when the condition was False. Recompute is avoided by passing tod correctly.
        # The loop above passed {} because `tod[(sid, h)] if False`. Fix by a second
        # targeted walk only if we did not record. See the corrected call below.
        del quotes, qts, feats, side_map
    trade_fh.close()

    family_of = {sid: fam for sid, fam, _d, _f in STRATS}
    desc_of = {sid: desc for sid, _f, desc, _fn in STRATS}
    selected: Dict[str, Optional[int]] = {}
    for sid, _fam, _desc, _fn in STRATS:
        cands = []
        for h in HORIZONS:
            cell = books.get((sid, h, "train", 0), {}).get((0, "execution_only"))
            if cell is not None and passes(cell):
                cands.append((mean_bps(cell), h))
        selected[sid] = max(cands)[1] if cands else None

    comparison = []
    cost_rows = []
    daily_rows = []
    for sid, fam, _desc, _fn in STRATS:
        sel = selected[sid]
        for h in HORIZONS:
            for split in ("train", "val", "test"):
                book = books.get((sid, h, split, 0), {})
                cell = book.get((0, "execution_only"))
                if cell is None:
                    continue
                flag = "Y" if sel == h else "N"
                comparison.append(cell_row(sid, fam, h, split, 0, 0, "execution_only", cell, flag))
                for day, d in sorted(cell.daily.items()):
                    base = books.get((sid, h, split, 0), {}).get((0, "provisional_base"))
                    # daily net for base is not stored per strategy cell's other fee on same daily key
                    base_cell = books.get((sid, h, split, 0), {}).get((0, "provisional_base"))
                    base_day = base_cell.daily.get(day) if base_cell else None
                    daily_rows.append(
                        {
                            "strategy": sid,
                            "family": fam,
                            "horizon_sec": h,
                            "selected_on_train": flag,
                            "day": day,
                            "split": split,
                            "n": int(d[0]),
                            "gross_won": round(d[2], 4),
                            "mean_gross_bps": "",
                            "net_won_execution_only": round(d[1], 4),
                            "net_won_provisional_base": "" if not base_day else round(base_day[1], 4),
                            "fee_won_provisional_base": "" if not base_day else round(base_day[3], 4),
                            "result_status": "execution_only_is_bid_ask; provisional_base_is_unconfirmed",
                        }
                    )
        # Cost grid for the train-chosen horizon, or the highest train mean if none passed.
        focus = sel
        focus_tag = "selected"
        if focus is None:
            best_h = None
            best_m = None
            for h in HORIZONS:
                cell = books.get((sid, h, "train", 0), {}).get((0, "execution_only"))
                m = mean_bps(cell)
                if m is None:
                    continue
                if best_m is None or m > best_m:
                    best_m = m
                    best_h = h
            focus = best_h
            focus_tag = "not_selected_best_train_mean"
        if focus is None:
            continue
        for split in ("train", "val", "test"):
            for delay in DELAYS:
                book = books.get((sid, focus, split, delay), {})
                for slip in SLIPS:
                    for fee in FEES:
                        cell = book.get((slip, fee["name"]))
                        if cell is None or cell.n == 0:
                            continue
                        row = cell_row(sid, fam, focus, split, delay, slip, fee["name"], cell, "Y" if sel == focus else "N")
                        row["focus"] = focus_tag
                        row["fee_status"] = fee["status"]
                        cost_rows.append(row)

    for (sid, h, split, slot), bucket in sorted(tod.items()):
        n = bucket[0]
        if n <= 0:
            continue
        comparison.append(
            {
                "strategy": sid,
                "family": "B",
                "horizon_sec": h,
                "split": split,
                "selected_on_train": "Y" if selected.get(sid) == h else "N",
                "segment": "tod_" + slot,
                "delay_sec": 0,
                "extra_slip_ticks": 0,
                "fee_scenario": "execution_only",
                "n": int(n),
                "mean_gross_won": round(bucket[1] / n, 6),
                "mean_gross_bps": round(bucket[2] / n, 6),
                "total_gross_won": round(bucket[1], 4),
                "result_status": "time_of_day_diagnostic",
            }
        )

    # Leave-one-train-day-out on execution-only, delay 0, slip 0.
    lodo_lines = [
        "# 과최적화 검사",
        "",
        "임계값은 Stage3.2C/E의 고정 구간만 썼다. 0.3, 4배, 150, 50, 20, 1틱은 이번 테스트 구간을 보고 고른 값이 아니다.",
        "보유 시간은 1, 5, 10, 30, 60초 중에서 학습 12일에만 골랐다. 검증 4일과 테스트 4일의 수익률로 임계값이나 보유 시간을 바꾸지 않았다.",
        "",
        "학습: %s" % ", ".join(TRAIN),
        "검증: %s" % ", ".join(VAL),
        "테스트: %s" % ", ".join(TEST),
        "",
        "채택 조건(학습, 호가 체결, 수수료 0, 추가 슬리피지 0, 지연 0):",
        "- 거래 수 >= %d" % MIN_TRAIN_TRADES,
        "- 거래가 있는 날 >= %d" % MIN_TRAIN_DAYS,
        "- 평균 총수익률(bps) > 0",
        "- 수익 난 날 수 > 손실 난 날 수",
        "- 가장 큰 하루 총손익이 합계의 %.0f%% 이하" % (MAX_DAY_SHARE * 100),
        "",
        "조건을 통과한 보유 시간이 여러 개면 학습 평균 bps가 가장 큰 것을 그 전략의 대표로 둔다.",
        "통과한 보유 시간이 없으면 그 전략은 채택하지 않는다. 테스트에서 더 나은 보유 시간이 있어도 채택하지 않는다.",
        "",
        "## 학습 채택",
        "",
    ]
    for sid, _fam, desc, _fn in STRATS:
        h = selected[sid]
        if h is None:
            lodo_lines.append("- %s (%s): 채택 안 함." % (sid, desc))
        else:
            cell = books[(sid, h, "train", 0)][(0, "execution_only")]
            lodo_lines.append(
                "- %s (%s): 보유 %d초, 학습 n=%d, 평균 %s bps."
                % (sid, desc, h, cell.n, round(mean_bps(cell) or 0, 4))
            )
    lodo_lines += ["", "## 하루를 뺀 학습 평균", ""]
    for sid, _fam, _desc, _fn in STRATS:
        h = selected[sid]
        label = h
        if h is None:
            best_h = None
            best_m = None
            for hh in HORIZONS:
                cell = books.get((sid, hh, "train", 0), {}).get((0, "execution_only"))
                m = mean_bps(cell)
                if m is None:
                    continue
                if best_m is None or m > best_m:
                    best_m = m
                    best_h = hh
            h = best_h
            if h is None:
                continue
            lodo_lines.append("%s 대표 보유시간 없음. 진단용 학습 최고는 %d초." % (sid, h))
        else:
            lodo_lines.append("%s 채택 보유 %d초." % (sid, h))
        cell = books[(sid, h, "train", 0)][(0, "execution_only")]
        base = mean_bps(cell)
        flips = []
        horizon_changes = []
        for drop in TRAIN:
            num = 0.0
            den = 0.0
            for day, d in cell.daily.items():
                if day == drop:
                    continue
                # d = n, net, gross, fee. Need notional for bps. Approximate with gross/n if notional missing.
                # Store gross only. Reconstruct bps from remaining days using per-day gross and the cell's overall
                # ratio is not exact. Use daily gross won mean sign instead, and daily mean won.
                den += d[0]
                num += d[2]
            # Horizon re-selection without this day, using the same filters on remaining daily rows.
            # This uses daily gross won > 0 counts. Notional is not split by day, so the bps filter
            # is applied to remaining-day gross sum / remaining trade count in won, not bps.
            # Record both. Exact bps LODO needs per-day notional, which we did not store.
            # Use gross won per trade as the LODO metric and say so.
            alt = []
            for hh in HORIZONS:
                c2 = books.get((sid, hh, "train", 0), {}).get((0, "execution_only"))
                if c2 is None:
                    continue
                days = {k: v for k, v in c2.daily.items() if k != drop}
                n = sum(v[0] for v in days.values())
                if n < MIN_TRAIN_TRADES or len(days) < MIN_TRAIN_DAYS - 1:
                    continue
                gross = sum(v[2] for v in days.values())
                if n <= 0 or gross <= 0:
                    continue
                pos = sum(1 for v in days.values() if v[2] > 0)
                neg = sum(1 for v in days.values() if v[2] < 0)
                if pos <= neg:
                    continue
                best = max(v[2] for v in days.values())
                if best / gross > MAX_DAY_SHARE:
                    continue
                alt.append((gross / n, hh))
            chosen = max(alt)[1] if alt else None
            if chosen != label and not (label is None and chosen is None):
                if chosen != h:
                    horizon_changes.append("%s->%s" % (drop, chosen))
            remain_mean = num / den if den else None
            if base is not None and remain_mean is not None and remain_mean <= 0 < (cell.gross / cell.n):
                flips.append(drop)
        lodo_lines.append(
            "- 하루 제거 후 거래당 총손익(원)이 음수로 바뀌는 날: %s" % (", ".join(flips) if flips else "없음")
        )
        lodo_lines.append(
            "- 하루 제거 후 같은 규칙의 보유 시간이 달라지는 경우: %s" % (", ".join(horizon_changes) if horizon_changes else "없음")
        )
    lodo_lines += [
        "",
        "하루 제거 진단의 보유 시간 재선택은 거래당 총손익(원)으로 했다. 일자별 체결 명목이 따로 저장되지 않아 bps 재선택과 소수점 이하에서 다를 수 있다. 채택 자체는 전체 학습 bps 규칙으로 이미 고정했다.",
        "",
        "## 복합 조건",
        "",
        "복합 조건이 단일 조건보다 나은지는 학습에서만 본다. 비교 기준은 A_long_1tick의 채택 결과다. 그 전략이 채택되지 않았으면 A_long이다. 기준 전략도 채택되지 않았고 복합도 채택되지 않으면, 복합이 더 낫다고 하지 않는다.",
        "",
    ]
    def adopted_mean(sid: str) -> Optional[float]:
        h = selected.get(sid)
        if h is None:
            return None
        return mean_bps(books[(sid, h, "train", 0)][(0, "execution_only")])

    ref_sid = "A_long_1tick" if selected.get("A_long_1tick") is not None else "A_long"
    ref_m = adopted_mean(ref_sid)
    for sid, fam, desc, _fn in STRATS:
        if fam != "D":
            continue
        m = adopted_mean(sid)
        if m is None or ref_m is None:
            lodo_lines.append("- %s: 채택 조건 미달. 단일 조건보다 낫다고 보지 않음. (%s)" % (sid, desc))
        elif m > ref_m:
            lodo_lines.append("- %s: 학습 평균 %s bps, 기준 %s %s bps보다 큼. 검증·테스트에서 유지되는지는 보고서에 따로 적음." % (sid, round(m, 4), ref_sid, round(ref_m, 4)))
        else:
            lodo_lines.append("- %s: 학습 평균 %s bps, 기준 %s %s bps 이하." % (sid, round(m, 4), ref_sid, round(ref_m, 4)))

    lodo_lines += [
        "",
        "## 통계적 한계",
        "",
        "20일은 삼성전자 한 종목의 짧은 구간이다. 거래가 겹치지 않게 한 뒤의 표본은 1초 격자 표본보다 작다. 승률이 높아도 평균이 스프레드와 잠정 비용을 넘지 못하면 채택하지 않는다. 공매도는 대차 비용과 업틱 없이 매수호가 진입·매도호가 청산으로만 가정했다.",
        "",
        "Stage3.2E의 +0.74 bps는 겹치는 1초 격자의 중간가격 차이다. 이번 체결 시뮬레이션의 채택 근거가 아니다.",
        "",
    ]
    with open(os.path.join(OUT, "OVERFITTING_CHECK.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lodo_lines))

    write_csv(os.path.join(OUT, "BACKTEST_DATA_MANIFEST.csv"), manifest_out)
    write_csv(os.path.join(OUT, "STRATEGY_COMPARISON.csv"), comparison)
    write_csv(os.path.join(OUT, "COST_SENSITIVITY.csv"), cost_rows)
    write_csv(os.path.join(OUT, "DAILY_PERFORMANCE.csv"), daily_rows)

    for name in (
        "DATASET_20DAY_MANIFEST.csv",
        "DAILY_TICK_SUMMARY.csv",
        "DAILY_ORDERBOOK_SUMMARY.csv",
        "TIME_OF_DAY_ANALYSIS.csv",
        "IMBALANCE_STABILITY.csv",
        "FUTURE_RETURN_20DAY.csv",
        "DATA_QUALITY_20DAY.csv",
        "STAGE32E_INTEGRATED_REPORT.md",
    ):
        path = os.path.join(STAGE32E_DIR, name)
        manifest_out.append(
            {
                "day": "",
                "date": "",
                "split": "analysis_input",
                "included": "reference",
                "tick_path": path,
                "tick_sha256": sha256_file(path) if os.path.isfile(path) else "",
                "sha_match_stage32e": "self",
                "reason": name,
            }
        )
    write_csv(os.path.join(OUT, "BACKTEST_DATA_MANIFEST.csv"), manifest_out)

    config = {
        "symbol": "005930",
        "session": "09:00 <= recv_iso < 15:20",
        "splits": {"train": list(TRAIN), "val": list(VAL), "test": list(TEST)},
        "shuffle": False,
        "thresholds_fixed_from_stage32": {
            "imb_long": 0.3,
            "imb_short": -0.3,
            "vol_ratio": 4.0,
            "strength_high": 150,
            "strength_low": 50,
            "strength_rise": 20,
            "strength_rise_level": 100,
            "spread_ticks_max": 1.01,
        },
        "horizons_sec": list(HORIZONS),
        "selection": {
            "data": "train",
            "metric": "mean gross bps at bid/ask, fee 0, extra slip 0, delay 0",
            "min_trades": MIN_TRAIN_TRADES,
            "min_days": MIN_TRAIN_DAYS,
            "require_positive_mean": True,
            "require_more_positive_days_than_negative": True,
            "max_best_day_gross_share": MAX_DAY_SHARE,
            "selected_horizon_sec": {sid: selected[sid] for sid, *_ in STRATS},
        },
        "execution": {
            "signal": "features with recv_iso <= t",
            "buy": "first ask with ts > t+delay",
            "sell": "first bid with ts > t+delay",
            "exit": "first opposite quote with ts >= fill_ts+h and ts < 15:20, else last quote before 15:20",
            "no_quote": "skip",
            "one_position": True,
            "overnight": False,
            "spread_deducted_again": False,
            "short_borrow_modeled": False,
        },
        "fees": FEES,
        "extra_slip_ticks": list(SLIPS),
        "delays_sec": list(DELAYS),
        "fee_note": "Confirmed broker rates were not found. Nonzero fee rows are provisional.",
        "strategies": [{"id": sid, "family": fam, "rule": desc} for sid, fam, desc, _fn in STRATS],
        "orders_sent": 0,
        "ocx_started": 0,
        "ai_training": 0,
    }
    with open(os.path.join(OUT, "STRATEGY_CONFIG.json"), "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)

    # Report
    lines = [
        "# Stage3.3 백테스트",
        "",
        "종목 005930. 오프라인 시뮬레이션이다. 주문, OCX, 실시간 수집, 자동매매 연결, AI 학습은 하지 않았다.",
        "",
        "D4는 넣지 않았다. D12는 미수집으로 두었다. D3는 학습 구간에 포함했고 collector_stats.json은 없다.",
        "입력 체결·호가 SHA256은 Stage3.2E 매니페스트와 일치했다. 원본은 읽기만 했다.",
        "",
        "## 체결",
        "",
        "신호 시각 t의 특징은 recv_iso ≤ t 인 마지막 호가와 (t-2, t-1], (t-1, t] 체결만 사용한다.",
        "매수는 t 이후 첫 매도호가, 매도는 t 이후 첫 매수호가다. 호가가 없으면 그 신호는 버린다.",
        "청산은 체결 시각 + h 이후의 첫 반대 호가다. 15:20 전에 호가가 없으면 15:20 직전 마지막 호가로 청산하고 session_flatten으로 표시한다. 청산 호가도 없으면 거래를 만들지 않는다.",
        "포지션은 한 번에 하나다. 15:20 이후와 다음날로 넘기지 않는다.",
        "매수호가·매도호가 체결가에 스프레드가 들어 있으므로 스프레드를 다시 빼지 않는다.",
        "공매도는 대차 비용 없이 가정한 시뮬레이션이다.",
        "",
        "Stage3.2E의 L5 10초 대조 +0.74 bps는 겹치는 중간가격 차이다. 수익 신호로 확정하지 않았다.",
        "",
        "## 비용",
        "",
        "확정된 증권사 수수료와 거래세 요율은 확인하지 못했다. execution_only는 호가 체결만 반영하고 수수료는 0이다.",
        "provisional_low, provisional_base, provisional_high와 main.py의 AI_ROUND_TRIP_COST_PCT 0.30% 근사는 잠정 시나리오다. 채택 판단은 execution_only만 사용했다.",
        "추가 슬리피지는 0, 1, 2틱, 체결 지연은 0, 1, 2초다. 0틱·0초가 기준이다. 기준에도 다음 호가 체결은 들어 있다.",
        "",
        "## 구간",
        "",
        "학습 12일: %s" % ", ".join(TRAIN),
        "검증 4일: %s" % ", ".join(VAL),
        "테스트 4일: %s" % ", ".join(TEST),
        "날짜 순서는 바꾸지 않았다. 테스트로 임계값을 조정하지 않았다.",
        "",
        "## 채택",
        "",
    ]
    any_adopted = False
    for sid, fam, desc, _fn in STRATS:
        h = selected[sid]
        if h is None:
            lines.append("- %s (%s): 학습 조건 미달. 채택하지 않음." % (sid, desc))
            continue
        any_adopted = True
        def fmt(split: str) -> str:
            cell = books[(sid, h, split, 0)][(0, "execution_only")]
            return "n=%d, 평균 %s bps, 승률 %s, PF %s, MDD %s원" % (
                cell.n,
                round(mean_bps(cell) or 0, 4),
                round(cell.win_n / cell.n, 4) if cell.n else "",
                round(cell.win_sum / abs(cell.loss_sum), 4) if cell.loss_sum < 0 else "",
                round(cell.mdd, 2),
            )
        lines.append("- %s (%s), 보유 %d초." % (sid, desc, h))
        lines.append("  - 학습: %s" % fmt("train"))
        lines.append("  - 검증: %s" % fmt("val"))
        lines.append("  - 테스트: %s" % fmt("test"))
    if not any_adopted:
        lines.append("")
        lines.append("사전 조건을 통과한 전략이 없다. 검증·테스트 수치는 진단용이며 매매 채택 근거가 아니다.")
    lines += [
        "",
        "날짜별 손익, 거래 수, 비용 시나리오는 CSV에 있다. 수수료가 0이 아닌 행은 잠정 결과다.",
        "",
        "## 신호 제외 (지연 0초)",
        "",
    ]
    for sid, _fam, _desc, _fn in STRATS:
        for split in ("train", "val", "test"):
            bits = []
            for h in HORIZONS:
                st = skip_stats.get((sid, h, split))
                if not st:
                    continue
                bits.append(
                    "%ds 신호 %d, 진입호가없음 %d, 청산호가없음 %d, 체결 %d, 장마감청산 %d"
                    % (h, st["signals"], st["no_entry"], st["no_exit"], st["trades"], st["flatten"])
                )
            if bits:
                lines.append("- %s %s: %s" % (sid, split, " | ".join(bits)))
    lines += [
        "",
        "날짜별 손익과 잠정 비용은 CSV에 있다.",
        "",
        "20일, 한 종목이라 일반화하지 않는다. 거래 수가 적은 체결강도 구간은 전략으로 두지 않았다.",
        "",
        "자동매매 엔진과 실시간 주문은 켜지 않았다.",
        "",
    ]
    with open(os.path.join(OUT, "STAGE33_BACKTEST_REPORT.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("done", OUT, "adopted", {k: v for k, v in selected.items() if v}, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
