"""Private, time-stamped news evidence and a sourced overnight event watchlist."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from market_calendar import KST, is_krx_closed
from news_discovery import build_candidates

VERSION = "overnight_context_v1"
WATCHLIST = Path(__file__).resolve().parent / "config" / "overnight_event_watchlist.json"
SOURCE_HOSTS = {"www.bls.gov", "www.bea.gov", "www.federalreserve.gov", "investors.micron.com"}


def next_open(day):
    cursor = day + timedelta(days=1)
    while cursor.year == 2026:
        if not is_krx_closed(cursor):
            return datetime.combine(cursor, time(9), tzinfo=KST)
        cursor += timedelta(days=1)
    return None  # Do not infer an opening time outside the verified KRX calendar.


def scheduled_events(config, start, end):
    checked = date.fromisoformat(config["checked_on_kst"])
    review = date.fromisoformat(config["review_by_kst"])
    if start.date() < checked:
        return {"status": "no_calendar_as_of", "overnight": []}
    if not end or end.date() > review or start.date() > review:
        return {"status": "outside_reviewed_window", "overnight": []}
    if end <= start:
        return {"status": "window_elapsed", "overnight": []}
    items, coming = [], []
    for item in config["events"]:
        link = urlsplit(item["source_url"])
        when = datetime.fromisoformat(item["scheduled_at"])
        if link.scheme != "https" or link.hostname not in SOURCE_HOSTS or when.tzinfo is None:
            raise ValueError("watchlist needs an official HTTPS source and timezone")
        when = when.astimezone(KST)
        item = dict(item, scheduled_at_kst=when.isoformat(timespec="minutes"))
        if start <= when < end:
            items.append(item)
        elif end <= when <= min(start + timedelta(days=7), datetime.combine(review, time.max, tzinfo=KST)):
            coming.append(item)
    return {"status": "selected_sources_only", "coverage": config["coverage"],
            "checked_on_kst": str(checked), "review_by_kst": str(review),
            "overnight": sorted(items, key=lambda item: item["scheduled_at_kst"]),
            "next_7_days_outside_window": sorted(coming, key=lambda item: item["scheduled_at_kst"])}


def news_window(conn, trade_date, observed_at):
    # Use actual KOSPI sessions; include weekends after the preceding close.
    dates = [r[0] for r in conn.execute(
        "SELECT trade_date FROM market_index_daily WHERE index_code='0001' "
        "AND trade_date<=? ORDER BY trade_date DESC LIMIT 6", (trade_date,))]
    if len(dates) < 6 or dates[0] != trade_date:
        return {"status": "insufficient_trading_calendar", "items": []}
    floor = datetime.strptime(dates[-1], "%Y%m%d").strftime("%Y-%m-%d") + " 15:30:00"
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='news_discovery_articles'").fetchone():
        return {"status": "news_source_missing", "items": []}
    articles = [dict(r) for r in conn.execute(
        "SELECT * FROM news_discovery_articles WHERE published_at>=? "
        "AND published_at<=? AND first_seen<=? "
        "AND first_seen IS NOT NULL AND first_seen<>'' ORDER BY published_at DESC LIMIT 2001",
        (floor, observed_at, observed_at))]
    candidates = build_candidates(articles[:2000], observed_at)
    items = []
    for event in candidates:
        if event["topic"] == "기타" and event["group"] != "악재·혼재 확인":
            continue
        sources = [{key: a[key] for key in ("link", "source", "published_at")}
                   for a in event["articles"] if str(a["link"]).startswith("https://")][:3]
        items.append(dict(
            ticker=event["ticker"], name=event["name"], headline_claim=event["title"],
            topic=event["topic"], assessment=event["group"], first_seen=event["first_seen"],
            published_at=event["published_at"], media_count=event["source_count"],
            possible_repeat_coverage=event["source_count"] > 1,
            headline_impact_points=event["content_score"], verification="headline_only",
            source_links=sources,
        ))
    return {"status": "bounded_source" if articles else "no_observed_articles",
            "trading_dates": list(reversed(dates[:5])), "window_start_kst": floor,
            "source_articles": len(articles), "scan_truncated": len(articles) > 2000,
            "candidate_count": len(items), "items": items[:30]}


def run(db_path="stock_data.db", *, trade_date, observed_at=None, save=False, watchlist=WATCHLIST):
    day = datetime.strptime(trade_date, "%Y%m%d").date()
    now = datetime.now(KST)
    observed = observed_at or now
    if observed.tzinfo is None:
        raise ValueError("observed_at needs an explicit timezone")
    observed = observed.astimezone(KST)
    if day > observed.date() or observed > now + timedelta(seconds=2):
        raise ValueError("no future trading day or evidence timestamp")
    if save and (observed_at is not None or observed.date() != day or observed.hour < 16):
        raise ValueError("save only a current-day closing context; historical runs are diagnostics")
    stamp = observed.strftime("%Y-%m-%d %H:%M:%S")
    end = next_open(day)
    start = max(observed, datetime.combine(day, time(16), tzinfo=KST))
    config = json.loads(Path(watchlist).read_text(encoding="utf-8"))
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        result = dict(date=trade_date, version=VERSION, observed_at_kst=observed.isoformat(timespec="seconds"),
                      next_open_kst=end.isoformat(timespec="minutes") if end else None,
                      risk_window_start_kst=start.isoformat(timespec="seconds"),
                      news=news_window(conn, trade_date, stamp),
                      events=scheduled_events(config, start, end))
        if save:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS overnight_context (
                    trade_date TEXT NOT NULL,version TEXT NOT NULL,observed_at_kst TEXT NOT NULL,
                    payload TEXT NOT NULL,PRIMARY KEY(trade_date,version,observed_at_kst))""")
                conn.execute("INSERT OR IGNORE INTO overnight_context VALUES(?,?,?,?)",
                             (trade_date, VERSION, result["observed_at_kst"],
                              json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--date", required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.db, trade_date=args.date), ensure_ascii=True))
