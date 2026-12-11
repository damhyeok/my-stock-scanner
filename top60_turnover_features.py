"""Compare exact-cutoff KIS turnover without calling it verified KRX session turnover."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from analysis_schedule import FULL_ANALYSIS_SLOTS
from index_daily_history import KST

THRESHOLD_KRW = 150_000_000_000
LOOKBACK = 20
VERSION = "kis_cutoff_v1"
CLOSE_SESSION = "정규장(16:00)"
CLOSE_SOURCE = "KIS_KRX_CLOSE_PRE1540"
MINUTE_SOURCE = "KIS_J_CURRENT_MINUTE"
SLOTS = {session: minutes for minutes, _, session in FULL_ANALYSIS_SLOTS}


def cutoff_for(session):
    if session not in SLOTS:
        return None
    if session == CLOSE_SESSION:
        return "KRX_CLOSE_PRE1540"
    minute = SLOTS[session] - 1  # A start-labelled 14:50 bar is not complete at 14:50.
    return f"{minute // 60:02d}:{minute % 60:02d}"


CAPTURE_TIMES = {cutoff_for(s) for s in SLOTS if s != CLOSE_SESSION}


def exact_amount(value):
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,16}", text):
        return None
    return int(text)


def capture_minutes(conn, trade_date, ticker, rows, collected_at):
    """Retain only dated, completed cutoff minutes from the existing KIS J calls."""
    observed = datetime.fromisoformat(collected_at)
    if observed.strftime("%Y%m%d") != trade_date:
        return
    completed_before = observed.strftime("%H:%M")
    records = []
    for time, row in rows.items():
        if (time not in CAPTURE_TIMES or time >= completed_before
                or str(row.get("stck_bsop_date") or "") != trade_date):
            continue
        value = exact_amount(row.get("acml_tr_pbmn"))
        if value is not None:
            records.append((trade_date, ticker, time, value, MINUTE_SOURCE, collected_at))
    if not records:
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS stock_turnover_minutes (
        trade_date TEXT NOT NULL,ticker TEXT NOT NULL,bar_time TEXT NOT NULL,
        kis_turnover_krw INTEGER NOT NULL,source TEXT NOT NULL,observed_at_kst TEXT NOT NULL,
        PRIMARY KEY(trade_date,ticker,bar_time))""")
    conn.executemany("INSERT OR IGNORE INTO stock_turnover_minutes VALUES(?,?,?,?,?,?)", records)


def calculate(value, history):
    if value is None:
        return None, None, None
    reached = value >= THRESHOLD_KRW
    if len(history) != LOOKBACK or any(v is None for v in history):
        return reached, None, None
    average = sum(history) / LOOKBACK
    return reached, average, round(value / average, 4) if average > 0 else None


def run(db_path, trade_date, session, *, save=False, now=None):
    trade_date = datetime.strptime(trade_date, "%Y%m%d").strftime("%Y%m%d")
    now = (now or datetime.now(KST)).astimezone(KST)
    if save and now.strftime("%Y%m%d") != trade_date:
        raise ValueError("historical turnover replays may not create observations")
    cutoff = cutoff_for(session)
    if cutoff is None:
        return {"status": "unsupported_session", "rows": []}
    source = CLOSE_SOURCE if session == CLOSE_SESSION else MINUTE_SOURCE
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        top = conn.execute("SELECT ticker,name,close,trading_value,data_source FROM daily_stocks "
                           "WHERE date=? AND session=? AND category='VOLUME_TOP_60' "
                           "ORDER BY trading_value DESC,ticker", (trade_date, session)).fetchall()
        if len(top) != 60 or len({r["ticker"] for r in top}) != 60:
            return {"status": "missing_or_incomplete_top60", "date": trade_date, "universe": len(top), "rows": []}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        days = [r[0] for r in conn.execute("SELECT trade_date FROM market_index_daily WHERE index_code='0001' "
                                           "AND trade_date<? ORDER BY trade_date DESC LIMIT ?",
                                           (trade_date, LOOKBACK))] if "market_index_daily" in tables else []

        def load_minute(day, ticker):
            if "stock_turnover_minutes" not in tables:
                return None
            row = conn.execute("SELECT kis_turnover_krw FROM stock_turnover_minutes "
                               "WHERE trade_date=? AND ticker=? AND bar_time=? AND source=?",
                               (day, ticker, cutoff, MINUTE_SOURCE)).fetchone()
            return row[0] if row else None

        results = []
        for item in top:
            ticker = item["ticker"]
            value = (exact_amount(item["trading_value"]) if item["data_source"] == CLOSE_SOURCE
                     else None) if session == CLOSE_SESSION else load_minute(trade_date, ticker)
            past = {}
            if "top60_turnover_features" in tables and days:
                past = {r[0]: r[1] for r in conn.execute(
                    "SELECT trade_date,kis_turnover_krw FROM top60_turnover_features "
                    "WHERE ticker=? AND session=? AND cutoff=? AND source=? AND version=? "
                    "AND trade_date BETWEEN ? AND ?",
                    (ticker, session, cutoff, source, VERSION, min(days), max(days)))}
            history = [past.get(day) for day in days]
            reached, average, multiple = calculate(value, history)
            results.append(dict(ticker=ticker, name=item["name"], cutoff=cutoff, source=source,
                                kis_turnover_krw=value, kis_reached_1500eok=reached,
                                regular_only_reached_1500eok=None, regular_scope="unverified",
                                prior_same_slot_samples=sum(v is not None for v in history),
                                kis_same_slot_avg_krw=average, kis_same_slot_multiple=multiple))
        if save:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS top60_turnover_features (
                    trade_date TEXT NOT NULL,session TEXT NOT NULL,ticker TEXT NOT NULL,version TEXT NOT NULL,
                    cutoff TEXT NOT NULL,source TEXT NOT NULL,kis_turnover_krw INTEGER,
                    payload TEXT NOT NULL,computed_at_kst TEXT NOT NULL,
                    PRIMARY KEY(trade_date,session,ticker,version))""")
                conn.executemany("""
                    INSERT INTO top60_turnover_features VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(trade_date,session,ticker,version) DO UPDATE SET
                        kis_turnover_krw=excluded.kis_turnover_krw,payload=excluded.payload,
                        computed_at_kst=excluded.computed_at_kst
                    WHERE top60_turnover_features.kis_turnover_krw IS NULL
                      AND excluded.kis_turnover_krw IS NOT NULL
                    """, [(trade_date, session, r["ticker"], VERSION, cutoff, source, r["kis_turnover_krw"],
                           json.dumps(r, sort_keys=True, allow_nan=False), now.isoformat(timespec="seconds"))
                          for r in results])
    return {"date": trade_date, "session": session, "universe": len(results),
            "kis_turnover_available": sum(r["kis_turnover_krw"] is not None for r in results),
            "comparable_20_day_multiples": sum(r["kis_same_slot_multiple"] is not None for r in results),
            "rows": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--date", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.db, args.date, args.session), ensure_ascii=True))
