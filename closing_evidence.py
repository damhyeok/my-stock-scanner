"""Collect closing bars without requiring the entire turnover rank to certify."""
from contextlib import closing
import json
import sqlite3

SESSION = "정규장(16:00)"
VERIFIED = "KIS_KRX_CLOSE_PRE1540"


def kis_rank_universe(db, day):
    """Keep KIS membership and order even when an individual close is absent."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_stocks'").fetchone():
        return []
    cols = {r[1] for r in db.execute("PRAGMA table_info(daily_stocks)")}
    if not {"data_source","category","date","session","ticker","name","sector","trading_value","collected_at_kst"} <= cols:
        return []
    rows = db.execute("""SELECT ticker,name,sector,trading_value,collected_at_kst FROM daily_stocks
        WHERE date=? AND session=? AND category='VOLUME_TOP_60' AND data_source='KIS_KRX_RANK'
        ORDER BY trading_value DESC,ticker LIMIT 61""", (day,SESSION)).fetchall()
    if len(rows) != 60 or len({r[0] for r in rows}) != 60 or not all(r[3] and r[3]>0 for r in rows):
        return []
    snapshots = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='krx_close_pending'").fetchone():
        item = db.execute("SELECT payload FROM krx_close_pending WHERE trade_date=?", (day,)).fetchone()
        if item:
            frozen = json.loads(item[0])
            if frozen.get("basis") == "KIS_KRX_RANK" and {r["ticker"] for r in frozen.get("candidates", [])} == {r[0] for r in rows}:
                snapshots = frozen.get("snapshots", {})
    result = []
    for ticker,name,sector,value,stamp in rows:
        snap = snapshots.get(ticker) or {}
        result.append(dict(ticker=ticker,name=name,sector=sector,trading_value=value,collected_at_kst=stamp,
                           close=snap.get("close"), regular_value=snap.get("trading_value")))
    return result


def verified_universe(db, day):
    """Exact KRX snapshots only; an incomplete universe is not a ranking."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='krx_close_rank_status'").fetchone():
        return [], False
    status = db.execute("SELECT status FROM krx_close_rank_status WHERE trade_date=?", (day,)).fetchone()
    if not status:
        return [], False
    if status[0] == "complete":
        ranked = kis_rank_universe(db, day)
        if ranked:
            return [dict(r, trading_value=r["regular_value"], data_source=VERIFIED)
                    for r in ranked if r["close"] and r["regular_value"]], False
        rows = db.execute("SELECT ticker,name,close,trading_value,sector FROM daily_stocks "
                          "WHERE date=? AND session=? AND category='VOLUME_TOP_60' AND data_source=? "
                          "ORDER BY trading_value DESC,ticker LIMIT 61", (day, SESSION, VERIFIED)).fetchall()
        if len(rows) != 60 or len({row[0] for row in rows}) != 60:
            return [], False
        return [dict(ticker=t, name=n, close=p, trading_value=v, sector=s, data_source=VERIFIED)
                for t, n, p, v, s in rows], True
    if status[0] != "incomplete" or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='krx_close_pending'"
    ).fetchone():
        return [], False
    source = db.execute("SELECT payload FROM krx_close_pending WHERE trade_date=?", (day,)).fetchone()
    if not source:
        return [], False
    frozen = json.loads(source[0])
    named = {row["ticker"]: row.get("name") for row in frozen["candidates"]}
    sectors = {ticker: sector for ticker, sector in db.execute(
        "SELECT ticker,sector FROM daily_stocks WHERE date=? AND sector<>'' ORDER BY collected_at_kst", (day,))}
    rows = [dict(ticker=t, name=named[t], close=q["close"], trading_value=q["trading_value"],
                 sector=sectors.get(t, "기타"), data_source=VERIFIED)
            for t, q in frozen["snapshots"].items() if t in named and q is not None]
    return sorted(rows, key=lambda row: (-row["trading_value"], row["ticker"]))[:60], False


def collect(crawler):
    import pandas as pd
    from intraday_relative_strength import IntradayRelativeStrengthScanner
    from late_session_features import run as build_late_features

    day = crawler.target_date
    with closing(sqlite3.connect(crawler.db_path)) as db:
        rows, complete = verified_universe(db, day)
    if not rows:
        return {"status": "no_verified_candidates", "rows": [], "rank_complete": complete}
    bars = IntradayRelativeStrengthScanner(crawler).run(
        trade_date=day, session=SESSION, collection_universe=pd.DataFrame(rows))
    features = build_late_features(crawler.db_path, day, save=True,
                                   verified_candidates=None if complete else rows)
    retry_tickers = {
        row["ticker"] for row in features.get("rows") or []
        if isinstance(row, dict) and ({"missing_1530_bar", "insufficient_support_bars"} & set(row.get("flags") or []))
    }
    if retry_tickers:
        retry_rows = [row for row in rows if row["ticker"] in retry_tickers][:20]
        if retry_rows:
            IntradayRelativeStrengthScanner(crawler).run(
                trade_date=day, session=SESSION, collection_universe=pd.DataFrame(retry_rows))
            features = build_late_features(crawler.db_path, day, save=True,
                                           verified_candidates=None if complete else rows)
    print(f"[Close Evidence] rank_complete={complete} bars={bars} retried={len(retry_tickers)} metrics={features.get('counts')}", flush=True)
    return features
