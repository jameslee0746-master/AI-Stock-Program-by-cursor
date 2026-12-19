# -*- coding: utf-8 -*-
"""Stage3.3D-1: 200 codes x 20 trading days daily-bar measurement table (offline, read-only sources).

No Kiwoom, no OCX, no main.py. Network: Naver public JSON/XML + KRX KIND company list (HTTP GET only).
Writes only NEW files under data/scalp/analysis/stage33d_universe/ (prefix D1_). Refuses to overwrite.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html
import json
import os
import re
import statistics
import sys
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "scalp", "analysis", "stage33d_universe")
CACHE = os.path.join(ROOT, "data", "mc_top_allowlist_cache.json")
TICK_SUMMARY = os.path.join(ROOT, "data", "scalp", "analysis", "stage32e_integrated", "DAILY_TICK_SUMMARY.csv")

MEASURED_DATES = [
    "20261116", "20261117", "20261118", "20261120", "20261123", "20261124", "20261125",
    "20261126", "20261127", "20261130", "20261202", "20261203", "20261204", "20261207",
    "20261208", "20261209", "20261210", "20261211", "20261214", "20261215",
]
EXTRA_SESSION_DATES = ["20261119", "20261201"]  # D4 CSAT, D12 not collected: reference only
WINDOW_START = "20261110"
WINDOW_END = "20261215"
HDR = {"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/", "Accept": "application/json"}
TIMEOUT = 12
RETRIES = 3

OUTFILES = {
    "csv": "D1_MEASUREMENT_200.csv",
    "coverage": "D1_DATA_COVERAGE.csv",
    "bars": "D1_DAILY_BARS_RAW.csv",
    "summary": "D1_MEASUREMENT_SUMMARY.md",
    "sources": "D1_DATA_SOURCES_AND_BASIS_DATE.md",
    "formulas": "D1_FORMULAS_AND_CRITERIA.md",
    "failures": "D1_FAILURES_AND_NEEDS_DECISION.md",
    "log": "D1_RUN_LOG.jsonl",
    "hashes": "D1_FILE_HASHES.csv",
    "kind": "D1_SRC_KIND_LISTED_COMPANIES_raw.html",
}

LOG_FH = None


def log(event, **kw):
    rec = {"ts": dt.datetime.now().isoformat(timespec="seconds"), "event": event}
    rec.update(kw)
    LOG_FH.write(json.dumps(rec, ensure_ascii=False) + "\n")
    LOG_FH.flush()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def get_json(sess, url, params=None):
    last = None
    for i in range(RETRIES):
        try:
            r = sess.get(url, headers=HDR, params=params, timeout=TIMEOUT)
            if r.status_code != 200:
                last = "HTTP_%s" % r.status_code
            else:
                return r.json(), "OK"
        except requests.Timeout:
            last = "TIMEOUT"
        except requests.RequestException as e:
            last = "NETERR_%s" % type(e).__name__
        except ValueError:
            last = "PARSE_ERROR"
        time.sleep(0.6 * (i + 1))
    return None, last


def get_text(sess, url, params=None, enc="euc-kr"):
    last = None
    for i in range(RETRIES):
        try:
            r = sess.get(url, headers=HDR, params=params, timeout=TIMEOUT)
            if r.status_code != 200:
                last = "HTTP_%s" % r.status_code
            else:
                return r.content.decode(enc, "replace"), "OK"
        except requests.Timeout:
            last = "TIMEOUT"
        except requests.RequestException as e:
            last = "NETERR_%s" % type(e).__name__
        time.sleep(0.6 * (i + 1))
    return None, last


def fnum(v, nd=6):
    if v is None:
        return ""
    return ("%." + str(nd) + "f") % v


def main():
    global LOG_FH
    os.makedirs(OUT, exist_ok=True)
    for k, name in OUTFILES.items():
        if os.path.exists(os.path.join(OUT, name)):
            print("refuse: exists", name)
            sys.exit(2)
    # baseline hashes of everything protected
    protected = [CACHE, TICK_SUMMARY]
    for folder in ("stage33c_research", "stage33d_universe", "stage33_backtest", "stage33b_research", "stage32e_integrated"):
        base = os.path.join(ROOT, "data", "scalp", "analysis", folder)
        for dp, _, fns in os.walk(base):
            for fn in fns:
                if folder == "stage33d_universe" and fn.startswith("D1_"):
                    continue
                protected.append(os.path.join(dp, fn))
    t0 = time.time()
    LOG_FH = open(os.path.join(OUT, OUTFILES["log"]), "w", encoding="utf-8")
    pre = {}
    for p in protected:
        if os.path.getsize(p) > 100 * 1024 * 1024:
            pre[p] = ("SIZE_MTIME", os.path.getsize(p), os.path.getmtime(p))
        else:
            pre[p] = ("SHA256", sha256_file(p))
    log("start", protected_files=len(pre), measured_dates=MEASURED_DATES)

    d = json.load(open(CACHE, encoding="utf-8"))
    codes = d["codes"]
    cache_meta = {"day": d.get("day"), "saved_at": d.get("saved_at"), "source": d.get("source")}
    assert len(codes) == 200 and len(set(codes)) == 200

    sess = requests.Session()

    # KIND listed-company list (evidence for common stock)
    kind_txt, kst = get_text(sess, "http://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13")
    kind_dl = dt.datetime.now().isoformat(timespec="seconds")
    kind = {}
    if kind_txt:
        with open(os.path.join(OUT, OUTFILES["kind"]), "w", encoding="utf-8", newline="") as f:
            f.write(kind_txt)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", kind_txt, flags=re.S)
        for x in rows[1:]:
            c = [html.unescape(re.sub(r"<[^>]+>", "", q)).strip() for q in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", x, flags=re.S)]
            if len(c) >= 6:
                kind[c[2]] = {"name": c[0], "market": c[1], "listed": c[5]}
    log("kind", status=kst, n=len(kind), downloaded=kind_dl)
    if not kind:
        print("KIND failed; abort")
        sys.exit(3)

    # trading calendar from 005930 (reference)
    ref, rst = get_json(sess, "https://api.stock.naver.com/chart/domestic/item/005930/day",
                        {"startDateTime": WINDOW_START + "000000", "endDateTime": WINDOW_END + "235959"})
    if not ref:
        print("calendar failed", rst)
        sys.exit(4)
    calendar = sorted(r["localDate"] for r in ref)
    assert all(m in calendar for m in MEASURED_DATES), "measured dates not in calendar"
    for e in EXTRA_SESSION_DATES:
        assert e in calendar
    prev_of = {}
    for m in MEASURED_DATES:
        i = calendar.index(m)
        assert i > 0
        prev_of[m] = calendar[i - 1]
    need_ref = sorted({prev_of[m] for m in MEASURED_DATES} - set(MEASURED_DATES))
    log("calendar", n=len(calendar), first=calendar[0], last=calendar[-1], ref_days_needed=need_ref)

    out_rows, cov_rows, bar_rows = [], [], []
    for n, code in enumerate(codes, 1):
        rec = {"code": code, "list_rank": n}
        b, bst = get_json(sess, "https://m.stock.naver.com/api/stock/%s/basic" % code)
        time.sleep(0.08)
        ch, cst = get_json(sess, "https://api.stock.naver.com/chart/domestic/item/%s/day" % code,
                           {"startDateTime": WINDOW_START + "000000", "endDateTime": WINDOW_END + "235959"})
        time.sleep(0.08)
        ft, fst = get_text(sess, "http://fchart.stock.naver.com/sise.nhn",
                           {"symbol": code, "timeframe": "day", "count": "60", "requestType": "0"})
        time.sleep(0.08)
        name = (b or {}).get("stockName", "") if b else ""
        etype = (b or {}).get("stockEndType", "") if b else ""
        ex = ((b or {}).get("stockExchangeType") or {}).get("nameEng", "") if b else ""
        rec.update(name_naver=name, stock_end_type=etype, exchange_naver=ex, basic_status=bst)
        k = kind.get(code)
        rec["in_kind_list"] = "Y" if k else "N"
        rec["name_kind"] = k["name"] if k else ""
        rec["market_kind"] = k["market"] if k else ""
        rec["listed_date_kind"] = k["listed"] if k else ""
        rec["name_equal"] = ("Y" if k and k["name"].replace(" ", "") == name.replace(" ", "") else ("N" if k and name else ""))
        if bst != "OK" or not b:
            cs = "UNVERIFIED_NAME_FETCH_FAILED"
        elif etype != "stock":
            cs = "NOT_COMMON_BY_SOURCE_TYPE_" + (etype or "EMPTY")
        elif k:
            cs = "COMMON_STOCK_CONFIRMED_KIND"
        else:
            cs = "COMMON_STOCK_UNVERIFIED"
        rec["common_stock_status"] = cs

        bars = {}
        if ch:
            for r in ch:
                try:
                    bars[r["localDate"]] = (float(r["closePrice"]), int(r["accumulatedTradingVolume"]))
                except (KeyError, TypeError, ValueError):
                    pass
        fbars = {}
        if ft:
            for m in re.findall(r'data="([^"]+)"', ft):
                x = m.split("|")
                if len(x) >= 6:
                    try:
                        fbars[x[0]] = (float(x[4]), int(x[5]))
                    except ValueError:
                        pass
        fetch_ok = (cst == "OK" and ch is not None and len(bars) > 0 and fst == "OK" and len(fbars) > 0)
        rec["fetch_status"] = "OK" if fetch_ok else "FAILED_chart=%s_fchart=%s" % (cst, fst)

        missing, zerov, valid = [], [], []
        for m in MEASURED_DATES:
            v = bars.get(m)
            if v is None:
                missing.append(m)
            elif not (v[0] > 0 and v[1] > 0):
                zerov.append(m)
            else:
                valid.append(m)
        mism_meas, mism_ref = [], []
        compare_dates = MEASURED_DATES + need_ref + EXTRA_SESSION_DATES
        for m in compare_dates:
            a, f2 = bars.get(m), fbars.get(m)
            if a is None or f2 is None:
                continue
            if int(a[0]) != int(f2[0]) or a[1] != f2[1]:
                (mism_meas if m in MEASURED_DATES else mism_ref).append(m)
        ref_missing = [m for m in need_ref if m not in bars or not bars[m][0] > 0]
        extra_missing = [m for m in EXTRA_SESSION_DATES if m not in bars or not bars[m][0] > 0]

        complete = fetch_ok and len(valid) == 20
        rec.update(days_valid=len(valid), days_missing=len(missing), days_zero_volume=len(zerov),
                   missing_dates=";".join(missing), zero_volume_dates=";".join(zerov),
                   complete_20d="Y" if complete else "N",
                   crosscheck_mismatch_measured=";".join(mism_meas), crosscheck_mismatch_ref=";".join(mism_ref),
                   ref_days_missing=";".join(ref_missing), extra_session_days_missing=";".join(extra_missing))

        # calc gate
        reasons = []
        if not fetch_ok:
            reasons.append("FETCH_FAILED")
        if len(valid) != 20:
            reasons.append("INCOMPLETE_20D")
        if cs != "COMMON_STOCK_CONFIRMED_KIND":
            reasons.append(cs if cs.startswith("NOT_COMMON") else "COMMON_STOCK_UNVERIFIED")
        if mism_meas:
            reasons.append("SOURCE_MISMATCH_MEASURED")
        rec["calc_status"] = "COMPUTED" if not reasons else "NOT_COMPUTED:" + "|".join(reasons)

        # blank metrics
        for k2 in ("avg_volume_20d", "volume_std_20d", "volume_cv_20d", "close_mean_20d", "close_median_20d",
                   "close_min_20d", "close_max_20d", "close_last_20261215", "ret_std_pct_collected_pairs_n19",
                   "ret_std_pct_trading_day_n20"):
            rec[k2] = ""
        rec["ret_trading_day_status"] = ""
        if not reasons:
            vols = [bars[m][1] for m in MEASURED_DATES]
            cls = [bars[m][0] for m in MEASURED_DATES]
            avg = statistics.mean(vols)
            sd = statistics.stdev(vols)
            rec.update(avg_volume_20d=fnum(avg, 2), volume_std_20d=fnum(sd, 2), volume_cv_20d=fnum(sd / avg, 6),
                       close_mean_20d=fnum(statistics.mean(cls), 2), close_median_20d=fnum(statistics.median(cls), 2),
                       close_min_20d=fnum(min(cls), 0), close_max_20d=fnum(max(cls), 0),
                       close_last_20261215=fnum(cls[-1], 0))
            r19 = [(cls[i] / cls[i - 1] - 1.0) * 100.0 for i in range(1, 20)]
            rec["ret_std_pct_collected_pairs_n19"] = fnum(statistics.stdev(r19), 6)
            if ref_missing or mism_ref:
                rec["ret_trading_day_status"] = "NOT_COMPUTED_REF_DAY_" + ("MISSING" if ref_missing else "SOURCE_MISMATCH")
            else:
                r20 = []
                for m in MEASURED_DATES:
                    pc = bars[prev_of[m]][0]
                    r20.append((bars[m][0] / pc - 1.0) * 100.0)
                rec["ret_std_pct_trading_day_n20"] = fnum(statistics.stdev(r20), 6)
                rec["ret_trading_day_status"] = "COMPUTED"
        out_rows.append(rec)
        cov_rows.append({"code": code, "name_naver": name, "fetch_status": rec["fetch_status"],
                         "days_valid": len(valid), "days_missing": len(missing), "days_zero_volume": len(zerov),
                         "missing_dates": rec["missing_dates"], "zero_volume_dates": rec["zero_volume_dates"],
                         "ref_days_missing": rec["ref_days_missing"], "extra_session_days_missing": rec["extra_session_days_missing"],
                         "crosscheck_mismatch_measured": rec["crosscheck_mismatch_measured"],
                         "crosscheck_mismatch_ref": rec["crosscheck_mismatch_ref"],
                         "complete_20d": rec["complete_20d"]})
        for m in sorted(bars):
            if m in MEASURED_DATES or m in need_ref or m in EXTRA_SESSION_DATES:
                bar_rows.append({"code": code, "date": m, "close": int(bars[m][0]), "volume": bars[m][1],
                                 "fchart_close": int(fbars[m][0]) if m in fbars else "",
                                 "fchart_volume": fbars[m][1] if m in fbars else "",
                                 "role": "measured" if m in MEASURED_DATES else ("reference_extra_session" if m in EXTRA_SESSION_DATES else "reference_prev_day")})
        log("code", code=code, fetch=rec["fetch_status"], valid=len(valid), common=cs, calc=rec["calc_status"])
        if n % 25 == 0:
            print("progress", n, "elapsed %.0fs" % (time.time() - t0), flush=True)

    # 005930 comparison with Stage3.2E (read only)
    cmp_rows = []
    nav = {r["date"]: r["volume"] for r in bar_rows if r["code"] == "005930"}
    for r in csv.DictReader(open(TICK_SUMMARY, encoding="utf-8")):
        dd = r["date"].replace("-", "")
        if dd in nav:
            cmp_rows.append((r["day"], dd, nav[dd], int(r["vol_continuous"])))

    def wcsv(name, rows, cols):
        with open(os.path.join(OUT, OUTFILES[name]), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)

    cols = ["code", "list_rank", "name_naver", "name_kind", "name_equal", "exchange_naver", "market_kind", "listed_date_kind",
            "stock_end_type", "in_kind_list", "common_stock_status", "fetch_status", "days_valid", "days_missing",
            "days_zero_volume", "missing_dates", "zero_volume_dates", "complete_20d",
            "crosscheck_mismatch_measured", "crosscheck_mismatch_ref", "ref_days_missing", "calc_status",
            "avg_volume_20d", "volume_std_20d", "volume_cv_20d", "close_mean_20d", "close_median_20d", "close_min_20d",
            "close_max_20d", "close_last_20261215", "ret_std_pct_collected_pairs_n19", "ret_std_pct_trading_day_n20",
            "ret_trading_day_status", "official_avg_trading_value_20d", "official_median_trading_value_20d",
            "list_basis_day", "list_basis_note"]
    for r in out_rows:
        r["official_avg_trading_value_20d"] = ""
        r["official_median_trading_value_20d"] = ""
        r["list_basis_day"] = cache_meta["day"]
        r["list_basis_note"] = "STALE_LIST_NEEDS_REFRESH_NOT_FOR_SELECTION"
    wcsv("csv", out_rows, cols)
    wcsv("coverage", cov_rows, list(cov_rows[0].keys()))
    wcsv("bars", bar_rows, ["code", "date", "close", "volume", "fchart_close", "fchart_volume", "role"])

    # ---- summary numbers
    N = len(out_rows)
    ok_fetch = [r for r in out_rows if r["fetch_status"] == "OK"]
    complete = [r for r in out_rows if r["complete_20d"] == "Y"]
    common = [r for r in out_rows if r["common_stock_status"] == "COMMON_STOCK_CONFIRMED_KIND"]
    computed = [r for r in out_rows if r["calc_status"] == "COMPUTED"]
    failed = [r for r in out_rows if r["fetch_status"] != "OK"]
    incomplete = [r for r in out_rows if r["fetch_status"] == "OK" and r["complete_20d"] != "Y"]
    notcommon = [r for r in out_rows if r["common_stock_status"].startswith("NOT_COMMON")]
    unverified = [r for r in out_rows if r["common_stock_status"] in ("COMMON_STOCK_UNVERIFIED", "UNVERIFIED_NAME_FETCH_FAILED")]
    mism = [r for r in out_rows if r["crosscheck_mismatch_measured"]]
    td_ok = [r for r in computed if r["ret_trading_day_status"] == "COMPUTED"]
    name_ne = [r for r in out_rows if r["name_equal"] == "N"]
    comp_and_common_incomplete = [r for r in common if r["complete_20d"] != "Y"]

    def codes_of(rs, extra=None):
        return ", ".join(("%s(%s)" % (r["code"], r["name_naver"] or "?")) for r in rs) or "없음"

    summ = {
        "N": N, "fetch_ok": len(ok_fetch), "complete": len(complete), "common": len(common), "computed": len(computed),
        "failed": len(failed), "incomplete": len(incomplete), "notcommon": len(notcommon), "unverified": len(unverified),
        "mismatch": len(mism), "td_ok": len(td_ok), "name_ne": len(name_ne),
    }
    log("summary", **summ)

    def w(name, text):
        with open(os.path.join(OUT, OUTFILES[name]), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    pct = lambda a: "%.1f%%" % (100.0 * a / N)
    w("summary", "\n".join([
        "# Stage3.3D-1 측정 요약",
        "",
        "Stage3.3과 Stage3.3B 결론은 그대로다. 채택 전략 없음. 종목 선정, 전략 생성, 실시간 수집은 하지 않았다.",
        "",
        "**목록 기준일 %s (저장 %s, 출처 %s).** 최신 목록이 아니며 최종 선정에 쓰지 않는다. 선정 전에 목록 갱신이 필요하다." % (cache_meta["day"], cache_meta["saved_at"], cache_meta["source"]),
        "",
        "공식 20일 평균 거래대금은 이번에도 없다. 해당 열 두 개는 전 종목 빈 칸이다. 종가×거래량, 시가총액, 당일 거래대금으로 대체하지 않았다.",
        "",
        "## 단계별 종목 수 (분모 200)",
        "",
        "| 단계 | 종목 수 | 비율 |",
        "| --- | ---: | ---: |",
        "| 데이터 확보 성공 (기본·일봉·교차 경로 모두 응답) | %d | %s |" % (len(ok_fetch), pct(len(ok_fetch))),
        "| 20일 데이터 완전 (측정일 20개 모두 종가>0, 거래량>0) | %d | %s |" % (len(complete), pct(len(complete))),
        "| 보통주 확인 (KIND 상장법인 목록 + 네이버 상품구분 stock) | %d | %s |" % (len(common), pct(len(common))),
        "| 최종 지표 계산 가능 (위 세 조건 + 측정일 교차 불일치 없음) | %d | %s |" % (len(computed), pct(len(computed))),
        "| 그중 거래일 기준 수익률 표준편차까지 계산 | %d | %s |" % (len(td_ok), pct(len(td_ok))),
        "",
        "측정 성공률은 계산 가능 종목 수 / 200 = %s 이다." % pct(len(computed)),
        "",
        "## 제외·실패 구분",
        "",
        "| 구분 | 종목 수 |",
        "| --- | ---: |",
        "| 조회 실패 | %d |" % len(failed),
        "| 조회는 됐으나 20일 불완전 | %d |" % len(incomplete),
        "| 상품구분이 stock 이 아님 (출처 기준 보통주 아님) | %d |" % len(notcommon),
        "| COMMON_STOCK_UNVERIFIED (KIND 목록에 없고 stock 구분) | %d |" % len(unverified),
        "| 보통주 확인됐으나 20일 불완전 | %d |" % len(comp_and_common_incomplete),
        "| 측정일 교차 경로 불일치 | %d |" % len(mism),
        "| KIND 회사명과 네이버 종목명 문자열이 다름 (게이트에 쓰지 않음) | %d |" % len(name_ne),
        "",
        "## 코드 목록",
        "",
        "조회 실패: " + codes_of(failed),
        "",
        "조회는 됐으나 20일 불완전: " + codes_of(incomplete),
        "",
        "상품구분 stock 아님: " + codes_of(notcommon),
        "",
        "COMMON_STOCK_UNVERIFIED: " + codes_of(unverified),
        "",
        "측정일 교차 불일치: " + codes_of(mism),
        "",
        "## 해석 제한",
        "",
        "이 표는 측정만 한다. 평균 거래량이 크다는 사실이 선정 사유가 아니다. 그룹, 원화 컷, 정원은 정하지 않았다. 빈 그룹도 채우지 않았다.",
        "",
        "네이버 일봉 거래량은 Stage3.2E 연속매매 거래량과 정의가 다르다. 005930 20일 비교는 `D1_DATA_SOURCES_AND_BASIS_DATE.md` 에 있다.",
        "",
    ]))

    cmpl = ["| 일 | 날짜 | 네이버 일봉 거래량 | Stage3.2E 연속매매 거래량 | 비 (연속/일봉) |", "| --- | --- | ---: | ---: | ---: |"]
    for dayl, dd, nv_, cv_ in cmp_rows:
        cmpl.append("| %s | %s | %d | %d | %.3f |" % (dayl, dd, nv_, cv_, cv_ / nv_))
    ratios = [cv_ / nv_ for _, _, nv_, cv_ in cmp_rows]
    w("sources", "\n".join([
        "# 데이터 출처와 기준일",
        "",
        "모두 HTTP GET 읽기 요청이다. Kiwoom OCX, CommConnect, 주문, `main.py` 는 쓰지 않았다.",
        "",
        "| 용도 | 출처 | 비고 |",
        "| --- | --- | --- |",
        "| 대상 목록 | `data/mc_top_allowlist_cache.json` | 기준일 %s, 저장 %s, 출처 %s, 200코드. 읽기만 함. 최신 아님 |" % (cache_meta["day"], cache_meta["saved_at"], cache_meta["source"]),
        "| 종목명·상품구분·시장 | 네이버 `m.stock.naver.com/api/stock/{code}/basic` | 필드 `stockName`, `stockEndType`, `stockExchangeType`. `stockEndType` 은 우선주도 `stock` 으로 준다. 보통주 판정에 단독으로 쓰지 않음 |",
        "| 일봉 종가·거래량 (1차) | 네이버 `api.stock.naver.com/chart/domestic/item/{code}/day` | 조회 구간 %s~%s. 필드 `closePrice`, `accumulatedTradingVolume`. 수정주가 여부는 문서에 없음 |" % (WINDOW_START, WINDOW_END),
        "| 일봉 교차 확인 | 네이버 `fchart.stock.naver.com/sise.nhn` | 같은 업스트림일 수 있어 독립 검증이라고 하지 않음. 일치 여부만 기록 |",
        "| 보통주 확인 근거 | KRX KIND 상장법인목록 (`kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13`) | 법인당 종목코드 하나를 싣는 목록. 우선주, ETF 는 없음(이번에 005935, 005385, 005387, 069500, 360750 부재 확인). 다운로드 %s, 원본은 `D1_SRC_KIND_LISTED_COMPANIES_raw.html`, 행 %d |" % (kind_dl, len(kind)),
        "| 005930 거래량 비교 | `data/scalp/analysis/stage32e_integrated/DAILY_TICK_SUMMARY.csv` | 읽기만 함 |",
        "",
        "## 측정일",
        "",
        "20거래일: " + ", ".join(MEASURED_DATES),
        "",
        "2026-11-19(수능 세션, D4)와 2026-12-01(수집 없음, D12)은 평균에 넣지 않았다. 거래일 수익률의 직전일 종가에는 필요하면 쓴다. 직전일 참고일: " + ", ".join(need_ref) + ".",
        "",
        "거래 달력은 005930 일봉 날짜에서 가져왔다. 005930 응답이 달력으로 옳다는 별도 근거(예: 거래소 달력)는 없다.",
        "",
        "## 005930: 네이버 일봉 거래량 vs 수집 연속매매 거래량",
        "",
        *cmpl,
        "",
        "연속매매 거래량은 일봉 거래량의 %.3f ~ %.3f 배다. 정의가 같지 않다. 일봉 쪽에 무엇이 더 들어 있는지(단일가, 시간외, 다른 거래소 등)는 이번에 확인하지 않았다. 이 차이를 보정하지 않았고, Stage3.2E 거래량과 이 표의 거래량을 섞어 쓰지 않는다. 비가 낮은 날(D11, D19)이 어떤 사유인지도 확인하지 않았다." % (min(ratios), max(ratios)),
        "",
        "## 공식 거래대금",
        "",
        "공식 20일 평균 거래대금과 중앙값은 없다. KRX 일별 거래대금 경로는 이전 단계에서 HTTPS 8초 제한에 응답하지 않았고, 이번에는 다시 호출하지 않았다. 네이버 일봉에는 거래대금 필드가 없다.",
        "",
    ]))

    w("formulas", "\n".join([
        "# 계산식과 산출 기준",
        "",
        "## 단위·표기",
        "",
        "가격은 원, 거래량은 주, 수익률은 퍼센트 포인트. 연율화하지 않는다. 표준편차는 모두 표본표준편차(분모 n−1)다.",
        "",
        "## 일 유효 조건",
        "",
        "측정일 한 날이 유효하려면 일봉 행이 있고 종가 > 0 이고 거래량 > 0 이어야 한다. 행이 없으면 누락, 거래량이 0 이면 `days_zero_volume` 으로 센다. 누락과 0 거래량은 둘 다 완전한 20일에 포함하지 않는다. 값은 채우거나 보간하지 않았다.",
        "",
        "완전한 20일: 유효일이 20이고, 기본·일봉·교차 경로 조회가 모두 응답한 종목.",
        "",
        "## 보통주 상태",
        "",
        "| 상태 | 조건 |",
        "| --- | --- |",
        "| COMMON_STOCK_CONFIRMED_KIND | 네이버 `stockEndType`=stock 이고 코드가 KIND 상장법인목록에 있음 |",
        "| NOT_COMMON_BY_SOURCE_TYPE_{type} | `stockEndType` 이 stock 이 아님 (예: etf) |",
        "| COMMON_STOCK_UNVERIFIED | stock 이지만 KIND 목록에 없음. 우선주일 가능성이 높지만 단정하지 않는다 |",
        "| UNVERIFIED_NAME_FETCH_FAILED | 기본 정보 조회 실패 |",
        "",
        "종목명 문자열(‘우’ 등), 코드 끝자리 규칙으로는 보통주를 추정하지 않았다. KIND 목록으로 확인한 것이 ‘보통주’ 라는 문장은 목록이 법인당 대표 종목코드를 싣는다는 점에 기댄다. 이 수용 여부는 NEEDS_DECISION 에 올렸다.",
        "",
        "## 지표 (계산 가능 종목만)",
        "",
        "측정일 순서의 종가 c_1..c_20, 거래량 v_1..v_20.",
        "",
        "- 평균 거래량 = mean(v)",
        "- 거래량 표준편차 = stdev(v, ddof=1)",
        "- 거래량 CV = 거래량 표준편차 / 평균 거래량",
        "- 종가 평균, 중앙값, 최저, 최고 = c 의 mean, median, min, max. 마지막 거래일 종가 = c_20 (2026-12-15)",
        "- 수익률 표준편차(수집일 쌍, n=19): r_i = (c_i / c_{i-1} − 1) × 100, i=2..20. 11-18→11-20 과 11-30→12-02 두 쌍은 사이에 거래일 하나(11-19, 12-01)가 있어 이틀 수익률이다. 이 방식은 이전 문서 UNIVERSE_MEASUREMENT_PLAN.md 의 ‘인접한 두 수집일의 종가 수익률’ 정의와 같다.",
        "- 수익률 표준편차(거래일 기준, n=20): r_i = (c_i / c_prev(i) − 1) × 100, c_prev 는 거래 달력상 바로 앞 거래일 종가. 첫 날 11-16 의 직전일은 11-13 이고, 11-19, 12-01 종가가 쓰인다. 그 종가가 없거나 교차 경로와 다르면 이 열만 비운다.",
        "",
        "위 두 정의 중 무엇이 일별 변동성인지는 요청 문구와 이전 문서가 정확히 같지 않아 정하지 않았다. 둘 다 별도 열로 남겼다 (NEEDS_DECISION).",
        "",
        "## 계산 가능 조건",
        "",
        "`calc_status` = COMPUTED 은 다음을 모두 만족해야 한다.",
        "",
        "1. 조회 성공 (기본, 일봉, 교차 경로)",
        "2. 완전한 20일",
        "3. COMMON_STOCK_CONFIRMED_KIND",
        "4. 측정일 20개 모두에서 일봉 종가·거래량이 교차 경로와 일치 (종가는 원 단위 정수 비교)",
        "",
        "아니면 `NOT_COMPUTED:` 뒤에 사유를 ‘|’ 로 모두 적는다. 계산 불가 종목의 지표 칸은 빈 칸이다.",
        "",
        "## 계산하지 않은 것",
        "",
        "- 거래대금 (공식 값 없음, 대용값도 만들지 않음)",
        "- 스프레드, 1틱 비율, 호가 잔량",
        "- 호가단위 구간별 일수, 고저 범위 변동성 (이전 문서에 있었으나 이번 요청 지표가 아님)",
        "- 순위, 그룹 배정, 정원, 원화 컷",
        "",
    ]))

    nd = [
        "# 측정 실패와 NEEDS_DECISION",
        "",
        "## 측정 실패·제외",
        "",
        "- 조회 실패 %d종목: %s" % (len(failed), codes_of(failed)),
        "- 20일 불완전 %d종목: %s" % (len(incomplete), codes_of(incomplete)),
        "- 상품구분이 stock 이 아님 %d종목: %s" % (len(notcommon), codes_of(notcommon)),
        "- COMMON_STOCK_UNVERIFIED %d종목: %s" % (len(unverified), codes_of(unverified)),
        "- 측정일 교차 불일치 %d종목: %s" % (len(mism), codes_of(mism)),
        "",
        "각 종목의 날짜·사유는 `D1_DATA_COVERAGE.csv` 와 `D1_MEASUREMENT_200.csv` 의 `calc_status` 에 있다.",
        "",
        "## NEEDS_DECISION",
        "",
        "상태는 모두 미결이다. 이 목록의 항목을 PASS 로 바꾸지 않았다.",
        "",
        "1. KIND 상장법인목록 일치를 ‘보통주 확인’ 으로 받아들일지. 받아들이지 않으면 `COMMON_STOCK_CONFIRMED_KIND` 종목도 `COMMON_STOCK_UNVERIFIED` 로 되돌려 계산 가능 종목이 0이 된다. 이번 표는 열 `common_stock_status` 로 구분해 두었다.",
        "2. 일별 변동성 정의. 수집일 쌍 n=19 와 거래일 기준 n=20 중 어느 쪽을 쓸지. 이전 문서(수집일 쌍)와 이번 요청 문구(일별 수익률)가 같다고 단정할 수 없다.",
        "3. 공식 20일 거래대금의 출처. 이번에도 없다. KRX 경로를 제한 시간을 두고 다시 시도할지, 다른 공식 출처를 쓸지.",
        "4. 네이버 일봉 거래량의 정의. 005930 에서 수집 연속매매 거래량의 1.1~1.9배다. 어떤 세션이 포함되는지 확인되지 않았다. 이 거래량으로 순위를 정해도 되는지.",
        "5. 네이버 일봉 종가의 수정주가 여부. 교차 경로와의 일치는 확인했으나 두 경로가 같은 업스트림이면 독립 검증이 아니다. 액면분할 등이 있는 종목이 있으면 수익률이 틀릴 수 있다.",
        "6. 거래 달력. 005930 일봉 날짜를 달력으로 썼다. 거래소 달력과 대조하지 않았다.",
        "7. 목록 갱신. 2026-11-05 시가총액 200종은 오래된 명단이다. 갱신 방법과 새 파일 위치.",
        "8. 거래일 수 20의 충분성, 그룹 정의, 원화 컷, 정원. 이번 단계에서 정하지 않았다.",
        "9. 거래량이 0 인 날을 누락과 같이 완전성 실패로 본 규칙(거래정지일 처리).",
        "",
    ]
    w("failures", "\n".join(nd))

    # post-run protected check
    changed = []
    for p, v in pre.items():
        now = ("SHA256", sha256_file(p)) if v[0] == "SHA256" else ("SIZE_MTIME", os.path.getsize(p), os.path.getmtime(p))
        if now != v:
            changed.append(p)
    log("protected_check", changed=changed, checked=len(pre))
    log("done", elapsed=round(time.time() - t0, 1))
    LOG_FH.close()

    # hashes
    hrows = []
    for key in ("csv", "coverage", "bars", "summary", "sources", "formulas", "failures", "log", "kind"):
        p = os.path.join(OUT, OUTFILES[key])
        hrows.append({"role": "output", "path": os.path.relpath(p, ROOT), "bytes": os.path.getsize(p), "sha256": sha256_file(p)})
    for p in (CACHE, TICK_SUMMARY):
        hrows.append({"role": "input_readonly", "path": os.path.relpath(p, ROOT), "bytes": os.path.getsize(p), "sha256": sha256_file(p)})
    with open(os.path.join(OUT, OUTFILES["hashes"]), "w", encoding="utf-8", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=["role", "path", "bytes", "sha256"])
        wr.writeheader()
        wr.writerows(hrows)
    print("done", json.dumps(summ), "protected_changed", changed)


if __name__ == "__main__":
    main()
