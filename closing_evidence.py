"""Collect closing bars without requiring the entire turnover rank to certify."""
from contextlib import closing
import json
import sqlite3

SESSION = "정규장(16:00)"
VERIFIED = "KIS_KRX_CLOSE_PRE1540"


def verified_universe(db, day):
    """Exact KRX snapshots only; an incomplete universe is not a ranking."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='krx_close_rank_status'").fetchone():
        return [], False
    status = db.execute("SELECT status FROM krx_close_rank_status WHERE trade_date=?", (day,)).fetchone()
    if not status:
        return [], False
    if status[0] == "complete":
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
    print(f"[Close Evidence] rank_complete={complete} bars={bars} metrics={features.get('counts')}", flush=True)
    return features
