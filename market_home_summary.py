"""Small, allowlisted summary for the dashboard. Never expose raw private records."""
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from briefing_leaders import group_leaders, read_regular_observations


KST = timezone(timedelta(hours=9))
SLOTS = {"09:30", "09:50", "10:50", "11:30", "11:50", "12:50", "14:00", "14:50", "16:00"}
DECISIONS = {"ALLOW": "검토 가능", "ALLOWED": "검토 가능", "SELECTIVE": "선별 검토",
             "BLOCK": "보류", "BLOCKED": "보류", "NOT_EVALUABLE": "판단 유보"}
REASONS = {
    "PRICE_VWAP_STRUCTURE": "장 후반 가격이 분봉 평균가격(VWAP)과 최근 가격 흐름을 기준으로 평가됐어요.",
    "CLV_FLOW_PROXY_POSITIVE": "분봉 종가 위치에서 매수 우위 신호가 있었어요. 실제 순매수액은 아니에요.",
    "CLV_FLOW_PROXY_NEGATIVE": "분봉 종가 위치에서 매도 우위 신호가 있었어요. 실제 순매도액은 아니에요.",
    "PROGRAM_NON_ARBITRAGE_ACTUAL_FLOW": "프로그램 비차익 순매수의 장중 방향을 반영했어요.",
    "FUTURES_PRICE_CONFIRMATION": "KOSPI200 선물의 장 후반 방향을 반영했어요. 나스닥 선물이나 베이시스 신호는 아니에요.",
}


def summary_request(path):
    match = re.fullmatch(r"/market-home\?date=([0-9]{8})&slot=([0-9:]{5})", path)
    if not match or match[2] not in SLOTS:
        return None
    try:
        return datetime.strptime(match[1], "%Y%m%d").date(), match[2]
    except ValueError:
        return None


def _text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _kst_stamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.utcoffset() == timedelta(hours=9) else None
    except (TypeError, ValueError):
        return None


def _matching_row(path, sql, parameters):
    if not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            row = conn.execute(sql, parameters).fetchone()
        data = json.loads(row[0]) if row else {}
        return data if isinstance(data, dict) else {}
    except (sqlite3.Error, TypeError, ValueError):
        return {}


def _read_json(path, limit):
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.loads(fh.read(limit))
        return data if isinstance(data, dict) else {}
    except (OSError, TypeError, ValueError):
        return {}


def _gpt_report(path, date, slot):
    report = _read_json(path, 8192)
    if (report.get("date") != date or report.get("slot") != slot
            or report.get("decision") not in {"검토 가능", "선별 검토", "보류", "판단 유보"}):
        return None
    try:
        written = datetime.fromisoformat(report.get("published_at"))
        if written.utcoffset() != timedelta(hours=9) or written.date().isoformat() < date:
            return None
    except (ValueError, TypeError):
        return None
    out = {"published_at": written.isoformat(timespec="seconds"),
           "decision": report["decision"], "headline": _text(report.get("headline"), 120)}
    for key in ("reasons", "cautions"):
        values = report.get(key)
        out[key] = [_text(v, 140) for v in values[:3] if isinstance(v, str)] if isinstance(values, list) else []
    return out if out["headline"] else None


def _event_items(packet, date, slot):
    minimum = f"{date}T{slot}"
    items = {}
    for item in packet.get("events") or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title"), 110)
        at = _text(item.get("scheduled_at_kst"), 30).replace(" ", "T")
        if title and re.match(r"^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", at) and at >= minimum:
            items[(at[:16], title)] = {"title": title, "at": at[:16].replace("T", " ")}
    return [items[k] for k in sorted(items)[:3]]


def upcoming_events(source_cache, now):
    """Bounded current calendar; never merge it into a historical decision."""
    items = {}
    for record in source_cache.values():
        if not isinstance(record, dict):
            continue
        try:
            fetched = datetime.fromisoformat(record["fetched"])
            if not timedelta(0) <= now - fetched <= timedelta(days=3):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        for row in record.get("events", []):
            if not isinstance(row, list) or len(row) < 7:
                continue
            try:
                date = datetime.strptime(row[0], "%Y-%m-%d").date()
                if not 0 <= (date - now.date()).days < 7 or "현지 날짜" in row[5]:
                    continue
                hour = row[1] if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", row[1]) else ""
                if hour and date == now.date() and hour <= now.strftime("%H:%M"):
                    continue
                title = _text(row[3], 90)
                if title:
                    items[(date.isoformat(), hour or "99:99", title)] = {
                        "title": title, "at": f"{date.isoformat()} {hour or '시각 미정'}"}
            except (ValueError, TypeError):
                continue
    return [items[k] for k in sorted(items)[:3]]


def _verified_nq(data, packet):
    if (data.get("instrument") != "NQ" or data.get("comparison") != "prior_settlement"
            or data.get("date") != packet.get("date") or data.get("slot") != packet.get("slot")):
        return None
    url = urlparse(_text(data.get("source_url"), 400))
    if url.scheme != "https" or url.hostname not in {"www.cmegroup.com", "cmegroup.com", "apiportal.koreainvestment.com"}:
        return None
    as_of, read_at, cutoff = map(_kst_stamp, (data.get("quote_at_kst"), data.get("observed_at_kst"), packet.get("captured_at_kst")))
    value = data.get("change_pct")
    contract = _text(data.get("contract"), 24)
    if (not all((as_of, read_at, cutoff)) or not as_of <= read_at <= cutoff
            or read_at.date() != cutoff.date() or cutoff - as_of > timedelta(minutes=60)
            or not _number(value) or not contract):
        return None
    return {"contract": contract, "change_pct": value, "quote": as_of.strftime("%m/%d %H:%M"),
            "observed": read_at.strftime("%m/%d %H:%M")}


def _metric(feature, key):
    val = feature.get(key) or {}
    return val.get("value") if isinstance(val, dict) and val.get("available") else None


def quantified_basis(packet, journal, market_feature, nq):
    """Keep units, instruments and observation windows explicit."""
    lines = []
    indices = journal.get("index") or {}
    moves = [(name, (indices.get(code) or {}).get("late_pct"))
             for code, name in (("0001", "코스피"), ("1001", "코스닥"))]
    moves = [(name, pct) for name, pct in moves if _number(pct)]
    if moves:
        headline = " · ".join(f"{name} {pct:+.2f}%" for name, pct in moves)
        change = ("두 지수가 함께 밀려 장 후반 강세가 넓게 확인되진 않았어요."
                  if len(moves) == 2 and all(pct < 0 for _, pct in moves) else
                  "두 지수가 함께 올라 장 후반 흐름은 우호적이었어요."
                  if len(moves) == 2 and all(pct > 0 for _, pct in moves) else
                  "확인된 지수 움직임만으로 시장 전반의 강세를 단정하긴 어려워요.")
        lines.append(f"국내 지수(14:50→15:20 KST): {headline}. {change}")
    feature_at = _kst_stamp(market_feature.get("as_of"))
    cutoff = _kst_stamp(packet.get("captured_at_kst"))
    price, vwap, short = (market_feature.get("last_close"), _metric(market_feature, "session_vwap"),
                          _metric(market_feature, "short_return"))
    if (feature_at and cutoff and feature_at.date() == cutoff.date() and feature_at <= cutoff
            and all(_number(v) for v in (price, vwap, short))):
        short_data = market_feature.get("short_return") or {}
        bars = (short_data.get("components") or {}).get("bars")
        bars_text = f"최근 {int(bars)}개 분봉 구간" if _number(bars) and bars > 0 else "최근 분봉 구간"
        comparison = "보다 높았어요." if price > vwap else "보다 낮았어요." if price < vwap else "와 같았어요."
        note = ("마감 직전 반등은 확인되지만, 앞서 밀린 구간과는 별개예요." if moves and short > 0 and all(pct < 0 for _, pct in moves)
                else "당일 평균가격과 단기 움직임을 비교한 보조 신호예요.")
        lines.append(f"코스피({feature_at:%H:%M} KST): {price:,.2f}p, 당일 거래량 가중 평균 {vwap:,.2f}p{comparison} "
                     f"{bars_text} {short * 100:+.2f}%. {note}")
    if nq:
        pct = nq["change_pct"]
        direction = "우호적인 신호지만" if pct > 0 else "부담이 되는 신호지만" if pct < 0 else "뚜렷한 방향은 없고"
        lines.append(f"미국 나스닥100 선물 NQ({nq['contract']}, {nq['quote']} KST): 전일 정산가 대비 {pct:+.2f}%. "
                     f"해외 기술주에 {direction} 국내 종목 진입을 단독으로 결정하진 않아요.")
    if packet.get("slot") == "16:00" and not packet.get("rank_complete"):
        lines = (lines[:1] + lines[-1:] if nq and len(lines) > 2 else lines[:2]) + [
            "16:00 정규장 회차: 거래대금 TOP60 검증이 미완료라 개별 종목 베팅 판단과 매수 가격은 보류했어요."]
    return lines[:3]


def project_summary(packet, journal, gpt, day, slot, market_feature=None, external=None):
    date = day.isoformat()
    if packet.get("date") != date or packet.get("slot") != slot:
        return {"date": date, "slot": slot, "available": False}
    market = packet.get("market") or {}
    verified = packet.get("rank_complete") is True
    close = slot == "16:00"
    captured = _text(packet.get("captured_at_kst"), 35)
    if not close or journal.get("day") != date or journal.get("captured") != captured:
        journal = {}
    market_decision = DECISIONS.get(market.get("market_decision"), "판단 유보")
    gate = DECISIONS.get(journal.get("close_decision"), market_decision)
    blocked = not market or bool(market.get("quality_blocking")) or gate in {"보류", "판단 유보"} or market_decision == "보류"
    can_show_candidates = close and verified and not blocked
    warnings = []
    if not market or market.get("quality_blocking"):
        warnings.append("시장 판정 자료가 없거나 품질 차단이 걸려 있어요.")
    if close and not verified:
        warnings.append("정규장 거래대금 TOP60 검증이 미완료라 종목 판단은 보류해요.")
    if not close:
        warnings.append("장중 예비 자료예요. 정규장 종가와 마감 순위는 아직 확인하지 않았어요.")
    evidence = journal.get("evidence") or []
    reasons, cautions = [], []
    for i, bucket in enumerate((reasons, cautions, cautions)):
        for entry in evidence[i] if i < len(evidence) and isinstance(evidence[i], list) else []:
            label = REASONS.get(entry.get("code")) if isinstance(entry, dict) else None
            if label and label not in bucket:
                if entry.get("code") == "PRICE_VWAP_STRUCTURE" and i == 0:
                    label = "장 후반 가격이 분봉 평균가격(VWAP) 위에 있고 최근 흐름이 개선됐어요."
                if entry.get("code") == "FUTURES_PRICE_CONFIRMATION":
                    label = ("KOSPI200 선물 흐름이 가격 강세를 뒷받침하지 못했어요." if i else
                             "KOSPI200 선물 흐름이 장 후반 가격 강세를 뒷받침했어요.")
                bucket.append(label)
    flows = {r.get("market_code"): r.get("institution") for r in packet.get("cash_flow") or [] if isinstance(r, dict)}
    if flows.get("0001") == flows.get("1001") == "순매수":
        reasons.append("기관은 코스피·코스닥 모두 순매수였어요. 수급은 보조 근거로만 봐요.")
    picks = []
    if can_show_candidates:
        for stock in packet.get("stocks") or []:
            late = stock.get("late") or {}
            rs, clv = late.get("relative_strength_pp"), late.get("close_location_pct")
            if (_number(rs) and rs > 0 and _number(clv) and clv >= 65 and
                    "close_mismatch" not in (late.get("flags") or []) and _text(stock.get("name"), 32)):
                picks.append({"name": _text(stock["name"], 32), "excess_return": round(rs, 2),
                              "close_location_pct": round(clv, 1)})
        picks.sort(key=lambda x: (-x["excess_return"], -x["close_location_pct"], x["name"]))
    # An authored summary may be more cautious, never bypass data safety.
    decision = "보류" if blocked or (close and not verified) else gate if close else "장중 관찰"
    if gpt and close and not blocked and verified:
        decision = gpt["decision"]
    nq = _verified_nq(external or {}, packet)
    basis_lines = quantified_basis(packet, journal, market_feature or {}, nq)
    logged = journal.get("criteria_record") or {}
    risk = next((e for e in logged.get("event_risk", []) if e.get("risk")), None)
    if risk:
        event_at = _kst_stamp(risk.get("at"))
        if event_at:
            line = f"시가 전 이벤트({event_at:%m/%d %H:%M} KST): {_text(risk.get('title'), 95)}. 방향 신호는 아니지만 시가 변동 위험을 높일 수 있어요."
            keep = 2
            if close and not verified and len(basis_lines) > 1:
                basis_lines = [basis_lines[0], basis_lines[-1], line]
            else:
                basis_lines = basis_lines[:keep] + [line]
    return {
        "date": date, "slot": slot, "available": True, "captured": captured,
        "decision": decision, "market_decision": market_decision,
        "rank_status": ("검증 완료" if verified else "미확정") if close else "장중 예비",
        "reasons": reasons[:3], "cautions": (warnings + cautions)[:3],
        "observations": picks[:3], "events": _event_items(packet, date, slot),
        "source": "GPT 검토 요약" if gpt else "서버 자동 판정 요약",
        "gpt": gpt, "nq": nq,
        "basis": basis_lines,
    }


def load_summary(day, slot, state_root=Path("/var/lib"), sync_root=Path("/home/ubuntu/scanner-docs-sync"),
                 market_db=Path("/home/ubuntu/my-stock-scanner/stock_data.db")):
    date = day.isoformat()
    packet = _matching_row(sync_root / "close-analysis.sqlite3",
                          "SELECT payload FROM private_analysis_slots WHERE trade_date=? AND slot=?", (date, slot))
    journal = _matching_row(state_root / "scanner-automatic-journal/decisions.sqlite3",
                           "SELECT snapshot FROM decisions WHERE day=?", (date,)) if slot == "16:00" else {}
    gpt = _gpt_report(sync_root / "public-market-summaries" / f"{date}-{slot.replace(':', '')}.json", date, slot)
    market_record = _matching_row(market_db,
        "SELECT derived_evidence_json FROM market_betting_runs WHERE target_trade_date=? AND evaluated_at_kst=? LIMIT 1",
        (date, (packet.get("market") or {}).get("evaluated_at_kst")))
    feature = (market_record.get("bundle") or {}).get("market_features") or {}
    external = _read_json(sync_root / "market-external-context" / f"{date}-{slot.replace(':', '')}.json", 8_192)
    summary = project_summary(packet, journal, gpt, day, slot, feature, external)
    if slot == "16:00" and summary.get("available"):
        rows, current_rank = read_regular_observations(market_db, day.strftime("%Y%m%d"))
        verified = current_rank and packet.get("rank_complete") is True
        allowed = summary["decision"] in {"검토 가능", "선별 검토"}
        late = {s["ticker"]: s.get("late") for s in packet.get("stocks", [])
                if isinstance(s, dict) and s.get("ticker")}
        summary["regular_leaders"] = {"count": len(rows), "verified": verified,
                                      "sectors": group_leaders(rows, verified=verified, allowed=allowed, late_by_ticker=late)}
        if verified and allowed:
            summary["eligible_evening"] = [r["ticker"] for r in rows if r.get("ticker") and
                                           isinstance(late.get(r["ticker"]), dict) and
                                           _night_eligible(late[r["ticker"]])]
    now = datetime.now(KST)
    if 0 <= (now.date() - day).days <= 3:
        summary["upcoming_events"] = upcoming_events(
            _read_json(state_root / "scanner-event-calendar/snapshot.json", 250_000), now)
    return summary


def _night_eligible(late):
    rs, clv = late.get("relative_strength_pp"), late.get("close_location_pct")
    return (_number(rs) and rs > 0 and _number(clv) and clv >= 65
            and late.get("support_status") in {"held", "reclaimed"}
            and "close_mismatch" not in (late.get("flags") or []))
