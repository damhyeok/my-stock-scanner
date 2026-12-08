"""Collect KIS-daily KOSPI/KOSDAQ history for private analysis."""

import argparse
import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone


KST = timezone(timedelta(hours=9))
INDEXES = {"0001": "KOSPI", "1001": "KOSDAQ"}
SOURCE = "KIS_FHKUP03500100"
FIELDS = ("bstp_nmix_oprc", "bstp_nmix_hgpr", "bstp_nmix_lwpr", "bstp_nmix_prpr")


def _date(value):
    return datetime.strptime(value, "%Y%m%d").date()


def _count(value):
    if value in (None, ""):
        return None
    parsed = int(value)
    if parsed < 0:
        raise ValueError("negative KIS volume or turnover")
    return parsed


def parse_bar(row):
    day = _date(row["stck_bsop_date"]).strftime("%Y%m%d")
    op, hi, lo, cl = (float(row[name]) for name in FIELDS)
    if not all(math.isfinite(x) and x > 0 for x in (op, hi, lo, cl)):
        raise ValueError("invalid index OHLC")
    if not (lo <= min(op, cl) <= max(op, cl) <= hi):
        raise ValueError("inconsistent index OHLC")
    return (day, op, hi, lo, cl, _count(row.get("acml_vol")), _count(row.get("acml_tr_pbmn")))


def fetch_history(fetch_page, code, start, end):
    cursor = end
    rows = {}
    for _ in range(16):
        raw = fetch_page(code, start, cursor)
        if not isinstance(raw, list):
            raise RuntimeError(f"{code}: missing KIS daily output")
        dates = []
        for item in raw:
            if not item.get("stck_bsop_date"):
                continue
            day = _date(item["stck_bsop_date"])
            if day > cursor:
                raise RuntimeError(f"{code}: KIS ignored requested end date {cursor}")
            dates.append(day)
            if day >= start:
                bar = parse_bar(item)
                rows[bar[0]] = bar
        if not dates or min(dates) <= start:
            return rows
        # Move the boundary even when the API only returns the latest page.
        cursor = min(dates) - timedelta(days=1)
        if cursor < start:
            return rows
    raise RuntimeError(f"{code}: index history pagination limit reached")


def write_history(db_path, fetch_page, start, end, *, collected_at, bootstrap=False):
    history = {code: fetch_history(fetch_page, code, start, end) for code in INDEXES}
    dates = set(history["0001"])
    if dates != set(history["1001"]) or not dates:
        raise RuntimeError("KOSPI and KOSDAQ coverage does not match")
    earliest, latest = _date(min(dates)), _date(max(dates))
    if end - latest > timedelta(days=7):
        raise RuntimeError("KIS returned stale index history")
    if bootstrap and (len(dates) < 220 or earliest - start > timedelta(days=7)):
        raise RuntimeError("KIS did not return a full year of index history")

    with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_index_daily (
                index_code TEXT NOT NULL, trade_date TEXT NOT NULL,
                index_name TEXT NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
                low REAL NOT NULL, close REAL NOT NULL, volume_kis_raw INTEGER,
                trading_value_kis_raw INTEGER, source TEXT NOT NULL,
                collected_at_kst TEXT NOT NULL,
                PRIMARY KEY(index_code, trade_date)
            )
        """)
        before = conn.total_changes
        conn.executemany("""
            INSERT INTO market_index_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(index_code, trade_date) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                volume_kis_raw=excluded.volume_kis_raw, trading_value_kis_raw=excluded.trading_value_kis_raw,
                source=excluded.source, collected_at_kst=excluded.collected_at_kst
            WHERE open IS NOT excluded.open OR high IS NOT excluded.high OR
                low IS NOT excluded.low OR close IS NOT excluded.close OR
                volume_kis_raw IS NOT excluded.volume_kis_raw OR
                trading_value_kis_raw IS NOT excluded.trading_value_kis_raw OR
                source IS NOT excluded.source
        """, ((code, bar[0], INDEXES[code], *bar[1:], SOURCE, collected_at.isoformat(timespec="seconds"))
              for code in INDEXES for bar in sorted(history[code].values())))
        changed = conn.total_changes - before
    return {"sessions": len(dates), "first": min(dates), "last": max(dates), "changed_rows": changed}


def collect(db_path, *, bootstrap=False, now=None):
    from crawler import StockCrawler

    now = (now or datetime.now(KST)).astimezone(KST)
    end = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
    if bootstrap:
        try:
            start = end.replace(year=end.year - 1)
        except ValueError:
            start = end.replace(year=end.year - 1, day=28)
    else:
        start = end - timedelta(days=14)
    # Reuse KIS authentication with an in-memory crawler; only our own table
    # is written below, after both markets pass validation.
    crawler = StockCrawler(db_path=":memory:")
    headers = {"appkey": crawler.kis_app_key, "appsecret": crawler.kis_app_secret,
               "custtype": "P", "tr_id": "FHKUP03500100"}
    url = crawler.kis_base_url + "/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice"

    def fetch_page(code, first, last):
        params = {
            "FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": code,
            "FID_INPUT_DATE_1": first.strftime("%Y%m%d"), "FID_INPUT_DATE_2": last.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": "D",
        }
        payload, _ = crawler._retry_close_request(
            f"index={code} end={last}", lambda: crawler._close_kis_json(url, headers, params, timeout=8),
        )
        return payload.get("output2")

    return write_history(db_path, fetch_page, start, end, collected_at=now, bootstrap=bootstrap)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--bootstrap", action="store_true")
    args = parser.parse_args()
    print("[Index Daily]", collect(args.db, bootstrap=args.bootstrap))
