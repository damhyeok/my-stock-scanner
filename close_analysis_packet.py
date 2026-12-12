"""Private 16:00 KST close-analysis projection; no raw quote exports."""
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3

KST = timezone(timedelta(hours=9))
CLOSE_CRON = "0 7 * * 1-5"
SESSION = "정규장(16:00)"
TITLE = "주식 스캐너 - 종가베팅 분석 자료"
MARKER = "[SCANNER-PRIVATE-CLOSE-PACKET-V1]"
SYNC_ROOT = Path("/home/ubuntu/scanner-docs-sync")


def select(db, table, sql, args):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return [dict(row) for row in db.execute(sql, args)] if exists else []


def fields(row, names):
    return {key: row.get(key) for key in names.split()}


def by_key(rows, key, allowed):
    return {row[key]: fields(json.loads(row["payload"]), allowed) for row in rows}


def packet(db, day, run_id, now):
    iso_day = datetime.strptime(day, "%Y%m%d").date().isoformat()
    if now.utcoffset() != timedelta(hours=9) or now.date().isoformat() != iso_day or now.hour < 16:
        raise ValueError("Not a current-day KST close capture")
    db.row_factory = sqlite3.Row
    def pick(table, cols, where, args):
        return select(db, table, f"SELECT {cols} FROM {table} WHERE {where}", args)
    rank = pick("krx_close_rank_status", "status,checked_at_kst",
                "trade_date=?", (day,))
    top = pick("daily_stocks", "ticker,name,sector",
               "date=? AND session=? AND category='VOLUME_TOP_60' "
               "AND data_source='KIS_KRX_CLOSE_PRE1540' AND scheduled_cron=? "
               "ORDER BY trading_value DESC,ticker LIMIT 61", (day, SESSION, CLOSE_CRON))
    verified = bool(rank and rank[0]["status"] == "complete" and len({r["ticker"] for r in top}) == len(top) == 60)
    late = by_key(pick("late_session_features", "ticker,payload", "trade_date=? AND version='late_session_v1'", (day,)),
                  "ticker", "relative_strength_pp support_status close_location_pct drawdown_from_high_pct flags")
    cash_turn = by_key(pick("top60_turnover_features", "ticker,payload",
                           "trade_date=? AND session=? AND version='kis_cutoff_v1'", (day, SESSION)),
                       "ticker", "cutoff kis_reached_1500eok regular_only_reached_1500eok regular_scope prior_same_slot_samples kis_same_slot_multiple")
    stocks = [dict(row, late=late.get(row["ticker"]), turnover=cash_turn.get(row["ticker"]))
              for row in top] if verified else []
    index = by_key(pick("market_index_structure", "index_code,payload",
                       "trade_date=? AND version='daily_structure_v1'", (day,)),
                   "index_code", "as_of structure position support_zone resistance_zone upper_break_level lower_break_level")
    for item in index.values():
        for key in ("support_zone", "resistance_zone"):
            if item[key]:
                item[key] = fields(item[key], "low high")
    market = pick("market_betting_runs", "evaluated_at_kst,market_decision,quality_blocking,session_phase",
                  "target_trade_date=? AND run_id=?", (iso_day, run_id))
    if market:
        evaluated = datetime.fromisoformat(market[0]["evaluated_at_kst"])
        if evaluated.date() != now.date() or evaluated.utcoffset() != now.utcoffset() or evaluated.hour < 16 or evaluated > now:
            market = []
    flow = pick("market_cash_flow", "market_code,flow_observed_at_kst,individual_kis_raw,foreign_kis_raw,institution_kis_raw",
                "trade_date=? AND slot='16:00' AND phase='closing_preview' ORDER BY market_code", (day,))
    flow = [{key.removesuffix("_kis_raw"): ("순매수" if value > 0 else "순매도" if value < 0 else "0") if value is not None else None
             for key, value in row.items() if key.endswith("_kis_raw")} |
            fields(row, "market_code flow_observed_at_kst") for row in flow]
    context = pick("overnight_context", "payload", "trade_date=? AND version='overnight_context_v1' "
                   "AND observed_at_kst<=? ORDER BY observed_at_kst DESC LIMIT 1", (day, now.isoformat(timespec="seconds")))
    ctx = json.loads(context[0]["payload"]) if context else {}
    news = ctx.get("news", {})
    events = ctx.get("events", {})
    counts = Counter(row["sector"] for row in stocks if row["sector"] and row["sector"] != "기타")
    return dict(date=iso_day, captured_at_kst=now.isoformat(timespec="seconds"), rank_complete=verified,
                market=market[0] if market else None, index=index, cash_flow=flow, stocks=stocks,
                sectors=sorted(counts.items(), key=lambda v: (-v[1], v[0]))[:8],
                context_at_kst=ctx.get("observed_at_kst"), news_status=news.get("status"),
                news=[fields(item, "ticker name headline_claim first_seen published_at assessment headline_impact_points media_count")
                      | {"source_url": next((s["link"] for s in item.get("source_links", [])
                                              if str(s.get("link", "")).startswith("https://")), None)}
                      for item in news.get("items", [])[:12]],
                events_status=events.get("status"),
                events=[fields(item, "title scheduled_at_kst source_url") for item in events.get("overnight", [])[:12]])


def render(data):
    def fmt(value):
        if value is None:
            return "미확인"
        if isinstance(value, bool):
            return "예" if value else "아니오"
        return " ".join(str(value).split())
    def compact(item):
        return " / ".join(f"{key}: {fmt(value)}" for key, value in item.items())
    lines = [TITLE, MARKER, "거래일: " + data["date"], "회차: 16:00 KST (KRX 정규장)",
             "자료 생성: " + data["captured_at_kst"],
             "Top60 검증: " + ("완료" if data["rank_complete"] else "미완료 — 종목 판정 보류"),
             "시장 판정: " + (compact(data["market"]) if data["market"] else "미확인"),
             "", "지수 구조 (일봉)"]
    lines.extend(f"{key}: {compact(value)}" for key, value in data["index"].items())
    if not data["index"]:
        lines.append("미확인")
    lines.extend(["", "시장 수급 방향 (16시 잠정값)"])
    lines.extend([compact(row) for row in data["cash_flow"]] or ["미확인"])
    lines.extend(["베이시스·프로그램·국내선물: 이 문서에서 미확인",
                  "US Tech 100 Cash: 분석 요청 시 별도 확인",
                  "", "업종 분포 (확정 Top60 내 종목 수)"])
    lines.append(", ".join(f"{name} {count}" for name, count in data["sectors"]) or "미확인")
    lines.extend(["", "종목별 마감 지표 (거래대금 순서)", "상대강도 단위: %p. 종가 위치·고점 대비 밀림 단위: %."])
    for n, stock in enumerate(data["stocks"], 1):
        lines.append(f'{n}. {fmt(stock["name"])} ({stock["ticker"]}), {fmt(stock["sector"])}')
        lines.append("장 후반: " + (compact(stock["late"]) if stock["late"] else "미확인"))
        lines.append("거래대금: " + (compact(stock["turnover"]) if stock["turnover"] else "미확인"))
    if not data["stocks"]:
        lines.append("확정 순위 미확인")
    lines.extend(["", "뉴스 (제목 기반 미검증, 참고용)", fmt(data["context_at_kst"]), fmt(data["news_status"])])
    lines.extend(compact(item) for item in data["news"])
    lines.extend(["", "다음 거래일 시가 전 주요 일정 (선정 출처만)", fmt(data["events_status"])])
    lines.extend(compact(item) for item in data["events"])
    return "\n".join(lines)


def store(db_path, day, run_id, *, now=None, private_path=None):
    now = now or datetime.now(KST)
    source = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=5)) as db:
        db.execute("BEGIN")
        data = packet(db, day, run_id, now)
    private_path = private_path or SYNC_ROOT / "close-analysis.sqlite3"
    fd = os.open(private_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    with closing(sqlite3.connect(private_path, timeout=5)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS private_close_analysis_packets (
            trade_date TEXT PRIMARY KEY, captured_at_kst TEXT NOT NULL, payload TEXT NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO private_close_analysis_packets VALUES (?,?,?)",
                   (data["date"], data["captured_at_kst"], json.dumps(data, ensure_ascii=False, allow_nan=False)))
        current = db.execute("SELECT payload FROM private_close_analysis_packets WHERE trade_date=?",
                             (data["date"],)).fetchone()[0]
    return json.loads(current)


def sync(session, document_id, data, *, commit):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", document_id):
        raise ValueError("Invalid private document ID")
    url = "https://docs.googleapis.com/v1/documents/" + document_id
    read = session.get(url, timeout=10, allow_redirects=False)
    read.raise_for_status()
    doc = read.json()
    content = doc.get("body", {}).get("content", [])
    if (doc.get("documentId") != document_id or doc.get("title") != TITLE or not doc.get("revisionId")
            or not content or any("paragraph" not in e and "sectionBreak" not in e for e in content)):
        raise ValueError("Unexpected private document")
    old = "".join(r.get("textRun", {}).get("content", "") for e in content
                  for r in e.get("paragraph", {}).get("elements", [])).rstrip("\n")
    if old.splitlines()[:2] != [TITLE, MARKER]:
        raise ValueError("Document is not managed by close-packet sync")
    old_day = re.search(r"(?m)^거래일: (\d{4}-\d{2}-\d{2})$", old)
    if old_day and date.fromisoformat(old_day[1]) > date.fromisoformat(data["date"]):
        return "older_skipped"
    new = render(data)
    if new == old:
        return "unchanged"
    if not commit:
        return "would_update"
    response = session.post(url + ":batchUpdate", timeout=10, allow_redirects=False, json={
        "writeControl": {"requiredRevisionId": doc["revisionId"]},
        "requests": [{"deleteContentRange": {"range": {"startIndex": 1, "endIndex": content[-1]["endIndex"] - 1}}},
                     {"insertText": {"location": {"index": 1}, "text": new}}],
    })
    response.raise_for_status()
    return "updated"


def publish(data, *, commit=True):
    pointer = SYNC_ROOT / "close-document-id"
    if not pointer.is_file():
        return "private_document_not_configured"
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    auth = service_account.Credentials.from_service_account_file(
        str(SYNC_ROOT / "credentials.json"), scopes=["https://www.googleapis.com/auth/documents"])
    with AuthorizedSession(auth, refresh_timeout=10, max_refresh_attempts=1) as session:
        return sync(session, pointer.read_text(encoding="ascii").strip(), data, commit=commit)


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--date", type=date.fromisoformat, required=True)
    cli.add_argument("--commit", action="store_true")
    args = cli.parse_args()
    path = (SYNC_ROOT / "close-analysis.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(path, uri=True)) as db:
        row = db.execute("SELECT payload FROM private_close_analysis_packets WHERE trade_date=?",
                         (args.date.isoformat(),)).fetchone()
    if row is None:
        raise SystemExit("No saved close packet")
    print(publish(json.loads(row[0]), commit=args.commit))
