"""Compute close-session Top60 evidence without substituting partial data."""

import argparse
import io
import json
import math
import re
import sqlite3
import zipfile
from contextlib import closing
from datetime import datetime

from index_daily_history import KST

VERSION = "late_session_v1"
SESSION = "정규장(16:00)"
VERIFIED = "KIS_KRX_CLOSE_PRE1540"
MARKETS = {"KOSPI": "kospi", "KOSDAQ": "kosdaq"}
ROOT = "https://new.real.download.dws.co.kr/common/master/"
TOL = 0.0015  # 0.15% below the opening support zone is a material breach.


def load_exchange_map():
    import requests
    found = {}
    for market, file in MARKETS.items():
        path = file + "_code.mst"
        response = requests.get(ROOT + path + ".zip", timeout=6)
        response.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            member = archive.getinfo(path)
            if member.file_size > 8_000_000:
                raise ValueError("unexpectedly large KIS master")
            content = archive.read(member).decode("cp949")
        codes = {line[:9].strip() for line in content.splitlines() if len(line) > 21}
        codes = {code for code in codes if re.fullmatch("[0-9A-Z]{6}", code)}
        if len(codes) < 500:
            raise ValueError(f"incomplete {market} master")
        found[market] = codes
    return {code: market for market, codes in found.items()
            for code in codes - found["KOSDAQ" if market == "KOSPI" else "KOSPI"]}


def time_labels(first, last):
    return {f"{m // 60:02d}:{m % 60:02d}" for m in range(first, last + 1)}


ALL = time_labels(9 * 60, 15 * 60 + 19) | {"15:30"}
LATE = time_labels(14 * 60, 15 * 60 + 19) | {"15:30"}
SETUP = time_labels(14 * 60, 14 * 60 + 29)
TEST = time_labels(14 * 60 + 30, 15 * 60 + 19) | {"15:30"}


def valid_ohlc(row):
    try:
        op, high, low, close = (float(row[k]) for k in ("open", "high", "low", "close"))
        return all(math.isfinite(v) for v in (op, high, low, close)) and 0 < low <= min(op, close) <= max(op, close) <= high
    except (ValueError, TypeError, KeyError):
        return False


def covered(times, expected, fraction=0.90):
    return len(set(times) & expected) >= math.ceil(len(expected) * fraction)


def compute(bars, index_bars, *, verified_close=None):
    stock = {r["bar_time"]: r for r in bars if r["bar_time"] in ALL and valid_ohlc(r)}
    bench = {r["bar_time"]: r for r in index_bars if r["bar_time"] in LATE and valid_ohlc(r)}
    close = stock.get("15:30", {}).get("close")
    flags = []
    out = dict(relative_strength_pp=None, support_status="insufficient_data", support_price=None,
               support_test_low=None, close_location_pct=None, drawdown_from_high_pct=None,
               valid_day_bars=len(stock), matched_late_bars=len(set(stock) & set(bench)), flags=flags)
    if close is None:
        flags.append("missing_1530_bar")
        return out
    if verified_close is not None and not math.isclose(close, verified_close, rel_tol=0, abs_tol=0.0001):
        flags.append("close_mismatch")
        return out
    if "14:00" in stock and {"14:00", "15:30"} <= bench.keys() and covered(set(stock) & set(bench), LATE):
        stock_return = close / stock["14:00"]["close"] - 1
        index_return = bench["15:30"]["close"] / bench["14:00"]["close"] - 1
        out["relative_strength_pp"] = round((stock_return - index_return) * 100, 4)
    else:
        flags.append("insufficient_matched_late_bars")
    if "14:00" in stock and covered(stock, SETUP) and covered(stock, TEST):
        level = min(stock[t]["low"] for t in SETUP & stock.keys())
        tested = min(stock[t]["low"] for t in TEST & stock.keys())
        if tested > level * (1 + TOL):
            status = "not_tested"
        elif tested < level * (1 - TOL):
            status = "reclaimed" if close >= level else "broken"
        else:
            status = "held"
        out.update(
            support_status=status, support_price=level, support_test_low=tested,
            support_complete=(SETUP | TEST) <= set(stock),
        )
    else:
        flags.append("insufficient_support_bars")
    if "09:00" in stock and all(covered(stock, expected) for expected in (
        time_labels(540, 659), time_labels(660, 839), LATE
    )):
        high = max(r["high"] for r in stock.values())
        low = min(r["low"] for r in stock.values())
        if high > low:
            out["close_location_pct"] = round(100 * (close - low) / (high - low), 2)
        else:
            flags.append("zero_day_range")
        out["drawdown_from_high_pct"] = round(100 * (close / high - 1), 4)
    else:
        flags.append("insufficient_full_session_bars")
    return out


def run(db_path, trade_date, *, save=False, exchanges=None, allow_legacy=False, now=None,
        verified_candidates=None):
    trade_date = datetime.strptime(trade_date, "%Y%m%d").strftime("%Y%m%d")
    now = (now or datetime.now(KST)).astimezone(KST)
    if trade_date > now.strftime("%Y%m%d") or (trade_date == now.strftime("%Y%m%d") and now.hour < 16):
        raise ValueError("close-session evidence is available only at or after 16:00 KST")
    if save and (allow_legacy or trade_date != now.strftime("%Y%m%d")):
        raise ValueError("historical replays are diagnostics only")
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        top = conn.execute("SELECT ticker,name,close,data_source FROM daily_stocks "
                           "WHERE date=? AND session=? AND category='VOLUME_TOP_60' "
                           "ORDER BY trading_value DESC,ticker", (trade_date, SESSION)).fetchall() if verified_candidates is None else verified_candidates
        if (not top or len({r["ticker"] for r in top}) != len(top)
                or (verified_candidates is None and len(top) != 60)):
            return {"date": trade_date, "status": "missing_or_incomplete_close_top60", "universe": len(top), "rows": []}
        legacy = any(r["data_source"] != VERIFIED for r in top)
        if legacy and not allow_legacy:
            return {"date": trade_date, "status": "unverified_close_top60", "universe": len(top), "rows": []}
        stamp = now.isoformat(timespec="seconds")
        if exchanges is None:
            try:
                exchanges = load_exchange_map()
            except Exception as error:
                print(f"[Late Session] benchmark master unavailable: {type(error).__name__}")
                exchanges = {}
        indexes = {name: [dict(r) for r in conn.execute(
            "SELECT bar_time,open,high,low,close FROM intraday_index_bars WHERE trade_date=? AND index_name=?",
            (trade_date, name))] for name in MARKETS}
        results = []
        for item in top:
            ticker = item["ticker"]
            market = exchanges.get(ticker)
            bars = [dict(r) for r in conn.execute(
                "SELECT bar_time,open,high,low,close FROM intraday_stock_bars WHERE trade_date=? AND ticker=?",
                (trade_date, ticker))]
            price = None if legacy else item["close"]
            result = compute(bars, indexes.get(market, []), verified_close=price)
            if not market:
                result["flags"].append("unknown_listing_market")
            if price is None and not legacy:
                result = compute([], [], verified_close=None)
                result["flags"] = ["unverified_close_price"]
            results.append(dict(result, ticker=ticker, name=item["name"], benchmark=market,
                                benchmark_source="KIS_listings_at_computation" if market else None,
                                candidate_source=item["data_source"]))
        if save:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS late_session_features (
                    trade_date TEXT NOT NULL, ticker TEXT NOT NULL, version TEXT NOT NULL,
                    payload TEXT NOT NULL, computed_at_kst TEXT NOT NULL,
                    PRIMARY KEY(trade_date,ticker,version))""")
                conn.executemany(
                    "INSERT INTO late_session_features VALUES(?,?,?,?,?) "
                    "ON CONFLICT(trade_date,ticker,version) DO UPDATE SET payload=excluded.payload,"
                    "computed_at_kst=excluded.computed_at_kst WHERE payload IS NOT excluded.payload",
                    [(trade_date, row["ticker"], VERSION, json.dumps(row, allow_nan=False, sort_keys=True), stamp)
                     for row in results],
                )
    counts = {k: sum(r[k] is not None for r in results) for k in (
        "relative_strength_pp", "support_price", "close_location_pct", "drawdown_from_high_pct")}
    return {"date": trade_date, "status": "legacy_replay" if legacy else
            ("complete" if all(v == len(results) for v in counts.values()) else "partial"),
            "universe": len(results), "counts": counts, "rows": results,
            "partial_universe": verified_candidates is not None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--date", required=True)
    parser.add_argument("--allow-legacy", action="store_true")
    parser.add_argument("--save", action="store_true")
    args = parser.parse_args()
    output = run(args.db, args.date, save=args.save, allow_legacy=args.allow_legacy)
    print(json.dumps(output, ensure_ascii=True))
