"""Private KIS equity-market turnover and investor net amounts, with time provenance."""

import argparse
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from analysis_schedule import FULL_ANALYSIS_SLOTS
from index_daily_history import KST

MARKETS = {"0001": ("KSP", "S001"), "1001": ("KSQ", "S101")}
FLOW_FIELDS = ("prsn_ntby_tr_pbmn", "frgn_ntby_tr_pbmn", "orgn_ntby_tr_pbmn")
SLOTS = {cron: minutes for minutes, cron, _ in FULL_ANALYSIS_SLOTS}


def raw_int(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def flow_values(payload, day, *, daily):
    rows = payload.get("output")
    rows = rows if isinstance(rows, list) else [rows]
    valid = [r for r in rows if isinstance(r, dict)
             and (r.get("stck_bsop_date") == day if daily
                  else r.get("stck_bsop_date") in (None, "", day))]
    if len(valid) != 1:
        return (None, None, None)
    return tuple(raw_int(valid[0].get(key)) for key in FLOW_FIELDS)


def minute_turnover(payload, observed):
    day = observed.strftime("%Y%m%d")
    cutoff = observed.replace(second=0, microsecond=0)
    candidates = []
    for row in payload.get("output2") or []:
        if row.get("stck_bsop_date") != day:
            continue
        try:
            stamp = datetime.strptime(day + row["stck_cntg_hour"], "%Y%m%d%H%M%S").replace(tzinfo=KST)
        except (KeyError, ValueError, TypeError):
            continue
        if cutoff - timedelta(minutes=5) <= stamp < cutoff:
            candidates.append((stamp, raw_int(row.get("acml_tr_pbmn"))))
    if not candidates:
        return None, None
    stamp, value = max(candidates, key=lambda item: item[0])
    return (value, stamp.isoformat(timespec="seconds")) if value is not None and value >= 0 else (None, None)


def phase_for_slot(now, cron):
    if now.weekday() >= 5 or cron not in SLOTS:
        return None
    minute = now.hour * 60 + now.minute
    scheduled = SLOTS[cron]
    if scheduled == 16 * 60:
        return "closing_preview" if scheduled <= minute < 18 * 60 else None
    if scheduled <= minute <= scheduled + 8 and minute < 15 * 60 + 30:
        return "intraday"
    return None


def collect(db_path, *, cron=None, daily_date=None, fetch=None, clock=None):
    """Record no fabricated intraday observations. Explicit dates are daily-only."""
    clock = clock or (lambda: datetime.now(KST))
    started = clock().astimezone(KST)
    today = started.strftime("%Y%m%d")
    if daily_date is not None:
        day = datetime.strptime(daily_date, "%Y%m%d").strftime("%Y%m%d")
        if day > today or (day == today and started.hour < 18):
            raise ValueError("daily collection must be after the reporting window")
        phase, slot = "daily_reported", "DAILY"
    else:
        day = today
        phase = phase_for_slot(started, cron)
        if phase is None:
            return {"status": "outside_slot_window", "at": started.isoformat(timespec="seconds")}
        minute = SLOTS[cron]
        slot = f"{minute // 60:02d}:{minute % 60:02d}"

    if fetch is None:
        from crawler import StockCrawler
        crawler = StockCrawler(":memory:")

        def fetch(path, tr, params):
            headers = dict(tr_id=tr, custtype="P", appkey=crawler.kis_app_key, appsecret=crawler.kis_app_secret)
            # Bound this optional collection: no general retries before the main job.
            payload, _ = crawler._close_kis_json(
                crawler.kis_base_url + "/uapi/domestic-stock/v1/quotations/" + path,
                headers, params, timeout=4)
            return payload

    def request(path, tr, **params):
        try:
            return fetch(path, tr, params)
        except Exception as error:
            print(f"[Market Cash Flow Warning] {tr} {type(error).__name__}")
            return {}

    def iso(stamp):
        return stamp.isoformat(timespec="seconds")

    rows = []
    for code, (market, sector) in MARKETS.items():
        if phase == "intraday":
            ftr, ttr = "FHPTJ04030000", "FHKUP03500200"
            f = request("inquire-investor-time-by-market", ftr, FID_INPUT_ISCD="999", FID_INPUT_ISCD_2=sector)
            flow_at = clock().astimezone(KST)
            t = request("inquire-time-indexchartprice", ttr, FID_COND_MRKT_DIV_CODE="U",
                        FID_ETC_CLS_CODE="0", FID_INPUT_ISCD=code, FID_INPUT_HOUR_1="60",
                        FID_PW_DATA_INCU_YN="Y")
            turnover_at = clock().astimezone(KST)
            if phase_for_slot(flow_at, cron) != phase or phase_for_slot(turnover_at, cron) != phase:
                continue
            turnover, turnover_basis = minute_turnover(t, turnover_at)
        else:
            ftr, ttr = "FHPTJ04040000", "KIS_FHKUP03500100"
            f = request("inquire-investor-daily-by-market", ftr, FID_COND_MRKT_DIV_CODE="U",
                        FID_INPUT_ISCD=code, FID_INPUT_DATE_1=day, FID_INPUT_ISCD_1=market,
                        FID_INPUT_DATE_2=day, FID_INPUT_ISCD_2=code)
            flow_at = clock().astimezone(KST)
            with closing(sqlite3.connect(db_path, timeout=5)) as conn:
                prev = conn.execute("SELECT trading_value_kis_raw,collected_at_kst "
                                    "FROM market_index_daily WHERE index_code=? AND trade_date=?",
                                    (code, day)).fetchone()
            if prev:
                turnover, turnover_at = prev
            else:
                t = request("inquire-daily-indexchartprice", "FHKUP03500100", FID_COND_MRKT_DIV_CODE="U",
                            FID_INPUT_ISCD=code, FID_INPUT_DATE_1=day, FID_INPUT_DATE_2=day,
                            FID_PERIOD_DIV_CODE="D")
                vals = [raw_int(r.get("acml_tr_pbmn")) for r in t.get("output2") or []
                        if r.get("stck_bsop_date") == day]
                turnover, turnover_at = (vals[0] if len(vals) == 1 else None), iso(clock().astimezone(KST))
            turnover_basis = day if turnover is not None and turnover >= 0 else None
            if turnover_basis is None:
                turnover = None
        values = flow_values(f, day, daily=phase != "intraday")
        if any(v is not None for v in (*values, turnover)):
            rows.append((day, slot, phase, code, *values, turnover, ftr, ttr, iso(flow_at),
                         iso(turnover_at) if phase == "intraday" else turnover_at, turnover_basis))

    with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS market_cash_flow (
            trade_date TEXT NOT NULL, slot TEXT NOT NULL, phase TEXT NOT NULL, market_code TEXT NOT NULL,
            individual_kis_raw INTEGER, foreign_kis_raw INTEGER, institution_kis_raw INTEGER,
            turnover_kis_raw INTEGER, flow_source TEXT NOT NULL, turnover_source TEXT NOT NULL,
            flow_observed_at_kst TEXT, turnover_observed_at_kst TEXT, turnover_basis TEXT,
            PRIMARY KEY(trade_date,slot,phase,market_code)
        )""")
        conn.executemany("""
            INSERT INTO market_cash_flow VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(trade_date,slot,phase,market_code) DO UPDATE SET
                individual_kis_raw=excluded.individual_kis_raw,
                foreign_kis_raw=excluded.foreign_kis_raw,
                institution_kis_raw=excluded.institution_kis_raw,
                flow_observed_at_kst=excluded.flow_observed_at_kst,
                turnover_kis_raw=coalesce(excluded.turnover_kis_raw,market_cash_flow.turnover_kis_raw),
                turnover_observed_at_kst=CASE WHEN excluded.turnover_kis_raw IS NOT NULL
                    THEN excluded.turnover_observed_at_kst ELSE market_cash_flow.turnover_observed_at_kst END,
                turnover_basis=coalesce(excluded.turnover_basis,market_cash_flow.turnover_basis)
            WHERE market_cash_flow.phase='daily_reported'
              AND excluded.individual_kis_raw IS NOT NULL
              AND excluded.foreign_kis_raw IS NOT NULL
              AND excluded.institution_kis_raw IS NOT NULL
              AND (market_cash_flow.individual_kis_raw IS NULL OR market_cash_flow.foreign_kis_raw IS NULL
                   OR market_cash_flow.institution_kis_raw IS NULL
                   OR (market_cash_flow.turnover_kis_raw IS NULL AND excluded.turnover_kis_raw IS NOT NULL))
        """, rows)
    return {"date": day, "slot": slot, "phase": phase, "markets": len(rows),
            "complete": sum(all(v is not None for v in row[4:8]) for row in rows)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--daily-date", required=True)
    args = parser.parse_args()
    print("[Market Cash Flow]", collect(args.db, daily_date=args.daily_date))
