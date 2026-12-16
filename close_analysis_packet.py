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


def flow_direction(value):
    if value is None:
        return None
    return "순매수" if value > 0 else "순매도" if value < 0 else "0"


def packet(db, day, run_id, now, *, slot="16:00", cron=CLOSE_CRON, session=SESSION):
    iso_day = datetime.strptime(day, "%Y%m%d").date().isoformat()
    close = slot == "16:00"
    if (not re.fullmatch(r"\d{2}:\d{2}", slot)
            or now.utcoffset() != timedelta(hours=9) or now.date().isoformat() != iso_day
            or now.strftime("%H:%M") < slot
            or session != (SESSION if close else f"장중({slot})")
            or (cron == CLOSE_CRON) != close):
        raise ValueError("Not a matching current-day KST analysis slot")
    db.row_factory = sqlite3.Row
    def pick(table, cols, where, args):
        return select(db, table, f"SELECT {cols} FROM {table} WHERE {where}", args)
    rank = pick("krx_close_rank_status", "status,checked_at_kst",
                "trade_date=?", (day,)) if close else []
    top = pick("daily_stocks", "ticker,name,sector,collected_at_kst",
               "date=? AND session=? AND category='VOLUME_TOP_60' "
               "AND data_source=? AND scheduled_cron=? AND collected_at_kst>=? AND collected_at_kst<=? "
               "ORDER BY trading_value DESC,ticker LIMIT 61",
               (day, session, "KIS_KRX_CLOSE_PRE1540" if close else "KIS", cron,
                iso_day + " " + slot + ":00", now.strftime("%Y-%m-%d %H:%M:%S")))
    verified = bool((not close or rank and rank[0]["status"] == "complete")
                    and len({r["ticker"] for r in top}) == len(top) == 60)
    late = by_key(pick("late_session_features", "ticker,payload", "trade_date=? AND version='late_session_v1'", (day,)),
                  "ticker", "relative_strength_pp support_status close_location_pct drawdown_from_high_pct flags") if close else {}
    relative = {r["ticker"]: fields(r, "cutoff_time excess_return matched_bars classification")
                for r in pick("intraday_relative_strength_snapshots",
                              "ticker,cutoff_time,excess_return,matched_bars,classification",
                              "trade_date=? AND session=? AND cutoff_time<=?", (day, session, slot))} if not close else {}
    cash_turn = by_key(pick("top60_turnover_features", "ticker,payload",
                           "trade_date=? AND session=? AND version='kis_cutoff_v1'", (day, session)),
                       "ticker", "cutoff kis_reached_1500eok regular_only_reached_1500eok regular_scope prior_same_slot_samples kis_same_slot_multiple")
    stocks = [dict(fields(row, "ticker name sector"), late=late.get(row["ticker"]),
                   relative=relative.get(row["ticker"]), turnover=cash_turn.get(row["ticker"]))
              for row in top] if verified else []
    if close and not verified and late:
        from closing_evidence import verified_universe
        candidates, complete = verified_universe(db, day)
        if not complete:
            stocks = [dict(fields(row, "ticker name sector"), late=late[row["ticker"]], turnover=None)
                      for row in candidates if row["ticker"] in late]
    index = by_key(pick("market_index_structure", "index_code,payload",
                       "trade_date=? AND version='daily_structure_v1'", (day,)),
                   "index_code", "as_of structure position support_zone resistance_zone upper_break_level lower_break_level") if close else {}
    for item in index.values():
        for key in ("support_zone", "resistance_zone"):
            if item[key]:
                item[key] = fields(item[key], "low high")
    market = pick("market_betting_runs", "evaluated_at_kst,market_decision,quality_blocking,session_phase",
                  "target_trade_date=? AND run_id=?", (iso_day, run_id))
    if market:
        evaluated = datetime.fromisoformat(market[0]["evaluated_at_kst"])
        if (evaluated.date() != now.date() or evaluated.utcoffset() != now.utcoffset()
                or evaluated.strftime("%H:%M") < slot or evaluated > now):
            market = []
    flow = pick("market_cash_flow", "market_code,flow_observed_at_kst,individual_kis_raw,foreign_kis_raw,institution_kis_raw",
                "trade_date=? AND slot=? AND phase=? ORDER BY market_code",
                (day, slot, "closing_preview" if close else "intraday"))
    flow = [dict(fields(row, "market_code flow_observed_at_kst"),
                 **{key: flow_direction(row[key + "_kis_raw"])
                    for key in ("individual", "foreign", "institution")}) for row in flow]
    context = pick("overnight_context", "payload", "trade_date=? AND version='overnight_context_v1' "
                   "AND observed_at_kst<=? ORDER BY observed_at_kst DESC LIMIT 1",
                   (day, now.isoformat(timespec="seconds"))) if close else []
    ctx = json.loads(context[0]["payload"]) if context else {}
    news = ctx.get("news", {})
    events = ctx.get("events", {})
    counts = Counter(row["sector"] for row in stocks if verified and row["sector"] and row["sector"] != "기타")
    return dict(date=iso_day, slot=slot, captured_at_kst=now.isoformat(timespec="seconds"), rank_complete=verified,
                stock_observed_at_kst=top[0]["collected_at_kst"] if verified else None,
                market=market[0] if market else None, index=index, cash_flow=flow, stocks=stocks,
                sectors=sorted(counts.items(), key=lambda v: (-v[1], v[0]))[:8],
                context_at_kst=ctx.get("observed_at_kst"), news_status=news.get("status"),
                news=[dict(fields(item, "ticker name headline_claim first_seen published_at assessment headline_impact_points media_count"),
                                         source_url=next((s["link"] for s in item.get("source_links", [])
                                                          if str(s.get("link", "")).startswith("https://")), None))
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
    slot = data.get("slot", "16:00")
    close = slot == "16:00"
    lines = [TITLE, MARKER, "거래일: " + data["date"],
             f"회차: {slot} KST (" + ("정규장 마감" if close else "장중 예비·마감값 아님") + ")",
             ("원래 회차 처리 시각: " if data.get("reconstructed_at_kst") else "자료 생성: ") + data["captured_at_kst"],
             "종목 수집 시작(KST): " + fmt(data.get("stock_observed_at_kst")),
             ("Top60 마감 검증: " if close else "장중 Top60 수집: ")
             + ("완료" if data["rank_complete"] else "미완료 — 종목 판정 보류"),
             "시장 판정: " + (compact(data["market"]) if data["market"] else "미확인")]
    if data.get("reconstructed_at_kst"):
        lines.insert(5, "복구 생성: " + data["reconstructed_at_kst"] + " (저장된 회차를 재구성)")
    if data.get("close_recovered_at_kst"):
        lines.insert(5, "마감 순위 장후 검증: " + data["close_recovered_at_kst"]
                     + " (16시 당시에는 미완료)")
    if close:
        lines.extend(["", "지수 구조 (일봉)"])
        lines.extend(f"{key}: {compact(value)}" for key, value in data["index"].items())
        if not data["index"]:
            lines.append("미확인")
    lines.extend(["", "시장 수급 방향 (잠정값)"])
    lines.extend([compact(row) for row in data["cash_flow"]] or ["미확인"])
    lines.extend(["베이시스·프로그램·국내선물: 이 문서에서 미확인",
                  "US Tech 100 Cash: 분석 요청 시 별도 확인",
                  "", "업종 분포 (회차 Top60 내 종목 수)"])
    lines.append(", ".join(f"{name} {count}" for name, count in data["sectors"]) or "미확인")
    heading = "종목별 마감 지표 (거래대금 순서)" if data["rank_complete"] else "종가 확인 종목 (순위 미확정, 후보 판정용 아님)"
    lines.extend(["", heading,
                  "상대강도 단위: %p. 종가 위치·고점 대비 밀림 단위: %."] if close else
                 ["", "장중 종목 지표 (거래대금 상위 12개)", "상대강도는 분봉 기준의 지수 대비 초과 수익률(%p)."])
    for n, stock in enumerate(data["stocks"] if close else data["stocks"][:12], 1):
        prefix = f"{n}. " if data["rank_complete"] else "- "
        lines.append(f'{prefix}{fmt(stock["name"])} ({stock["ticker"]}), {fmt(stock["sector"])}')
        key, label = ("late", "장 후반") if close else ("relative", "장중 상대강도")
        lines.append(label + ": " + (compact(stock[key]) if stock.get(key) else "미확인"))
        lines.append("거래대금: " + (compact(stock["turnover"]) if stock["turnover"] else "미확인"))
    if not data["stocks"]:
        lines.append("확정 순위 미확인")
    if close:
        lines.extend(["", "뉴스 (제목 기반 미검증, 참고용)", fmt(data["context_at_kst"]), fmt(data["news_status"])])
        lines.extend(compact(item) for item in data["news"])
        lines.extend(["", "다음 거래일 시가 전 주요 일정 (선정 출처만)", fmt(data["events_status"])])
        lines.extend(compact(item) for item in data["events"])
    if data.get("history"):
        lines.extend(["", "오늘 회차별 요약 (KST, 완료된 회차만)"])
        for item in data["history"]:
            lines.append(f"{item['slot']} {item['kind']} / 시장 {item['decision']} / "
                         f"Top60 {item['rank']} / 상위 업종 {item['sectors']} / "
                         f"거래대금 상위 3 {item['leaders']} / 새 진입 {item['entered']} / 이탈 {item['left']}")
    return "\n".join(lines)


def summarize_history(packets):
    previous = None
    result = []
    for data in packets:
        stocks = data["stocks"][:3] if data["rank_complete"] else None
        names = {row["ticker"]: " ".join(str(row["name"] or row["ticker"]).split())
                 for row in stocks} if stocks is not None else None
        def delta(before, after):
            if before is None or after is None:
                return "비교 불가"
            return ", ".join(after[key] for key in after if key not in before) or "없음"
        slot = data.get("slot", "16:00")
        result.append(dict(slot=slot, kind="마감" if slot == "16:00" else "장중 예비",
                           decision=data["market"]["market_decision"] if data["market"] else "미확인",
                           rank="완료" if stocks is not None else "미완료",
                           sectors=", ".join(name for name, _ in data["sectors"][:3]) or "미확인",
                           leaders=", ".join(names.values()) if names else "미확인",
                           entered=delta(previous, names), left=delta(names, previous)))
        previous = names
    return result


def latest(db, day):
    rows = db.execute("SELECT payload FROM private_analysis_slots WHERE trade_date=? ORDER BY slot",
                      (day,)).fetchall()
    if not rows:
        return None
    packets = [json.loads(row[0]) for row in rows]
    result = dict(packets[-1], history=summarize_history(packets))
    if result.get("slot") == "16:00" and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_close_recoveries'"
    ).fetchone():
        recovered = db.execute("SELECT payload FROM private_close_recoveries WHERE trade_date=?", (day,)).fetchone()
        if recovered:
            result.update(json.loads(recovered[0]))
    return result


def store_close_recovery(db_path, day, *, private_path=None, now=None):
    """Keep the original 16:00 point-in-time record; add a separately timed amendment."""
    now = now or datetime.now(KST)
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        later = packet(source, day, None, now)
    if not later["rank_complete"]:
        return False
    path = Path(private_path or SYNC_ROOT / "close-analysis.sqlite3")
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        first = db.execute("SELECT payload FROM private_analysis_slots WHERE trade_date=? AND slot='16:00'",
                           (later["date"],)).fetchone()
        if first is None or json.loads(first[0])["rank_complete"]:
            return False
        amendment = fields(later, "rank_complete stocks sectors stock_observed_at_kst")
        amendment["close_recovered_at_kst"] = later["captured_at_kst"]
        db.execute("CREATE TABLE IF NOT EXISTS private_close_recoveries (trade_date TEXT PRIMARY KEY,payload TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO private_close_recoveries VALUES (?,?)",
                   (later["date"], json.dumps(amendment, ensure_ascii=False, allow_nan=False)))
    return True


def store(db_path, day, run_id, *, now=None, private_path=None,
          slot="16:00", cron=CLOSE_CRON, session=SESSION, recovered=False):
    now = now or datetime.now(KST)
    source = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True, timeout=5)) as db:
        db.execute("BEGIN")
        data = packet(db, day, run_id, now, slot=slot, cron=cron, session=session)
    if recovered:
        data["reconstructed_at_kst"] = datetime.now(KST).isoformat(timespec="seconds")
    private_path = private_path or SYNC_ROOT / "close-analysis.sqlite3"
    fd = os.open(private_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    with closing(sqlite3.connect(private_path, timeout=5)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS private_analysis_slots (
            trade_date TEXT NOT NULL, slot TEXT NOT NULL, captured_at_kst TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(trade_date,slot))""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_close_analysis_packets'").fetchone():
            db.execute("INSERT OR IGNORE INTO private_analysis_slots SELECT trade_date,'16:00',captured_at_kst,payload "
                       "FROM private_close_analysis_packets WHERE trade_date=?", (data["date"],))
        db.execute("INSERT OR IGNORE INTO private_analysis_slots VALUES (?,?,?,?)",
                   (data["date"], slot, data["captured_at_kst"], json.dumps(data, ensure_ascii=False, allow_nan=False)))
        return latest(db, data["date"])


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
    old_slot = re.search(r"(?m)^회차: (\d{2}:\d{2}) KST ", old)
    if old_day and old_day[1] == data["date"] and old_slot and old_slot[1] > data.get("slot", "16:00"):
        return "older_slot_skipped"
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
        data = latest(db, args.date.isoformat())
    if data is None:
        raise SystemExit("No saved analysis packet")
    print(publish(data, commit=args.commit))
