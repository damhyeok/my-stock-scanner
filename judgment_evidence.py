"""Versioned, point-in-time evidence kept apart from the eventual opening result."""
import math
import re
import sqlite3
from datetime import date, datetime, timedelta
from statistics import median

VERSION = "close-criteria-v1"
INDEX_NAMES = {"0001": "코스피", "1001": "코스닥"}
LABELS = ("해외 환경", "국내 지수 당일 힘", "주도 섹터", "최근 5거래일 흐름",
          "최근 20거래일 지수 박스권", "외인·기관·개인 수급")
IMPORTANT = re.compile(r"FOMC|CPI|PCE|GDP|고용|기준금리|소비자물가|실적|통화정책", re.I)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def kst(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() == timedelta(hours=9) else None
    except (TypeError, ValueError):
        return None


def rows(db, query, args=()):
    try:
        return db.execute(query, args).fetchall()
    except sqlite3.Error:
        return []


def frozen_events(packet, cutoff, next_day, calendar=None):
    before_open = datetime.combine(next_day, datetime.min.time(), cutoff.tzinfo) + timedelta(hours=9)
    found = {}
    for e in packet.get("events") or []:
        if not isinstance(e, dict):
            continue
        stamp = kst(e.get("scheduled_at_kst"))
        if stamp and cutoff <= stamp < before_open and e.get("title"):
            found[(stamp, e["title"])] = "종가 자료"
    for source in (calendar or {}).values():
        if not isinstance(source, dict):
            continue
        observed = kst(source.get("fetched"))
        if not observed or not timedelta(0) <= cutoff - observed <= timedelta(days=3):
            continue
        for row in source.get("events", []):
            if not isinstance(row, list) or len(row) < 7 or not row[1] or not row[3] or "이전 공지" in row[5]:
                continue
            stamp = kst(f"{row[0]}T{row[1]}:00+09:00")
            if stamp and cutoff <= stamp < before_open:
                found.setdefault((stamp, row[3]), "공식 캘린더")
    return [{"title": title[:120], "at": stamp.isoformat(timespec="minutes"), "source": found[(stamp, title)],
             "risk": bool(IMPORTANT.search(title))} for stamp, title in sorted(found, key=lambda key: (not bool(IMPORTANT.search(key[1])), *key))[:4]]


def take_evidence(db, packet, index, next_day, *, nq=None, calendar=None):
    current = date.fromisoformat(packet["date"])
    cutoff = kst(packet.get("captured_at_kst"))
    if not cutoff or cutoff.date() != current:
        return None
    day = current.strftime("%Y%m%d")
    stamp = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    prior5, boxes = {}, {}
    for code, data in index.items():
        close = data.get("close")
        series = rows(db, """SELECT trade_date,high,low,close FROM market_index_daily
            WHERE index_code=? AND trade_date<? AND collected_at_kst IS NOT NULL
            AND replace(substr(collected_at_kst,1,19),'T',' ')<=?
            ORDER BY trade_date DESC LIMIT 20""", (code, day, stamp))
        if not number(close) or close <= 0:
            continue
        if len(series) >= 5 and number(series[4][3]) and series[4][3] > 0:
            prior5[code] = dict(from_date=series[4][0], change_pct=100*(close/series[4][3]-1))
        if len(series) == 20 and all(number(h) and number(l) and h>=l>0 for _,h,l,_ in series):
            high, low = max(r[1] for r in series), min(r[2] for r in series)
            if high > low:
                position = 100 * (close-low)/(high-low)
                boxes[code] = dict(low=low, high=high, position=position, from_date=series[-1][0],
                                   zone="상단 돌파" if position>100 else "하단 이탈" if position<0 else
                                        "상단" if position>=65 else "하단" if position<=35 else "중간")
    sectors = []
    frozen_stock_set = {s.get("ticker") for s in packet.get("stocks") or [] if isinstance(s,dict)}
    if packet.get("rank_complete") and len(frozen_stock_set) == 60:
        buckets = {}
        source = "KIS_KRX_RANK" if packet.get("rank_basis") == "KIS_KRX_RANK" else "KIS_KRX_CLOSE_PRE1540"
        members = rows(db, """SELECT ticker,sector,fluctuation_rate FROM daily_stocks WHERE date=?
            AND session='정규장(16:00)' AND category='VOLUME_TOP_60' AND data_source=?
            AND replace(substr(collected_at_kst,1,19),'T',' ')<=?""", (day, source, stamp))
        for ticker, sector, value in members:
            if ticker in frozen_stock_set and sector and sector not in {"기타", "미분류"} and number(value):
                buckets.setdefault(sector, {})[ticker] = value
        for sector, data in buckets.items():
            rates = list(data.values())
            ups = sum(x>0 for x in rates)
            if len(rates)>=2 and ups*2>len(rates) and median(rates)>0:
                sectors.append(dict(name=sector, median_pct=median(rates), rising=ups, total=len(rates)))
        sectors.sort(key=lambda s:(-s["median_pct"],-s["total"],s["name"]))
    markets = {}
    for r in packet.get("cash_flow") or []:
        if not isinstance(r,dict):
            continue
        code = {"KOSPI":"0001","KOSDAQ":"1001"}.get(r.get("market_code"),r.get("market_code"))
        observed = kst(r.get("flow_observed_at_kst"))
        if code in INDEX_NAMES and observed and observed.date()==cutoff.date() and observed<=cutoff:
            markets[code] = {k:r.get(k) for k in ("foreign","institution","individual","flow_observed_at_kst")}
    values = [
        nq,
        {k: {p:v.get(p) for p in ("close","late_pct","clv_pct")} for k,v in index.items()
         if any(number(v.get(p)) for p in ("close","late_pct","clv_pct"))},
        sectors[:3], prior5, boxes, markets,
    ]
    return {"version": VERSION, "as_of": cutoff.isoformat(timespec="seconds"),
            "criteria":[{"id":n,"label":label,"value":value,"status":"확인" if value else "미확인"}
                        for n,(label,value) in enumerate(zip(LABELS, values),1)],
            "event_risk":frozen_events(packet,cutoff,next_day,calendar),
            "event_status":packet.get("events_status") or "미확인"}
