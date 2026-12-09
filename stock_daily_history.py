"""Maintain the private 500B KRW stock universe and fill only missing daily bars."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from index_daily_history import KST
from model_data_collector import ModelDataCollector


MIN_CAP = 500_000_000_000
SOURCE = "KIS_ADJUSTED_DAILY_NO_ESTIMATES"
LOOKBACK = 180


def _day(value):
    return datetime.strptime(value, "%Y%m%d").date()


def _number(value):
    if value in ("", None):
        return None
    return int(value)


class KisStockDaily(ModelDataCollector):
    """Reuse the existing bounded universe search and shared KIS auth/retries."""

    def __init__(self, crawler):
        self.crawler = crawler

    def _get(self, path, tr_id, params):
        h = dict(tr_id=tr_id, appkey=self.crawler.kis_app_key,
                 appsecret=self.crawler.kis_app_secret, custtype="P")
        key = params.get("FID_INPUT_ISCD")
        payload, _ = self.crawler._retry_close_request(
            f"stock_daily={key} tr={tr_id}",
            lambda: self.crawler._close_kis_json(self.crawler.kis_base_url + path, h, params, timeout=8),
        )
        return payload

    def fetch_bars(self, ticker, start, end):
        cursor = _day(end)
        rows = {}
        for _ in range(8):
            payload = self._get(
                "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100",
                dict(FID_COND_MRKT_DIV_CODE="J", FID_INPUT_ISCD=ticker, FID_INPUT_DATE_1=start,
                     FID_INPUT_DATE_2=cursor.strftime("%Y%m%d"), FID_PERIOD_DIV_CODE="D",
                     FID_ORG_ADJ_PRC="0"),
            )
            data = payload.get("output2")
            if not isinstance(data, list):
                raise RuntimeError("KIS daily output missing")
            dated = [item for item in data if item.get("stck_bsop_date")]
            if not dated:
                break
            for item in dated:
                day = item["stck_bsop_date"]
                if _day(day) > cursor:
                    raise RuntimeError("KIS returned an out-of-range daily bar")
                if day < start:
                    continue
                o, h, l, c = (_number(item.get(f"stck_{key}"))
                              for key in ("oprc", "hgpr", "lwpr", "clpr"))
                v, amount = (_number(item.get(k)) for k in ("acml_vol", "acml_tr_pbmn"))
                if None in (o, h, l, c) or not (0 < l <= min(o, c) <= max(o, c) <= h):
                    if v == 0 and not any((o, h, l, c)):
                        continue
                    raise RuntimeError(f"KIS invalid adjusted OHLC on {day}")
                if (v is not None and v < 0) or (amount is not None and amount < 0):
                    raise RuntimeError("KIS returned negative daily volume or turnover")
                rows[day] = (o, h, l, c, v, amount)
            oldest = min(_day(item["stck_bsop_date"]) for item in dated)
            if oldest <= _day(start):
                break
            cursor = oldest - timedelta(days=1)
        else:
            raise RuntimeError("stock daily pagination limit exceeded")
        return rows


def required_dates(conn, day):
    start = (_day(day) - timedelta(days=LOOKBACK)).strftime("%Y%m%d")
    dates = [row[0] for row in conn.execute(
        "SELECT trade_date FROM market_index_daily WHERE index_code='0001' "
        "AND trade_date BETWEEN ? AND ? ORDER BY trade_date", (start, day))]
    if len(dates) < 100 or dates[-1] != day:
        raise RuntimeError(f"stock daily waits for confirmed KIS index history: {day}")
    return dates


def missing_dates(conn, ticker, days):
    covered = {r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM model_ohlcv_daily WHERE ticker=? AND date BETWEEN ? AND ? "
        "AND source IN ('KIS_DAILY_ITEM_CHARTPRICE', ?) AND close>0 "
        "AND open>0 AND high>0 AND low>0", (ticker, days[0], days[-1], SOURCE))}
    covered.update(r[0] for r in conn.execute(
        "SELECT trade_date FROM stock_daily_history WHERE ticker=? AND trade_date BETWEEN ? AND ?",
        (ticker, days[0], days[-1])))
    last = conn.execute("SELECT checked_through FROM stock_daily_history_progress WHERE ticker=?",
                        (ticker,)).fetchone()
    checked = last[0] if last else ""
    # A prior successful query can return no bar before listing or on suspension.
    # Always allow a same-day retry if the most recent session is missing.
    return [day for day in days if day not in covered and (day > checked or day == days[-1])]


def read_adjusted_history(db_path, ticker, start, end):
    """Read one chart row per date without copying legacy model data."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("""
            WITH available AS (
                SELECT trade_date,open,high,low,close,volume,trading_value,source,
                       0 AS priority,collected_at_kst FROM stock_daily_history
                 WHERE ticker=? AND trade_date BETWEEN ? AND ?
                UNION ALL
                SELECT date,open,high,low,close,volume,trading_value,source,
                       1,collected_at_kst FROM model_ohlcv_daily
                 WHERE ticker=? AND date BETWEEN ? AND ?
                   AND source='KIS_DAILY_ITEM_CHARTPRICE'
                   AND close>0 AND open>0 AND high>0 AND low>0
            ), ranked AS (
                SELECT *,ROW_NUMBER() OVER (PARTITION BY trade_date
                           ORDER BY priority,collected_at_kst DESC) AS n FROM available
            )
            SELECT trade_date,open,high,low,close,volume,trading_value,source,collected_at_kst
              FROM ranked WHERE n=1 ORDER BY trade_date
        """, (ticker, start, end, ticker, start, end))]


def get_universe(conn, api, day, stamp):
    query = ("SELECT ticker,name FROM stock_daily_membership WHERE trade_date=? "
             "ORDER BY market_cap DESC,ticker")
    existing = conn.execute(query, (day,)).fetchall()
    if existing:
        return existing
    universe = api.fetch_market_cap_universe(min_market_cap=MIN_CAP)
    if len({x["ticker"] for x in universe}) < 250:
        raise RuntimeError("KIS 500B candidate universe unexpectedly small; no snapshot saved")
    with conn:
        conn.executemany(
            "INSERT INTO stock_daily_membership "
            "(trade_date,ticker,name,market_cap,current_price,listed_shares,source,collected_at_kst) "
            "VALUES(?,?,?,?,?,?,?,?)",
            [(day, r["ticker"], r["name"], r["market_cap"], r["current_price"],
              r["listed_shares"], "KIS_AFTER_CLOSE_MARKET_CAP_RANK", stamp)
             for r in universe],
        )
    return [(r["ticker"], r["name"]) for r in universe]


def collect_from_db(db_path, api, day, stamp, *, max_fetches=None):
    summary = dict(date=day, universe=0, reused_tickers=0, fetches=0, inserted=0, no_bar=0, deferred=0, failed=[])
    with closing(sqlite3.connect(db_path, timeout=12)) as conn:
        dates = required_dates(conn, day)
        with conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS stock_daily_history_progress (
                    ticker TEXT PRIMARY KEY, checked_through TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stock_daily_membership (
                    trade_date TEXT NOT NULL, ticker TEXT NOT NULL, name TEXT NOT NULL,
                    market_cap INTEGER NOT NULL, current_price INTEGER NOT NULL,
                    listed_shares INTEGER NOT NULL, source TEXT NOT NULL, collected_at_kst TEXT NOT NULL,
                    PRIMARY KEY(trade_date,ticker)
                );
                CREATE TABLE IF NOT EXISTS stock_daily_history (
                    ticker TEXT NOT NULL, trade_date TEXT NOT NULL,
                    open INTEGER NOT NULL, high INTEGER NOT NULL, low INTEGER NOT NULL, close INTEGER NOT NULL,
                    volume INTEGER, trading_value INTEGER, source TEXT NOT NULL, collected_at_kst TEXT NOT NULL,
                    PRIMARY KEY(ticker,trade_date)
                );
            """)
        universe = get_universe(conn, api, day, stamp)
        summary["universe"] = len(universe)
        for ticker, _name in universe:
            gaps = missing_dates(conn, ticker, dates)
            if not gaps:
                summary["reused_tickers"] += 1
                continue
            if max_fetches is not None and summary["fetches"] >= max_fetches:
                summary["deferred"] += 1
                continue
            summary["fetches"] += 1
            if summary["fetches"] % 25 == 0:
                print(f"[Stock Daily 500B] {day} fetched={summary['fetches']} inserted={summary['inserted']}",
                      flush=True)
            try:
                bars = api.fetch_bars(ticker, gaps[0], gaps[-1])
                if day not in bars and day in gaps:
                    summary["no_bar"] += 1
                save = [(ticker, d, *bars[d], SOURCE, stamp)
                        for d in gaps if d in bars]
                with conn:
                    before = conn.total_changes
                    conn.executemany(
                        "INSERT INTO stock_daily_history "
                        "(ticker,trade_date,open,high,low,close,volume,trading_value,source,collected_at_kst) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(ticker,trade_date) DO NOTHING", save)
                    summary["inserted"] += conn.total_changes - before
                    if bars:
                        # Do not mark a blank response as checked coverage.
                        conn.execute("INSERT INTO stock_daily_history_progress VALUES (?,?) "
                                     "ON CONFLICT(ticker) DO UPDATE SET checked_through="
                                     "max(checked_through, excluded.checked_through)", (ticker, max(bars)))
            except (RuntimeError, ValueError, KeyError) as error:
                summary["failed"].append((ticker, type(error).__name__, str(error)))
                if len(summary["failed"]) >= 8:
                    summary["deferred"] += len(universe) - sum(
                        summary[k] for k in ("fetches", "reused_tickers", "deferred")
                    )
                    break
    return summary


def collect(db_path="stock_data.db", *, now=None, max_fetches=None):
    from crawler import StockCrawler
    now = (now or datetime.now(KST)).astimezone(KST)
    if now.weekday() >= 5 or now.hour < 16:
        return {"status": "skipped_outside_after_close", "at": now.isoformat(timespec="seconds")}
    crawler = StockCrawler(db_path=":memory:")
    return collect_from_db(db_path, KisStockDaily(crawler), now.strftime("%Y%m%d"),
                           now.isoformat(timespec="seconds"), max_fetches=max_fetches)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--max-fetches", type=int)
    args = parser.parse_args()
    print("[Stock Daily 500B]", json.dumps(collect(args.db, max_fetches=args.max_fetches), ensure_ascii=False))
