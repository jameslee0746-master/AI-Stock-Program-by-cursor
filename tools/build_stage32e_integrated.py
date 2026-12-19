"""Stage3.2E offline integration. Read-only inputs. No orders, OCX, or training.

Formulas match tools/build_stage32b_analysis.py and tools/build_stage32c_research.py.
Feature clock for the continuous study stops at 15:20. Quotes through 15:30 may be
the future mid. After-hours quotes are not used as future mids.
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import os
import statistics
from collections import defaultdict
from datetime import datetime, time
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCALP = os.path.join(ROOT, "data", "scalp")
LOGS = os.path.join(ROOT, "logs")
VERIFY = os.path.join(ROOT, "log", "stage0_verify")
OUT = os.path.join(SCALP, "analysis", "stage32e_integrated")
V2_SENTINEL = os.path.join(
    SCALP, "analysis", "stage31_5day_v2", "stage32b_analysis", "STAGE32B_ANALYSIS_REPORT.md"
)

T_OPEN = time(9, 0, 0)
T_AUCTION = time(15, 20, 0)
T_CLOSE = time(15, 30, 0)
HORIZONS = (1, 5, 10, 30, 60)
FLAT_BPS = 0.5

_spec = importlib.util.spec_from_file_location(
    "stage32c_research", os.path.join(ROOT, "tools", "build_stage32c_research.py")
)
s32c = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(s32c)

DAYS = [
    {"id": "D1", "date": "2026-11-16", "ymd": "20261116", "sid": "s2c-2ce377909284", "arch": "20261116_073049_s2c-2ce377909284", "jsonl": "stage2c_login_only_20261116_073049_2ce377909284.jsonl", "verify": "stage31_verify_20261116_073049_s2c-2ce377909284.json"},
    {"id": "D2", "date": "2026-11-17", "ymd": "20261117", "sid": "s2c-d0f21c502633", "arch": "20261117_072934_s2c-d0f21c502633", "jsonl": "stage2c_login_only_20261117_072934_d0f21c502633.jsonl", "verify": "stage31_verify_20261117_072934_s2c-d0f21c502633.json"},
    {"id": "D3", "date": "2026-11-18", "ymd": "20261118", "sid": "s2c-0f83412d71ea", "arch": "", "jsonl": "stage2c_login_only_20261118_073219_0f83412d71ea.jsonl", "verify": "stage31_verify_20261118_073219_s2c-0f83412d71ea.json"},
    {"id": "D5", "date": "2026-11-20", "ymd": "20261120", "sid": "s2c-12bc8ee0df21", "arch": "20261120_072832_s2c-12bc8ee0df21", "jsonl": "stage2c_login_only_20261120_072832_12bc8ee0df21.jsonl", "verify": "stage31_verify_20261120_072832_s2c-12bc8ee0df21.json"},
    {"id": "D6", "date": "2026-11-23", "ymd": "20261123", "sid": "s2c-1672c105268c", "arch": "20261123_072415_s2c-1672c105268c", "jsonl": "stage2c_login_only_20261123_072415_1672c105268c.jsonl", "verify": "stage31_verify_20261123_072415_s2c-1672c105268c.json"},
    {"id": "D7", "date": "2026-11-24", "ymd": "20261124", "sid": "s2c-e8152e9df112", "arch": "20261124_072657_s2c-e8152e9df112", "jsonl": "stage2c_login_only_20261124_072657_e8152e9df112.jsonl", "verify": "stage31_verify_20261124_072657_s2c-e8152e9df112.json"},
    {"id": "D8", "date": "2026-11-25", "ymd": "20261125", "sid": "s2c-ac52634b7419", "arch": "20261125_072750_s2c-ac52634b7419", "jsonl": "stage2c_login_only_20261125_072750_ac52634b7419.jsonl", "verify": "stage31_verify_20261125_072750_s2c-ac52634b7419.json"},
    {"id": "D9", "date": "2026-11-26", "ymd": "20261126", "sid": "s2c-249c199d34e7", "arch": "20261126_072555_s2c-249c199d34e7", "jsonl": "stage2c_login_only_20261126_072555_249c199d34e7.jsonl", "verify": "stage31_verify_20261126_072555_s2c-249c199d34e7.json"},
    {"id": "D10", "date": "2026-11-27", "ymd": "20261127", "sid": "s2c-aa8763557959", "arch": "20261127_072655_s2c-aa8763557959", "jsonl": "stage2c_login_only_20261127_072655_aa8763557959.jsonl", "verify": "stage31_verify_20261127_072655_s2c-aa8763557959.json"},
    {"id": "D11", "date": "2026-11-30", "ymd": "20261130", "sid": "s2c-2a309a90162a", "arch": "20261130_072440_s2c-2a309a90162a", "jsonl": "stage2c_login_only_20261130_072440_2a309a90162a.jsonl", "verify": "stage31_verify_20261130_072440_s2c-2a309a90162a.json"},
    {"id": "D13", "date": "2026-12-02", "ymd": "20261202", "sid": "s2c-f9762278d922", "arch": "20261202_072848_s2c-f9762278d922", "jsonl": "stage2c_login_only_20261202_072848_f9762278d922.jsonl", "verify": "stage31_verify_20261202_072848_s2c-f9762278d922.json"},
    {"id": "D14", "date": "2026-12-03", "ymd": "20261203", "sid": "s2c-97f317a0c932", "arch": "20261203_071740_s2c-97f317a0c932", "jsonl": "stage2c_login_only_20261203_071740_97f317a0c932.jsonl", "verify": "stage31_verify_20261203_071740_s2c-97f317a0c932.json"},
    {"id": "D15", "date": "2026-12-04", "ymd": "20261204", "sid": "s2c-84027421c00e", "arch": "20261204_072337_s2c-84027421c00e", "jsonl": "stage2c_login_only_20261204_072337_84027421c00e.jsonl", "verify": "stage31_verify_20261204_072337_s2c-84027421c00e.json"},
    {"id": "D16", "date": "2026-12-07", "ymd": "20261207", "sid": "s2c-b518fad0a8eb", "arch": "20261207_072423_s2c-b518fad0a8eb", "jsonl": "stage2c_login_only_20261207_072423_b518fad0a8eb.jsonl", "verify": "stage31_verify_20261207_072423_s2c-b518fad0a8eb.json"},
    {"id": "D17", "date": "2026-12-08", "ymd": "20261208", "sid": "s2c-5c7e69b3b846", "arch": "20261208_073243_s2c-5c7e69b3b846", "jsonl": "stage2c_login_only_20261208_073243_5c7e69b3b846.jsonl", "verify": "stage31_verify_20261208_073243_s2c-5c7e69b3b846.json"},
    {"id": "D18", "date": "2026-12-09", "ymd": "20261209", "sid": "s2c-a4f48e442525", "arch": "20261209_071359_s2c-a4f48e442525", "jsonl": "stage2c_login_only_20261209_071359_a4f48e442525.jsonl", "verify": "stage31_verify_20261209_071359_s2c-a4f48e442525.json"},
    {"id": "D19", "date": "2026-12-10", "ymd": "20261210", "sid": "s2c-3c31ddcc8bc1", "arch": "20261210_081308_s2c-3c31ddcc8bc1", "jsonl": "stage2c_login_only_20261210_081308_3c31ddcc8bc1.jsonl", "verify": "stage31_verify_20261210_081308_s2c-3c31ddcc8bc1.json"},
    {"id": "D20", "date": "2026-12-11", "ymd": "20261211", "sid": "s2c-34b63b2a65fa", "arch": "20261211_072732_s2c-34b63b2a65fa", "jsonl": "stage2c_login_only_20261211_072732_34b63b2a65fa.jsonl", "verify": "stage31_verify_20261211_072732_s2c-34b63b2a65fa.json"},
    {"id": "D21", "date": "2026-12-14", "ymd": "20261214", "sid": "s2c-e58b44845174", "arch": "20261214_072759_s2c-e58b44845174", "jsonl": "stage2c_login_only_20261214_072759_e58b44845174.jsonl", "verify": "stage31_verify_20261214_072759_s2c-e58b44845174.json"},
    {"id": "D22", "date": "2026-12-15", "ymd": "20261215", "sid": "s2c-538ef3977d09", "arch": "20261215_072637_s2c-538ef3977d09", "jsonl": "stage2c_login_only_20261215_072637_538ef3977d09.jsonl", "verify": "stage31_verify_20261215_072637_s2c-538ef3977d09.json"},
]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def session_of(dt: datetime) -> str:
    t = dt.time()
    if t < T_OPEN:
        return "pre"
    if t < T_AUCTION:
        return "continuous"
    if t < T_CLOSE:
        return "closing_auction"
    return "after"


def ok_flag(raw: Any) -> bool:
    return str(raw or "").strip().lower() == "true"


def parse_seq(raw: Any) -> Optional[int]:
    t = str(raw or "").strip()
    if not t:
        return None
    try:
        return int(t)
    except ValueError:
        return None


def existing(paths: Iterable[str]) -> List[str]:
    return [p for p in paths if p and os.path.isfile(p)]


def pick(paths: List[str]) -> str:
    got = existing(paths)
    return got[0] if got else ""


def locate(day: Dict[str, str]) -> Dict[str, Any]:
    ymd = day["ymd"]
    tick_name = "tick_005930_%s_observe_part001.csv" % ymd
    ob_name = "orderbook_005930_%s_observe_part001.csv" % ymd
    arch = os.path.join(SCALP, "archive", day["arch"]) if day["arch"] else ""
    dated = os.path.join(SCALP, ymd)
    roots = {
        "tick": [
            os.path.join(arch, tick_name) if arch else "",
            os.path.join(dated, tick_name),
            os.path.join(SCALP, tick_name),
        ],
        "orderbook": [
            os.path.join(arch, ob_name) if arch else "",
            os.path.join(dated, ob_name),
            os.path.join(SCALP, ob_name),
        ],
        "stats": [
            os.path.join(arch, "collector_stats.json") if arch else "",
            os.path.join(dated, "collector_stats.json"),
            os.path.join(SCALP, "collector_stats.json"),
        ],
        "jsonl": [
            os.path.join(arch, day["jsonl"]) if arch else "",
            os.path.join(dated, day["jsonl"]),
            os.path.join(LOGS, day["jsonl"]),
        ],
    }
    chosen = {k: pick(v) for k, v in roots.items()}
    copies = {k: existing(v) for k, v in roots.items()}
    return {"chosen": chosen, "copies": copies, "archive_dir": arch}


def slot_30(dt: datetime) -> str:
    if dt.time() >= T_AUCTION and dt.time() < T_CLOSE:
        return "15:20"
    total = dt.hour * 60 + dt.minute
    base = (total // 30) * 30
    return "%02d:%02d" % (base // 60, base % 60)


def floor_min(dt: datetime, minutes: int) -> datetime:
    m = (dt.minute // minutes) * minutes
    return dt.replace(minute=m, second=0, microsecond=0)


def mean(xs: List[float]) -> Optional[float]:
    return None if not xs else sum(xs) / float(len(xs))


def pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    k = (len(ys) - 1) * p
    i = int(math.floor(k))
    j = min(len(ys) - 1, int(math.ceil(k)))
    if i == j:
        return ys[i]
    return ys[i] * (j - k) + ys[j] * (k - i)


def research_window(
    hoga: List[dict], ticks: List[dict], t_lo: float, t_hi: float
) -> Dict[str, Any]:
    """Same return math as s32c.research_day. Feature times satisfy t_lo <= t < t_hi."""
    if not hoga:
        return {"n_grid": 0, "n_feature_times": 0, "rows": [], "used_horizon": {}, "missing_horizon": {}, "depth": []}
    t0 = max(int(math.ceil(hoga[0]["ts"])), int(math.ceil(t_lo)))
    t1 = min(int(math.floor(hoga[-1]["ts"])), int(math.floor(t_hi - 1e-9)))
    acc: Dict[Tuple[str, int, str], Dict[str, float]] = {}
    depth_acc: Dict[str, Dict[str, float]] = {}
    qi = 0
    tk = 0
    n_grid = 0
    n_feat = 0
    miss_h = {h: 0 for h in HORIZONS}
    used_h = {h: 0 for h in HORIZONS}

    def add(key: Tuple[str, int, str], ret: float, spread_bps: float) -> None:
        a = acc.get(key)
        if a is None:
            a = {"n": 0, "sum": 0.0, "up": 0, "down": 0, "flat": 0, "half": 0.0, "full": 0.0}
            acc[key] = a
        a["n"] += 1
        a["sum"] += ret
        a["half"] += ret - 0.5 * spread_bps
        a["full"] += ret - spread_bps
        kind = s32c.classify_ret(ret)
        a[kind] += 1

    for t in range(t0, t1 + 1):
        n_grid += 1
        while qi + 1 < len(hoga) and hoga[qi + 1]["ts"] <= t:
            qi += 1
        if hoga[qi]["ts"] > t:
            continue
        q = hoga[qi]
        n_feat += 1
        spread_bps = 10000.0 * q["spread"] / q["mid"]
        while tk < len(ticks) and ticks[tk]["ts"] <= t - 2.0:
            tk += 1
        prev: List[dict] = []
        now: List[dict] = []
        k = tk
        while k < len(ticks) and ticks[k]["ts"] <= t:
            if ticks[k]["ts"] <= t - 1.0:
                prev.append(ticks[k])
            else:
                now.append(ticks[k])
            k += 1
        vol_now = sum(x["vol"] for x in now)
        vol_prev = sum(x["vol"] for x in prev)
        ratio = None if vol_prev <= 0 else vol_now / float(vol_prev)
        last_st = None
        for x in reversed(now or prev):
            if x["st"] is not None:
                last_st = x["st"]
                break
        d_net = 0
        quote_moved = qi > 0 and (t - 1.0) < q["ts"] <= t
        if quote_moved:
            d_net = (q["bid5"] - hoga[qi - 1]["bid5"]) - (q["ask5"] - hoga[qi - 1]["ask5"])
        dbin = "no_new_quote" if not quote_moved else (
            "depth_down" if d_net < 0 else ("depth_up" if d_net > 0 else "depth_flat")
        )
        da = depth_acc.get(dbin)
        if da is None:
            da = {"n": 0, "vol": 0.0}
            depth_acc[dbin] = da
        da["n"] += 1
        da["vol"] += vol_now
        feat_bins = {
            "imb_l5": s32c.bin_imb(q["imb5"]),
            "strength": s32c.bin_st(last_st),
            "vol_ratio_1s": s32c.bin_vol_ratio(ratio),
            "spread_ticks": s32c.bin_spread_ticks(q["spread"], q["tick"]),
        }
        qj = qi
        for h in HORIZONS:
            th = t + h
            while qj + 1 < len(hoga) and hoga[qj + 1]["ts"] <= th:
                qj += 1
            if qj <= qi or hoga[qj]["ts"] <= t or hoga[qj]["ts"] > th:
                miss_h[h] += 1
                continue
            ret = 10000.0 * (hoga[qj]["mid"] - q["mid"]) / q["mid"]
            used_h[h] += 1
            for fname, bname in feat_bins.items():
                add((fname, h, bname), ret, spread_bps)
    rows = []
    for (fname, h, bname), a in sorted(acc.items()):
        n = int(a["n"])
        rows.append(
            {
                "feature": fname,
                "horizon_sec": h,
                "bin": bname,
                "n": n,
                "mean_ret_bps": round(a["sum"] / n, 6) if n else None,
                "pct_up": round(100.0 * a["up"] / n, 4) if n else None,
                "pct_down": round(100.0 * a["down"] / n, 4) if n else None,
                "mean_ret_minus_half_spread_bps": round(a["half"] / n, 6) if n else None,
            }
        )
    depth = []
    for name, a in sorted(depth_acc.items()):
        n = int(a["n"])
        depth.append({"bin": name, "n": n, "mean_vol": round(a["vol"] / n, 4) if n else None})
    return {
        "n_grid": n_grid,
        "n_feature_times": n_feat,
        "used_horizon": used_h,
        "missing_horizon": miss_h,
        "rows": rows,
        "depth": depth,
    }


def stream_day(tick_path: str, ob_path: str) -> Dict[str, Any]:
    counts = {k: 0 for k in ("pre", "continuous", "closing_auction", "after")}
    vol = {k: 0 for k in counts}
    fid_miss = {"tick": 0, "orderbook": 0}
    rev = {"tick_time": 0, "tick_seq": 0, "hoga_time": 0, "hoga_seq": 0}
    gaps = {"tick": 0, "orderbook": 0, "tick_continuous": 0}
    bad_iso = {"tick": 0, "orderbook": 0}
    fid15 = {"plus": 0, "minus": 0, "unsigned": 0}
    strength: List[float] = []
    px_cont: List[int] = []
    min1: Dict[datetime, Dict[str, Any]] = {}
    min5_n: Dict[datetime, int] = defaultdict(int)
    slots: Dict[str, Dict[str, Any]] = {}
    ticks_reg: List[dict] = []
    hoga_reg: List[dict] = []
    fp_seen = set()
    fp_dup = 0
    raw = {"tick": 0, "orderbook": 0}

    def touch_slot(key: str) -> Dict[str, Any]:
        s = slots.get(key)
        if s is None:
            s = {
                "n_trades": 0, "vol": 0, "px": [], "st": [],
                "n_hoga": 0, "spread": [], "mid": [], "imb1": [], "imb5": [],
                "bid1": [], "ask1": [], "bid5": [], "ask5": [], "ratio": [],
            }
            slots[key] = s
        return s

    prev_dt = None
    prev_seq = None
    with open(tick_path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            raw["tick"] += 1
            if any(k.endswith("_ok") and not ok_flag(r.get(k)) for k in r):
                fid_miss["tick"] += 1
            dt = s32c.parse_iso(r.get("recv_iso", ""))
            if dt is None:
                bad_iso["tick"] += 1
                continue
            if prev_dt is not None:
                delta = (dt - prev_dt).total_seconds()
                if delta < 0:
                    rev["tick_time"] += 1
                elif delta >= 60:
                    gaps["tick"] += 1
                    if session_of(prev_dt) == "continuous" and session_of(dt) == "continuous":
                        gaps["tick_continuous"] += 1
            seq = parse_seq(r.get("seq"))
            if prev_seq is not None and seq is not None and seq < prev_seq:
                rev["tick_seq"] += 1
            prev_dt, prev_seq = dt, seq if seq is not None else prev_seq
            sess = session_of(dt)
            counts[sess] += 1
            px = s32c.abs_int(r.get("fid10") or r.get("fid10_raw"))
            vol_i = s32c.abs_int(r.get("fid15") or r.get("fid15_raw")) or 0
            vol[sess] += vol_i
            s15 = str(r.get("fid15_raw") or "")
            cls = "plus" if s15.startswith("+") else ("minus" if s15.startswith("-") else "unsigned")
            if sess == "continuous":
                fid15[cls] += 1
            try:
                st = float(str(r.get("fid228") or "").strip() or "nan")
            except ValueError:
                st = float("nan")
            st_v = st if st == st else None
            fp = (str(r.get("fid20_raw") or ""), s15, str(r.get("fid10_raw") or ""), str(r.get("recv_iso") or ""))
            if fp in fp_seen:
                fp_dup += 1
            else:
                fp_seen.add(fp)
            if sess in ("continuous", "closing_auction"):
                ticks_reg.append({"ts": dt.timestamp(), "px": px, "vol": vol_i, "st": st_v, "sess": sess})
                slot = touch_slot(slot_30(dt))
                slot["n_trades"] += 1
                slot["vol"] += vol_i
                if px:
                    slot["px"].append(px)
                if st_v is not None:
                    slot["st"].append(st_v)
            if sess == "continuous":
                if px:
                    px_cont.append(px)
                if st_v is not None:
                    strength.append(st_v)
                b1 = floor_min(dt, 1)
                g = min1.get(b1)
                if g is None:
                    g = {"n": 0, "vol": 0, "px0": px, "px1": px}
                    min1[b1] = g
                g["n"] += 1
                g["vol"] += vol_i
                if px and g["px0"] is None:
                    g["px0"] = px
                if px:
                    g["px1"] = px
                min5_n[floor_min(dt, 5)] += 1

    prev_dt = None
    prev_seq = None
    spread_xs: List[int] = []
    imb1s: List[float] = []
    imb5s: List[float] = []
    bid1s: List[int] = []
    ask1s: List[int] = []
    bid5s: List[int] = []
    ask5s: List[int] = []
    ratios: List[float] = []
    mids: List[float] = []
    n_gt2 = 0
    n_ge200 = 0
    tick_sizes: Dict[int, int] = defaultdict(int)
    hoga_sess = {k: 0 for k in counts}
    with open(ob_path, encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            raw["orderbook"] += 1
            if any(k.endswith("_ok") and not ok_flag(r.get(k)) for k in r):
                fid_miss["orderbook"] += 1
            dt = s32c.parse_iso(r.get("recv_iso", ""))
            if dt is None:
                bad_iso["orderbook"] += 1
                continue
            if prev_dt is not None:
                delta = (dt - prev_dt).total_seconds()
                if delta < 0:
                    rev["hoga_time"] += 1
                elif delta >= 60:
                    gaps["orderbook"] += 1
            seq = parse_seq(r.get("seq"))
            if prev_seq is not None and seq is not None and seq < prev_seq:
                rev["hoga_seq"] += 1
            prev_dt, prev_seq = dt, seq if seq is not None else prev_seq
            sess = session_of(dt)
            hoga_sess[sess] += 1
            if sess not in ("continuous", "closing_auction"):
                continue
            ask1 = s32c.abs_int(r.get("fid41_raw"))
            bid1 = s32c.abs_int(r.get("fid51_raw"))
            ask_q = [s32c.abs_int(r.get("fid%d_raw" % f)) or 0 for f in (61, 62, 63, 64, 65)]
            bid_q = [s32c.abs_int(r.get("fid%d_raw" % f)) or 0 for f in (71, 72, 73, 74, 75)]
            ask5 = sum(ask_q)
            bid5 = sum(bid_q)
            i1 = s32c.imb(bid_q[0], ask_q[0])
            i5 = s32c.imb(bid5, ask5)
            if ask1 and bid1:
                sp = ask1 - bid1
                mid = (ask1 + bid1) / 2.0
                tick = s32c.krx_tick(int(round(mid)))
                spread_xs.append(sp)
                mids.append(mid)
                tick_sizes[tick] += 1
                if sp > 2 * tick:
                    n_gt2 += 1
                if mid >= 200000:
                    n_ge200 += 1
                hoga_reg.append(
                    {
                        "ts": dt.timestamp(),
                        "mid": mid,
                        "spread": sp,
                        "imb1": i1,
                        "imb5": i5,
                        "ask5": ask5,
                        "bid5": bid5,
                        "tick": tick,
                        "sess": sess,
                    }
                )
                slot = touch_slot(slot_30(dt))
                slot["n_hoga"] += 1
                slot["spread"].append(sp)
                slot["mid"].append(mid)
                if i1 is not None:
                    slot["imb1"].append(i1)
                if i5 is not None:
                    slot["imb5"].append(i5)
                slot["bid1"].append(bid_q[0])
                slot["ask1"].append(ask_q[0])
                slot["bid5"].append(bid5)
                slot["ask5"].append(ask5)
                if ask5:
                    slot["ratio"].append(bid5 / float(ask5))
            if i1 is not None:
                imb1s.append(i1)
            if i5 is not None:
                imb5s.append(i5)
            bid1s.append(bid_q[0])
            ask1s.append(ask_q[0])
            bid5s.append(bid5)
            ask5s.append(ask5)
            if ask5:
                ratios.append(bid5 / float(ask5))

    rets = []
    vols_1m = []
    for g in min1.values():
        vols_1m.append(g["vol"])
        if g["px0"] and g["px1"] is not None:
            rets.append(10000.0 * (g["px1"] - g["px0"]) / g["px0"])
    med_vol = statistics.median(vols_1m) if vols_1m else None
    surge_1m = 0 if med_vol is None else sum(1 for v in vols_1m if med_vol > 0 and v >= 4 * med_vol)
    ret_std = None
    if len(rets) >= 2:
        ret_std = statistics.stdev(rets)
    px_open = px_cont[0] if px_cont else None
    px_close = px_cont[-1] if px_cont else None
    ret_day = None
    if px_open and px_close is not None:
        ret_day = 10000.0 * (px_close - px_open) / px_open
    mode_tick = None
    if tick_sizes:
        mode_tick = max(tick_sizes.items(), key=lambda kv: kv[1])[0]
    return {
        "raw": raw,
        "counts": counts,
        "vol": vol,
        "hoga_sess": hoga_sess,
        "fid_miss": fid_miss,
        "rev": rev,
        "gaps": gaps,
        "bad_iso": bad_iso,
        "fid15": fid15,
        "fp_dup_same_iso": fp_dup,
        "strength_mean": mean(strength),
        "strength_p50": pct(strength, 0.5),
        "strength_p90": pct(strength, 0.9),
        "px_open": px_open,
        "px_close": px_close,
        "ret_bps": ret_day,
        "vol_1min_std_bps": ret_std,
        "n_1min": len(min1),
        "n_5min": len(min5_n),
        "mean_trades_1min": mean([float(g["n"]) for g in min1.values()]),
        "mean_trades_5min": mean([float(n) for n in min5_n.values()]),
        "n_vol_surge_1min": surge_1m,
        "spread_mean": mean([float(x) for x in spread_xs]),
        "spread_median": pct([float(x) for x in spread_xs], 0.5),
        "n_spread": len(spread_xs),
        "n_spread_gt_2tick": n_gt2,
        "n_mid_ge_200000": n_ge200,
        "tick_mode": mode_tick,
        "imb1_mean": mean(imb1s),
        "imb5_mean": mean(imb5s),
        "bid1_mean": mean([float(x) for x in bid1s]),
        "ask1_mean": mean([float(x) for x in ask1s]),
        "bid5_mean": mean([float(x) for x in bid5s]),
        "ask5_mean": mean([float(x) for x in ask5s]),
        "ratio_mean": mean(ratios),
        "mid_mean": mean(mids),
        "ticks_reg": ticks_reg,
        "hoga_reg": hoga_reg,
        "slots": slots,
    }


def subset(rows: List[dict], sess: str) -> List[dict]:
    return [r for r in rows if r["sess"] == sess]


def bounds(day: str, hhmmss_lo: str, hhmmss_hi: str) -> Tuple[float, float]:
    lo = datetime.fromisoformat(day + "T" + hhmmss_lo)
    hi = datetime.fromisoformat(day + "T" + hhmmss_hi)
    return lo.timestamp(), hi.timestamp()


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


def pool_rows(per_day: List[Tuple[str, List[dict]]]) -> List[dict]:
    acc: Dict[Tuple[str, int, str], Dict[str, float]] = {}
    for day, rows in per_day:
        for r in rows:
            key = (r["feature"], int(r["horizon_sec"]), r["bin"])
            a = acc.get(key)
            if a is None:
                a = {"n": 0.0, "sum": 0.0}
                acc[key] = a
            a["n"] += r["n"]
            if r["mean_ret_bps"] is not None:
                a["sum"] += r["n"] * r["mean_ret_bps"]
    out = []
    for (feat, h, b), a in sorted(acc.items()):
        n = int(a["n"])
        out.append(
            {
                "day": "ALL",
                "feature": feat,
                "horizon_sec": h,
                "bin": b,
                "n": n,
                "mean_ret_bps": round(a["sum"] / n, 6) if n else None,
            }
        )
    return out


def bin_mean(rows: List[dict], feature: str, horizon: int, bname: str) -> Optional[float]:
    for r in rows:
        if r["feature"] == feature and int(r["horizon_sec"]) == horizon and r["bin"] == bname:
            return r["mean_ret_bps"]
    return None


def main() -> int:
    if os.path.isdir(OUT) and os.listdir(OUT):
        raise SystemExit("결과 폴더가 이미 있습니다: %s" % OUT)
    os.makedirs(OUT, exist_ok=False)
    sentinel_before = sha256_file(V2_SENTINEL) if os.path.isfile(V2_SENTINEL) else ""
    manifest_rows = []
    tick_rows = []
    ob_rows = []
    quality_rows = []
    tod_rows = []
    fut_rows = []
    stab_rows = []
    cont_by_day: List[Tuple[str, List[dict]]] = []
    summaries = []

    for day in DAYS:
        loc = locate(day)
        ch = loc["chosen"]
        print(day["id"], "tick", ch["tick"], flush=True)
        if not ch["tick"] or not ch["orderbook"]:
            raise SystemExit("파일 없음: %s" % day["id"])
        matched_stats = []
        for p in loc["copies"]["stats"]:
            with open(p, encoding="utf-8") as fh:
                sid = json.load(fh).get("session_id")
            if sid == day["sid"]:
                matched_stats.append(p)
        loc["copies"]["stats"] = matched_stats
        ch["stats"] = matched_stats[0] if matched_stats else ""
        hashes = {}
        for kind in ("tick", "orderbook", "stats", "jsonl"):
            paths = loc["copies"][kind]
            hs = [sha256_file(p) for p in paths]
            hashes[kind] = {"paths": paths, "sha": hs, "match": (len(set(hs)) <= 1)}
        dup = None
        if ch["stats"]:
            with open(ch["stats"], encoding="utf-8") as fh:
                stats_obj = json.load(fh)
            dup = stats_obj.get("dup_suspect")
        verify_path = os.path.join(VERIFY, day["verify"])
        verdict = ""
        exit_code = ""
        if os.path.isfile(verify_path):
            with open(verify_path, encoding="utf-8") as fh:
                vj = json.load(fh)
            verdict = str(vj.get("verdict") or "")
            exit_code = "0" if verdict in ("WARN", "PASS") else ("3" if verdict == "INSUFFICIENT_METADATA" else "2")
        arch_files = 0
        if loc["archive_dir"] and os.path.isdir(loc["archive_dir"]):
            arch_files = len([n for n in os.listdir(loc["archive_dir"]) if n != "ARCHIVE_REPORT.md"])
        archive_status = "4file" if arch_files >= 4 else ("없음" if not loc["archive_dir"] else "부분")
        if day["id"] == "D3":
            archive_status = "세션폴더없음_stats없음"
        manifest_rows.append(
            {
                "day": day["id"],
                "date": day["date"],
                "session_id": day["sid"],
                "included": "Y",
                "tick_path": ch["tick"],
                "tick_sha256": hashes["tick"]["sha"][0],
                "tick_copies": len(hashes["tick"]["paths"]),
                "tick_copies_match": hashes["tick"]["match"],
                "orderbook_path": ch["orderbook"],
                "orderbook_sha256": hashes["orderbook"]["sha"][0],
                "orderbook_copies_match": hashes["orderbook"]["match"],
                "stats_path": ch["stats"],
                "stats_sha256": hashes["stats"]["sha"][0] if hashes["stats"]["sha"] else "",
                "stats_status": "없음" if not ch["stats"] else "있음",
                "jsonl_path": ch["jsonl"],
                "jsonl_sha256": hashes["jsonl"]["sha"][0] if hashes["jsonl"]["sha"] else "",
                "archive_dir": loc["archive_dir"],
                "archive_status": archive_status,
                "verifier_verdict": verdict,
                "verifier_exit_code": exit_code,
                "verify_json": verify_path if os.path.isfile(verify_path) else "",
            }
        )
        st = stream_day(ch["tick"], ch["orderbook"])
        reg_n = st["counts"]["continuous"] + st["counts"]["closing_auction"]
        reg_v = st["vol"]["continuous"] + st["vol"]["closing_auction"]
        tick_rows.append(
            {
                "day": day["id"],
                "date": day["date"],
                "session_id": day["sid"],
                "n_raw": st["raw"]["tick"],
                "n_pre": st["counts"]["pre"],
                "n_continuous": st["counts"]["continuous"],
                "n_closing_auction": st["counts"]["closing_auction"],
                "n_after": st["counts"]["after"],
                "n_regular": reg_n,
                "vol_continuous": st["vol"]["continuous"],
                "vol_auction": st["vol"]["closing_auction"],
                "vol_regular": reg_v,
                "px_open_continuous": st["px_open"],
                "px_close_continuous": st["px_close"],
                "ret_bps_continuous": None if st["ret_bps"] is None else round(st["ret_bps"], 4),
                "vol_1min_std_bps": None if st["vol_1min_std_bps"] is None else round(st["vol_1min_std_bps"], 4),
                "n_1min_buckets": st["n_1min"],
                "mean_trades_per_1min": None if st["mean_trades_1min"] is None else round(st["mean_trades_1min"], 4),
                "n_5min_buckets": st["n_5min"],
                "mean_trades_per_5min": None if st["mean_trades_5min"] is None else round(st["mean_trades_5min"], 4),
                "strength_mean": None if st["strength_mean"] is None else round(st["strength_mean"], 4),
                "strength_p50": None if st["strength_p50"] is None else round(st["strength_p50"], 4),
                "strength_p90": None if st["strength_p90"] is None else round(st["strength_p90"], 4),
                "n_fid15_plus_est": st["fid15"]["plus"],
                "n_fid15_minus_est": st["fid15"]["minus"],
                "n_fid15_unsigned": st["fid15"]["unsigned"],
                "n_vol_surge_1min_ge_4x_median": st["n_vol_surge_1min"],
                "fid10_sign_note": "미사용. 가격은 절대값",
                "fid15_sign_note": "추정. 매수매도 확정 아님",
            }
        )
        ob_rows.append(
            {
                "day": day["id"],
                "date": day["date"],
                "n_raw": st["raw"]["orderbook"],
                "n_continuous": st["hoga_sess"]["continuous"],
                "n_closing_auction": st["hoga_sess"]["closing_auction"],
                "n_pre": st["hoga_sess"]["pre"],
                "n_after": st["hoga_sess"]["after"],
                "n_priced_regular": st["n_spread"],
                "spread_mean_won": None if st["spread_mean"] is None else round(st["spread_mean"], 4),
                "spread_median_won": None if st["spread_median"] is None else round(st["spread_median"], 4),
                "krx_tick_mode_won": st["tick_mode"],
                "n_spread_gt_2tick": st["n_spread_gt_2tick"],
                "n_mid_ge_200000": st["n_mid_ge_200000"],
                "imb_l1_mean": None if st["imb1_mean"] is None else round(st["imb1_mean"], 6),
                "imb_l5_mean": None if st["imb5_mean"] is None else round(st["imb5_mean"], 6),
                "bid1_qty_mean": None if st["bid1_mean"] is None else round(st["bid1_mean"], 2),
                "ask1_qty_mean": None if st["ask1_mean"] is None else round(st["ask1_mean"], 2),
                "bid5_qty_mean": None if st["bid5_mean"] is None else round(st["bid5_mean"], 2),
                "ask5_qty_mean": None if st["ask5_mean"] is None else round(st["ask5_mean"], 2),
                "bid_ask_l5_ratio_mean": None if st["ratio_mean"] is None else round(st["ratio_mean"], 6),
                "mid_mean": None if st["mid_mean"] is None else round(st["mid_mean"], 4),
                "formula_imb": "(bid-ask)/(bid+ask), 분모 0 제외",
                "formula_spread": "abs(FID41)-abs(FID51) 원. 호가단위와 별도",
            }
        )
        quality_rows.append(
            {
                "day": day["id"],
                "date": day["date"],
                "tick_raw": st["raw"]["tick"],
                "tick_regular": reg_n,
                "orderbook_raw": st["raw"]["orderbook"],
                "orderbook_regular": st["hoga_sess"]["continuous"] + st["hoga_sess"]["closing_auction"],
                "fid_missing_tick_rows": st["fid_miss"]["tick"],
                "fid_missing_orderbook_rows": st["fid_miss"]["orderbook"],
                "tick_time_reversals": st["rev"]["tick_time"],
                "tick_seq_reversals": st["rev"]["tick_seq"],
                "orderbook_time_reversals": st["rev"]["hoga_time"],
                "orderbook_seq_reversals": st["rev"]["hoga_seq"],
                "gap60_tick": st["gaps"]["tick"],
                "gap60_tick_inside_continuous": st["gaps"]["tick_continuous"],
                "gap60_orderbook": st["gaps"]["orderbook"],
                "dup_suspect_stats": "" if dup is None else dup,
                "dup_suspect_note": "삭제하지 않음. 확정 중복 아님",
                "same_fp_same_recv_iso": st["fp_dup_same_iso"],
                "tick_sha256": hashes["tick"]["sha"][0],
                "orderbook_sha256": hashes["orderbook"]["sha"][0],
                "verifier_verdict": verdict,
                "verifier_exit_code": exit_code,
                "archive_status": archive_status,
                "stats_status": "없음" if not ch["stats"] else "있음",
            }
        )
        for key in sorted(st["slots"]):
            s = st["slots"][key]
            pxs = s["px"]
            rng = None
            if pxs and pxs[0]:
                rng = 10000.0 * (max(pxs) - min(pxs)) / pxs[0]
            tod_rows.append(
                {
                    "day": day["id"],
                    "date": day["date"],
                    "slot": key,
                    "n_trades": s["n_trades"],
                    "vol_sum": s["vol"],
                    "range_bps": None if rng is None else round(rng, 4),
                    "strength_mean": None if not s["st"] else round(mean(s["st"]), 4),
                    "n_hoga": s["n_hoga"],
                    "spread_mean_won": None if not s["spread"] else round(mean([float(x) for x in s["spread"]]), 4),
                    "imb_l1_mean": None if not s["imb1"] else round(mean(s["imb1"]), 6),
                    "imb_l5_mean": None if not s["imb5"] else round(mean(s["imb5"]), 6),
                    "bid5_qty_mean": None if not s["bid5"] else round(mean([float(x) for x in s["bid5"]]), 2),
                    "ask5_qty_mean": None if not s["ask5"] else round(mean([float(x) for x in s["ask5"]]), 2),
                    "bid_ask_l5_ratio_mean": None if not s["ratio"] else round(mean(s["ratio"]), 6),
                }
            )
        h_all = sorted(st["hoga_reg"], key=lambda r: r["ts"])
        t_all = sorted(st["ticks_reg"], key=lambda r: r["ts"])
        t_lo, t_hi = bounds(day["date"], "09:00:00", "15:20:00")
        close_ts = bounds(day["date"], "09:00:00", "15:30:00")[1]
        h_cont_future = [h for h in h_all if h["ts"] < close_ts]
        t_cont = [t for t in t_all if t["sess"] == "continuous"]
        res = research_window(h_cont_future, t_cont, t_lo, t_hi)
        print(day["id"], "grid", res["n_grid"], "feat", res["n_feature_times"], flush=True)
        cont_by_day.append((day["id"], res["rows"]))
        for r in res["rows"]:
            fut_rows.append(
                {
                    "day": day["id"],
                    "date": day["date"],
                    "session": "continuous_feature_regular_future",
                    "feature": r["feature"],
                    "horizon_sec": r["horizon_sec"],
                    "bin": r["bin"],
                    "n": r["n"],
                    "mean_ret_bps": r["mean_ret_bps"],
                    "pct_up": r["pct_up"],
                    "pct_down": r["pct_down"],
                    "mean_ret_minus_half_spread_bps": r["mean_ret_minus_half_spread_bps"],
                    "n_grid": res["n_grid"],
                    "n_feature_times": res["n_feature_times"],
                    "n_horizon_used": res["used_horizon"].get(int(r["horizon_sec"]), 0),
                    "n_horizon_missing": res["missing_horizon"].get(int(r["horizon_sec"]), 0),
                    "formula": "10000*(mid_future-mid_t)/mid_t; mid_future=last quote t<ts<=t+h; else excluded",
                }
            )
        for drow in res["depth"]:
            stab_rows.append(
                {
                    "day": day["id"],
                    "date": day["date"],
                    "check": "depth_change_vs_trade_vol",
                    "bin": drow["bin"],
                    "horizon_sec": 1,
                    "n": drow["n"],
                    "mean_vol_1s": drow["mean_vol"],
                    "mean_ret_bps": "",
                }
            )
        for feat, pos, neg in (
            ("imb_l5", "imb>0.3", "imb<-0.3"),
            ("strength", "st>=150", "st<50"),
            ("vol_ratio_1s", "vol_ratio>=4", "vol_ratio<0.5"),
            ("spread_ticks", "1tick", ">2tick"),
        ):
            for h in HORIZONS:
                mp = bin_mean(res["rows"], feat, h, pos)
                mn = bin_mean(res["rows"], feat, h, neg)
                stab_rows.append(
                    {
                        "day": day["id"],
                        "date": day["date"],
                        "check": feat,
                        "bin": "%s_minus_%s" % (pos, neg),
                        "horizon_sec": h,
                        "n": "",
                        "mean_vol_1s": "",
                        "mean_ret_bps": "" if mp is None or mn is None else round(mp - mn, 6),
                        "pos_bin_ret": mp,
                        "neg_bin_ret": mn,
                    }
                )
        summaries.append({"id": day["id"], "ret": st["ret_bps"], "imb5": st["imb5_mean"], "res": res})
        del st

    pooled = pool_rows(cont_by_day)
    for r in pooled:
        fut_rows.append(
            {
                "day": "ALL",
                "date": "",
                "session": "continuous_feature_regular_future",
                "feature": r["feature"],
                "horizon_sec": r["horizon_sec"],
                "bin": r["bin"],
                "n": r["n"],
                "mean_ret_bps": r["mean_ret_bps"],
                "pct_up": "",
                "pct_down": "",
                "mean_ret_minus_half_spread_bps": "",
                "n_grid": "",
                "n_feature_times": "",
                "n_horizon_used": "",
                "n_horizon_missing": "",
                "formula": "n-weighted mean of daily means",
            }
        )
    # Leave-one-out sign of L5 imb>0.3 minus imb<-0.3 at 10s.
    def contrast(rows: List[dict]) -> Optional[float]:
        mp = bin_mean(rows, "imb_l5", 10, "imb>0.3")
        mn = bin_mean(rows, "imb_l5", 10, "imb<-0.3")
        if mp is None or mn is None:
            return None
        return mp - mn

    full_contrast = contrast(pooled)
    for day, rows in cont_by_day:
        others = [(d, rs) for d, rs in cont_by_day if d != day]
        c = contrast(pool_rows(others))
        stab_rows.append(
            {
                "day": day,
                "date": "",
                "check": "leave_one_out_l5_h10",
                "bin": "imb>0.3_minus_imb<-0.3",
                "horizon_sec": 10,
                "n": "",
                "mean_vol_1s": "",
                "mean_ret_bps": "" if c is None else round(c, 6),
                "pos_bin_ret": "" if full_contrast is None else round(full_contrast, 6),
                "neg_bin_ret": "" if c is None or full_contrast is None else ("sign_flip" if c * full_contrast < 0 else "same_sign"),
            }
        )

    write_csv(os.path.join(OUT, "DATASET_20DAY_MANIFEST.csv"), manifest_rows)
    write_csv(os.path.join(OUT, "DAILY_TICK_SUMMARY.csv"), tick_rows)
    write_csv(os.path.join(OUT, "DAILY_ORDERBOOK_SUMMARY.csv"), ob_rows)
    write_csv(os.path.join(OUT, "TIME_OF_DAY_ANALYSIS.csv"), tod_rows)
    write_csv(os.path.join(OUT, "IMBALANCE_STABILITY.csv"), stab_rows)
    write_csv(os.path.join(OUT, "FUTURE_RETURN_20DAY.csv"), fut_rows)
    write_csv(os.path.join(OUT, "DATA_QUALITY_20DAY.csv"), quality_rows)

    sentinel_after = sha256_file(V2_SENTINEL) if os.path.isfile(V2_SENTINEL) else ""
    n_pos = 0
    n_neg = 0
    n_zero = 0
    day_contrasts = []
    for row in stab_rows:
        if row["check"] == "imb_l5" and int(row["horizon_sec"]) == 10 and row["mean_ret_bps"] != "":
            v = float(row["mean_ret_bps"])
            day_contrasts.append((row["day"], v))
            if v > 0:
                n_pos += 1
            elif v < 0:
                n_neg += 1
            else:
                n_zero += 1
    flips = [
        r["day"] for r in stab_rows
        if r["check"] == "leave_one_out_l5_h10" and r.get("neg_bin_ret") == "sign_flip"
    ]
    verdicts = sorted({r["verifier_verdict"] for r in quality_rows})
    lines = [
        "# Stage3.2E 20일 통합 분석",
        "",
        "종목 005930. 일반 거래일 D1, D2, D3, D5–D11, D13–D22. D4(2026-11-19, 수능)와 D12(2026-12-01, SKIPPED_NO_SESSION)는 20일 통계에 넣지 않았다. 날짜와 session_id는 바꾸지 않았다.",
        "",
        "오프라인 집계만 수행했다. main.py, OCX, CommConnect, SendOrder, CommTerminate, 실시간 수집, TradingEngine, 매매 신호, 전략 실행, AI 학습은 하지 않았다. 원본 CSV·JSONL·stats와 Stage3.2A/B/C 결과물은 수정하지 않았다.",
        "",
        "## 계산식",
        "",
        "- 연속매매: 09:00 ≤ recv_iso < 15:20. 종가 단일가: 15:20 ≤ recv_iso < 15:30. 정규장 = 연속매매 + 종가 단일가. 장전과 장후는 따로 세고 정규장 평균에서 제외.",
        "- 체결 가격 = abs(FID10). FID10 부호는 매수·매도 방향이 아니다.",
        "- FID15 부호는 plus / minus / unsigned 추정 건수만 기록한다. 매수·매도로 확정하지 않는다. 체결량 = abs(FID15).",
        "- 1분·5분 빈도는 연속매매 recv_iso를 1분·5분 버킷으로 자른 건수다. 급증 1분은 그 날 연속매매 1분 체결량 중앙값의 4배 이상.",
        "- 1분 변동성 = 연속매매 1분 수익률(bps)의 표본 표준편차. 분 수익률 = 10000*(분 마지막 가격 − 분 첫 가격)/분 첫 가격.",
        "- L1 불균형 = (FID71−FID61)/(FID71+FID61). L5 = (매수 1~5호가 잔량 합 − 매도 1~5호가 잔량 합)/(두 합). 분모 0은 제외.",
        "- 스프레드(원) = abs(FID41)−abs(FID51). 1호가 가격이 둘 다 0보다 클 때만. 호가단위는 기존 `krx_tick(mid)` 가정: 50만 이상 1000, 20만 이상 500, 10만 이상 100, 5만 이상 50, 2만 이상 50, 5천 이상 10, 2천 이상 5, 그 외 1. 원 스프레드와 틱 수 스프레드는 따로 집계한다. 5만~10만 구간이 50원으로 잡히는 것은 이 가정이며, 원 단위 평균으로 구분한다.",
        "- 중간가격 = (abs(FID41)+abs(FID51))/2.",
        "- 미래 수익률(bps) = 10000*(mid_future−mid_t)/mid_t. flat 기준 |수익률| < 0.5 bps는 기존 분류와 같다.",
        "- mid_t = recv_iso ≤ t 인 마지막 호가. mid_future = t < recv_iso ≤ t+h 인 마지막 호가. 그 구간에 호가가 없으면 그 시각·그 h는 제외. 보간하지 않는다.",
        "- 특징 시각 t는 1초 격자이고 09:00 ≤ t < 15:20. 체결 특징은 (t−2, t−1]과 (t−1, t]. 미래 호가는 recv_iso < 15:30 인 정규장 호가만 쓴다. 장후 호가는 미래값으로 쓰지 않는다.",
        "- h = 1, 5, 10, 30, 60초. 창은 겹친다. 결과는 관찰값이며 매매 신호가 아니다.",
        "- 잔량 변화는 해당 초에 새 호가가 있을 때만, 직전 호가 대비 (Δ매수5 − Δ매도5)의 부호와 그 초 체결량을 대응한다.",
        "- dup_suspect와 같은 지문·같은 recv_iso 추가 건수는 행을 삭제하지 않은 의심 지표다. D5도 같다.",
        "",
        "## D3와 제외 일",
        "",
        "D3(2026-11-18, s2c-0f83412d71ea)는 tick CSV, orderbook CSV, JSONL만 있다. collector_stats.json은 없고 만들지 않았다. 세션 아카이브 4파일이 없다. D3의 dup_suspect, write_ok, terminal_losses는 이 단계에서 알 수 없다. 검증 JSON은 당시 CSV·JSONL 기준 판정이다.",
        "",
        "D4는 별도 표본으로 유지했다. D12는 미수집으로 유지했다. D22는 20번째 일반 거래일이며 D12와 날짜를 바꾸지 않았다.",
        "",
        "## 품질",
        "",
        "저장된 검증 JSON의 판정 집합: %s. WARN을 PASS로 바꾸지 않았다. 검증기 코드에서 WARN의 종료 코드는 0이다. 이 스크립트는 검증기를 다시 실행하지 않았고, 종료 코드는 그 규칙으로 기록했다."
        % (", ".join(verdicts) if verdicts else "없음"),
        "",
        "3.2B 보고서 SHA256 실행 전 %s, 실행 후 %s." % (sentinel_before, sentinel_after),
        "",
        "## 날짜별 연속매매 체결",
        "",
        "| 일 | 날짜 | 원본 체결 | 연속 | 단일가 | 장전 | 장후 | 연속 체결량 | 연속 수익률 bps | 1분 변동성 bps | 판정 | stats |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    q_by = {r["day"]: r for r in quality_rows}
    for r in tick_rows:
        q = q_by[r["day"]]
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                r["day"], r["date"], r["n_raw"], r["n_continuous"], r["n_closing_auction"],
                r["n_pre"], r["n_after"], r["vol_continuous"], r["ret_bps_continuous"],
                r["vol_1min_std_bps"], q["verifier_verdict"], q["stats_status"],
            )
        )
    lines.extend([
        "",
        "표본 수와 제외 건수는 위 표의 원본·연속·단일가·장전·장후다. 정규장 분석 행 수 = 연속 + 단일가. 장전·장후는 정규장 평균에 넣지 않았다.",
        "",
        "## L5 불균형과 10초 후 가격",
        "",
        "대조 = (imb>0.3 구간의 평균 미래 수익률) − (imb<-0.3 구간의 평균 미래 수익률), 단위 bps. 20일 건수 가중평균: %s."
        % ("" if full_contrast is None else round(full_contrast, 6)),
        "",
        "날짜별 대조가 양수인 날 %d, 음수 %d, 0 %d." % (n_pos, n_neg, n_zero),
        "",
        "날짜별 10초 대조: %s."
        % ", ".join("%s=%s" % (d, round(v, 4)) for d, v in day_contrasts),
        "",
        "하루를 빼도 가중평균 부호가 바뀌는 날: %s." % (", ".join(flips) if flips else "없음"),
        "",
        "체결강도, 체결량 급증(1초 비율 ≥ 4), 스프레드 틱 수, 잔량 변화의 날짜별 값은 `IMBALANCE_STABILITY.csv`와 `FUTURE_RETURN_20DAY.csv`에 있다. ALL 행은 날짜별 평균의 건수 가중평균이다.",
        "",
        "## 결과 파일",
        "",
        "- `DATASET_20DAY_MANIFEST.csv`",
        "- `DAILY_TICK_SUMMARY.csv`",
        "- `DAILY_ORDERBOOK_SUMMARY.csv`",
        "- `TIME_OF_DAY_ANALYSIS.csv`",
        "- `IMBALANCE_STABILITY.csv`",
        "- `FUTURE_RETURN_20DAY.csv`",
        "- `DATA_QUALITY_20DAY.csv`",
        "",
        "Stage3.3 백테스트는 시작하지 않았다.",
        "",
    ])
    with open(os.path.join(OUT, "STAGE32E_INTEGRATED_REPORT.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    if sentinel_before != sentinel_after:
        raise SystemExit("3.2B 보고서 해시가 변했다")
    print("done", OUT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
