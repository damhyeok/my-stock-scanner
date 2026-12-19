"""Small, comparable sector samples for regular close and KRX evening rounds."""
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from statistics import median


def numeric(x):
    return type(x) in (int, float) and math.isfinite(x)


def _candidate_reference(row):
    price, sign = row.get("close"), str(row.get("prdy_vrss_sign", ""))
    try:
        move = abs(int(str(row.get("prdy_vrss"))))
    except (ValueError, TypeError):
        return None
    if not numeric(price) or price <= 0:
        return None
    if sign in {"1", "2"}:
        return price - move
    if sign in {"4", "5"}:
        return price + move
    return price if sign == "3" and move == 0 else None


def read_regular_observations(db_path, day):
    """Only exact KRX regular closes; don't reuse the candidate quote's return."""
    if not db_path.is_file():
        return [], False
    try:
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("""SELECT ticker,name,sector,fluctuation_rate
                FROM daily_stocks WHERE date=? AND session='정규장(16:00)'
                AND category='VOLUME_TOP_60' AND data_source='KIS_KRX_CLOSE_PRE1540'
                ORDER BY trading_value DESC,ticker LIMIT 61""", (day,)).fetchall()
            status = db.execute("SELECT status FROM krx_close_rank_status WHERE trade_date=?", (day,)).fetchone()
            if status and status[0] == "complete" and len({r[0] for r in rows}) == len(rows) == 60:
                return [dict(ticker=t, name=n, sector=s, change=p) for t,n,s,p in rows if numeric(p)], True
            pending = db.execute("SELECT payload FROM krx_close_pending WHERE trade_date=?", (day,)).fetchone()
            if not pending:
                return [], False
            sectors = dict(db.execute("SELECT ticker,sector FROM daily_stocks WHERE date=? AND sector<>'' "
                                      "ORDER BY collected_at_kst", (day,)))
        data = json.loads(pending[0])
        quotes = {r["ticker"]: r for r in data["candidates"]}
        ranked = sorted(((t, x) for t, x in data["snapshots"].items() if isinstance(x, dict)
                         and numeric(x.get("trading_value"))), key=lambda p: (-p[1]["trading_value"], p[0]))[:60]
        observations = []
        for ticker, row in ranked:
            quote = quotes.get(ticker, {})
            reference = _candidate_reference(quote)
            price = row.get("close")
            if numeric(price) and price > 0 and numeric(reference) and reference > 0 and quote.get("name"):
                observations.append(dict(ticker=ticker, name=quote["name"], sector=sectors.get(ticker, "기타"),
                                         change=100 * (price / reference - 1)))
        return observations, False
    except (sqlite3.Error, ValueError, TypeError, KeyError, OSError):
        return [], False


def group_leaders(observations, *, verified, allowed, late_by_ticker=None, evening=False, eligible_evening=()):
    """Median and a strict majority rising, with at least two observations."""
    groups, found = defaultdict(list), set()
    for r in observations:
        sector = (r.get("sector") or "").strip()
        ticker = r.get("ticker")
        if (not ticker or ticker in found or not r.get("name") or not numeric(r.get("change"))
                or sector in {"", "기타", "미분류"}):
            continue
        found.add(ticker)
        groups[sector].append(r)
    sectors = []
    for name, rows in groups.items():
        middle = median(r["change"] for r in rows)
        up = sum(r["change"] > 0 for r in rows)
        if len(rows) < 2 or middle <= 0 or up * 2 <= len(rows):
            continue
        reps = []
        for r in sorted((r for r in rows if r["change"] > 0), key=lambda r: (-r["change"], r["ticker"]))[:2]:
            late = (late_by_ticker or {}).get(r["ticker"]) or {}
            rs, close_location = late.get("relative_strength_pp"), late.get("close_location_pct")
            support = late.get("support_status")
            technical = (numeric(rs) and rs > 0 and numeric(close_location) and close_location >= 65
                         and support in {"held", "reclaimed"} and "close_mismatch" not in (late.get("flags") or []))
            if evening:
                technical = r["ticker"] in eligible_evening
            if not verified:
                reason = "보류 · 정규장 TOP60 미확정"
            elif not allowed:
                reason = "보류 · 정규장 진입 판단이 열리지 않음"
            elif not technical:
                reason = "보류 · 장 후반 상대강도·지지 확인이 충분하지 않음"
            elif evening:
                reason = "재검토 · 정규장 지지 확인 후 저녁에도 종가 위. 최신 체결 확인 필요"
            else:
                reason = f"검토 · 장 후반 지수 대비 {rs:+.2f}%p, 지지 {'유지' if support == 'held' else '회복'}"
            reps.append({**r, "reason": reason})
        sectors.append({"name": name, "count": len(rows), "up": up, "median": middle, "representatives": reps})
    return sorted(sectors, key=lambda r: (-r["median"], -r["count"], r["name"]))[:3]
