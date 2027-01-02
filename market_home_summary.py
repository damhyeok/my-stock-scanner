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
from market_calendar import is_krx_closed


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


def _nq_status(external, valid):
    if valid:
        return "이 회차에 저장된 NQ를 확인했어요."
    if not external:
        return "이 회차의 NQ 조회 기록이 서버에 없어요. 지금 CME에서 보는 값은 이 회차의 값이 아니므로 당시 판단에 넣지 않았어요."
    return "저장된 자료가 이 회차의 NQ 계약·출처·조회시각 또는 60분 이내 시세 기준을 통과하지 못했어요. 방향 판단에서는 뺐어요."


def read_daily_charts(db_path, day, captured):
    """Read-only point-in-time daily OHLC (1..61 bars) and structure for KOSPI/KOSDAQ."""
    cutoff = _kst_stamp(captured)
    if not db_path.is_file():
        return []
    try:
        from index_daily_structure import LOOKBACK, analyze
    except ImportError:
        return []
    items = []
    as_of = day.strftime("%Y%m%d")
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            table = "market_index_daily" if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_index_daily'"
            ).fetchone() else "web_index_daily"
            for code, name in (("0001", "코스피"), ("1001", "코스닥")):
                bars = []
                if cutoff and cutoff.date() == day:
                    bars = db.execute(
                        f"""SELECT trade_date,open,high,low,close FROM {table}
                           WHERE index_code=? AND trade_date<=? AND collected_at_kst IS NOT NULL
                             AND replace(substr(collected_at_kst,1,19),'T',' ')<=?
                           ORDER BY trade_date DESC LIMIT ?""",
                        (code, as_of, cutoff.strftime("%Y-%m-%d %H:%M:%S"), LOOKBACK + 1),
                    ).fetchall()
                later = not bars or bars[0]["trade_date"] != as_of or len(bars) < LOOKBACK + 1
                if later:
                    retro = db.execute(
                        f"""SELECT trade_date,open,high,low,close FROM {table}
                           WHERE index_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?""",
                        (code, as_of, LOOKBACK + 1),
                    ).fetchall()
                    if len(retro) > len(bars) or (retro and (not bars or retro[0]["trade_date"] > bars[0]["trade_date"])):
                        bars = retro
                if not bars:
                    continue
                ordered = [
                    {k: (str(r[k]) if k == "trade_date" else float(r[k])) for k in ("trade_date", "open", "high", "low", "close")}
                    for r in reversed(bars)
                ]
                chart_day = ordered[-1]["trade_date"]
                label = (f"{name} ({chart_day[4:6]}/{chart_day[6:]} 일봉 기준 · 해당일 일봉 미확인)"
                         if chart_day != as_of else f"{name} (사후 차트 참고)" if later else name)
                if len(ordered) == LOOKBACK + 1:
                    try:
                        chart = analyze(ordered)
                        summary_line = explain_chart(label, chart)
                    except (ValueError, TypeError, KeyError):
                        chart = {"structure": "insufficient_data", "position": "undetermined",
                                 "close": ordered[-1]["close"], "support_zone": None, "resistance_zone": None}
                        summary_line = f"{label}: 일봉 구조를 계산할 수 없어요."
                else:
                    chart = {"structure": "insufficient_data", "position": "undetermined",
                             "close": ordered[-1]["close"], "support_zone": None, "resistance_zone": None}
                    summary_line = (f"{label}: 지지·저항 자동 계산은 직전 {LOOKBACK}거래일 + 기준일이 필요해요 "
                                    f"(현재 {len(ordered)}거래일 표시).")
                items.append({
                    "code": code, "name": name, "label": label, "as_of": chart_day,
                    "bar_count": len(ordered), "bars": ordered,
                    "structure": chart.get("structure"), "position": chart.get("position"),
                    "close": chart.get("close"),
                    "support_zone": chart.get("support_zone"), "resistance_zone": chart.get("resistance_zone"),
                    "summary_line": summary_line,
                })
    except sqlite3.Error:
        return []
    return items


def read_daily_chart_context(db_path, day, captured):
    """Read-only, point-in-time chart context; don't write to the journal or recompute its call."""
    cutoff = _kst_stamp(captured)
    if not cutoff or cutoff.date() != day or not db_path.is_file():
        return []
    try:
        from index_daily_structure import LOOKBACK, analyze
    except ImportError:
        return []
    result = []
    as_of = day.strftime('%Y%m%d')
    try:
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            for code, name in (("0001", "코스피"), ("1001", "코스닥")):
                bars = db.execute("""SELECT trade_date,open,high,low,close FROM market_index_daily
                    WHERE index_code=? AND trade_date<=? AND collected_at_kst IS NOT NULL
                    AND replace(substr(collected_at_kst,1,19),'T',' ')<=?
                    ORDER BY trade_date DESC LIMIT ?""", (code, as_of, cutoff.strftime('%Y-%m-%d %H:%M:%S'), LOOKBACK+1)).fetchall()
                later = len(bars) != LOOKBACK+1 or bars[0]['trade_date'] != as_of
                if later:
                    # Close bars can be archived after the briefing cutoff. Keep
                    # them strictly separate as retrospective context, never as evidence.
                    bars = db.execute("""SELECT trade_date,open,high,low,close FROM market_index_daily
                        WHERE index_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?""",
                        (code, as_of, LOOKBACK+1)).fetchall()
                if len(bars) != LOOKBACK+1:
                    continue
                try:
                    chart_day = bars[0]['trade_date']
                    label = (f"{name} ({chart_day[4:6]}/{chart_day[6:]} 일봉 기준 · 해당일 일봉 미확인)"
                             if chart_day != as_of else f"{name} (사후 차트 참고)" if later else name)
                    result.append((label, analyze(list(reversed(bars)))))
                except (ValueError, TypeError, KeyError):
                    continue
    except sqlite3.Error:
        return []
    return [explain_chart(name, chart) for name,chart in result]


def explain_chart(name, chart):
    labels = {'descending_channel': '하락 채널', 'ascending_channel': '상승 채널', 'box': '횡보 박스'}
    shape, position = chart.get('structure'), chart.get('position')
    def zone(key):
        z = chart.get(key) or {}
        return f"{z['low']:,.2f}~{z['high']:,.2f}p" if all(_number(z.get(x)) for x in ('low','high')) else '확인 없음'
    if shape not in labels:
        return f"{name}: 상·하단이 반복 확인된 박스·채널은 없어요. 반복 고점에서 찾은 저항 {zone('resistance_zone')}, 반복 저점 지지 {zone('support_zone')}. 구조가 있다고 가정하지 않아요."
    pos = {'upper':'상단 부근','lower':'하단 부근','middle':'중간','break_above':'상단 돌파 구간','break_below':'하단 이탈 구간'}.get(position, '위치 미확인')
    note = ('상단을 지켜야 돌파가 이어지는지 판단할 수 있어요.' if position == 'break_above' else
            '하단 이탈을 되돌리는지 확인하기 전에는 지지가 유지됐다고 보기 어려워요.' if position == 'break_below' else
            '가까운 저항을 실제로 넘고 유지하는지 확인할 자리예요.' if position == 'upper' else
            '지지 부근이라고 반등을 뜻하진 않아요. 저점이 버티는지 확인할 자리예요.' if position == 'lower' else
            '중간에서는 지지와 저항 중 어느 쪽으로 움직이는지 지켜볼 자리예요.')
    return f"{name}: {labels[shape]} {pos} · 지지 {zone('support_zone')} / 저항 {zone('resistance_zone')}. {note}"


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


def briefing_evidence(record, *, rank_verified, quality_blocked, nq, external=None):
    """Explain the recorded inputs; this display does not score or change either verdict."""
    if record.get("version") != "close-criteria-v1":
        return [], []
    raw = {r.get("id"): r.get("value") for r in record.get("criteria", []) if isinstance(r, dict)}
    names = {"0001": "코스피", "1001": "코스닥"}
    details, pro, con = [], [], []

    def put(label, fact, meaning="", *, side=None):
        line = f"{label} — {fact}" + (f" → {meaning}" if meaning else "")
        details.append(line)
        if side is not None:
            side.append(line)

    nq_value = nq if raw.get(1) else None
    if nq_value:
        pct = nq_value['change_pct']
        put("1. 해외 환경 [참고]", f"같은 회차·1시간 이내 NQ 확인 · 전일 정산가 대비 {pct:+.2f}% ({nq_value['quote']} KST)",
            "해외 기술주 방향만 참고. 단독 매수 조건은 아니에요.", side=pro if pct > 0 else con if pct < 0 else None)
    else:
        put("1. 해외 환경 [미반영]", f"검증된 NQ 미확인. {_nq_status(external, nq)}")

    def by_index(key, convert):
        data = raw.get(key) or {}
        return [(name, value) for code, name in names.items()
                if (value := convert(data.get(code) or {})) is not None]

    domestic = by_index(2, lambda r: (r['late_pct'], r['clv_pct'])
                        if _number(r.get('late_pct')) and _number(r.get('clv_pct')) else None)
    if domestic:
        def index_result(name, m, c):
            up = m >= .10 and c >= 65
            down = m <= -.10 and c <= 35
            effect = ('장 막판까지 매수 힘이 유지됐다는 근거' if up else
                      '장 막판까지 매도 압력이 남았다는 근거' if down else
                      '반등은 있었지만 저가 쪽 마감이라 추격 근거가 약해요' if m > 0 and c < 35 else
                      '고가 쪽에 마감했지만 막판에 추가 상승은 확인되지 않았어요' if c >= 65 else
                      '장 후반 움직임과 종가 위치가 같은 방향을 확인해주지 않아요')
            verdict = '상승 충족' if up else '하락 충족' if down else '방향 조건 미충족'
            return f"{name} 14:50~15:20 {m:+.2f}% / 마감 위치 {c:.1f}% [{verdict}] → {effect}"

        display = " · ".join(index_result(name,m,c) for name, (m,c) in domestic)
        agree_up = len(domestic) == 2 and all(m >= .10 and c >= 65 for _, (m,c) in domestic)
        agree_down = len(domestic) == 2 and all(m <= -.10 and c <= 35 for _, (m,c) in domestic)
        high = [(name,m,c) for name,(m,c) in domestic if c >= 65]
        bounces = [(name,m,c) for name,(m,c) in domestic if m >= .10 and c < 65]
        put("2. 국내 지수", f"{display}. 마감 위치는 당일 저가=0%, 고가=100%로 본 종가 위치예요. 고점 대비 하락률은 아니에요. 기준: 상승 +0.10% 이상·65% 이상, 하락 -0.10% 이하·35% 이하.")
        for name,(m,c) in domestic:
            if m >= .10 and c >= 65:
                pro.append(f"상승 기준 +0.10%·마감 위치 65% 이상. {index_result(name,m,c)}")
            elif m <= -.10 and c <= 35:
                con.append(f"하락 기준 -0.10%·마감 위치 35% 이하. {index_result(name,m,c)}")
        if not agree_up and high:
            name,m,c = max(high, key=lambda x:x[2])
            if m < .10:
                pro.append(f"{name} 마감 위치 {c:.1f}% ≥ 65% [부분 충족] → 상단 마감은 우호적이지만, 장 후반 {m:+.2f}%는 +0.10% 기준 미달.")
        if not agree_down and bounces:
            name,m,c = max(bounces, key=lambda x:x[1])
            con.append(f"{name}은 14:50~15:20 {m:+.2f}% 반등했지만 당일 저가와 고가 사이 {c:.1f}%에서 끝났어요. 상단 마감 기준 65% 미충족이라 이 반등만 믿고 추격하기는 어려워요.")
    else:
        put("2. 국내 지수", "장 후반 수익률·당일 범위 내 마감 위치 미확인")

    sectors = [s for s in (raw.get(3) or []) if isinstance(s, dict) and s.get('name') and
               all(_number(s.get(k)) for k in ('median_pct','rising','total'))]
    if sectors:
        s = sectors[0]
        put("3. 주도 섹터 [충족]", f"검증 표본 2종목 이상·과반 상승·중앙값 양수. {_text(s['name'],35)} {s['total']}개 중 {s['rising']}개 상승, 중앙값 {s['median_pct']:+.2f}%",
            "상승이 표본 내 여러 종목에 퍼졌어요.", side=pro)
    else:
        put("3. 주도 섹터 [확정 못 함]", "정규장 거래대금 상위 60개 전체 순위가 확인되지 않아 시장 주도 섹터를 확정하지 않았어요. 확인한 종목에서 오른 섹터는 별도로 볼 수 있어요." if not rank_verified else "확정 표본 안에서 2종목 이상·과반 상승·중앙값 양수를 함께 만족한 섹터가 기록되지 않았어요.")

    recent = by_index(4, lambda r: r.get('change_pct') if _number(r.get('change_pct')) else None)
    put("4. 최근 5거래일 [참고]", "5거래일 전 종가 대비 " + (" · ".join(f"{n} {p:+.2f}%" for n,p in recent) or "미확인"),
        "오늘 움직임이 최근 한 주 흐름을 이어간 건지, 하루만 반대로 움직인 건지 비교해요. 5일은 고정 비교 기간이지 검증된 최적 기간이나 내일 시가 신호가 아니에요." if recent else "")
    boxes = by_index(5, lambda r: r if all(_number(r.get(k)) for k in ('low','high','position')) else None)
    put("5. 최근 20거래일 고저 범위 [보조]", "직전 20일 고저 범위 · " + (" · ".join(
        f"{n} {r['low']:,.2f}~{r['high']:,.2f}p 중 위치 {r['position']:.1f}%" for n,r in boxes) or "미확인"),
        "한 달 안팎의 최근 고가·저가에 얼마나 가까운지 보는 기준자예요. 반복 지지·저항으로 그린 박스나 기울어진 채널과는 달라요." if boxes else "")

    flow = by_index(6, lambda r: r if any(r.get(k) in ('순매수','순매도','0')
                    for k in ('foreign','institution','individual')) else None)
    stances = {"순매수", "순매도", "0"}
    def flow_line(name, item):
        observed = _kst_stamp(item.get('flow_observed_at_kst'))
        values = "·".join(f"{label} {item.get(k) if item.get(k) in stances else '미확인'}"
                         for k,label in (("foreign","외인"),("institution","기관"),("individual","개인")))
        return f"{name} {values}" + (f" ({observed:%H:%M} KST)" if observed else "")
    put("6. 투자자 수급 [참고]", "순매수·순매도 방향 비교 · " + (" / ".join(flow_line(n,r) for n,r in flow) or "미확인"),
        "금액과 강도는 확인하지 않은 보조 정보예요." if flow else "")

    top = [{"tag": "찬성 근거", "text": pro[0] if pro else "확인된 우호 신호가 부족해요."},
           {"tag": "반대·주의 근거", "text": con[0] if con else "확인된 뚜렷한 반대 신호가 없어요. 미확인은 찬성으로 보지 않아요."}]
    if quality_blocked:
        top.append({"tag": "보류 조건", "text": "시장 자료가 없거나 품질 차단 상태라 방향·진입 판단에 제한이 있어요."})
    elif not rank_verified:
        top.append({"tag": "보류 조건", "text": "정규장 거래대금 상위 60개 전체 순위(TOP60)를 검증하지 못했어요. 개별 강세는 볼 수 있지만 매수 검토 후보로는 확정하지 않아요."})
    elif not pro or not con:
        top.append({"tag": "해석 한계", "text": "이 신호는 다음 시가의 방향이나 실제 체결 수익률을 보장하지 않아요."})
    return top, details


_SIGNAL_AXES = (
    ("vwap", "가격·VWAP 구조", "분봉 평균가격(VWAP) 위 + 단기 상승",
     {"PRICE_VWAP_STRUCTURE"}, {"PRICE_STRUCTURE_UNAVAILABLE"}),
    ("clv", "분봉 종가 수급 추정", "분봉 종가 위치 매수 우위 · 실제 순매수 아님",
     {"CLV_FLOW_PROXY_POSITIVE", "CLV_FLOW_PROXY_NEGATIVE", "CLV_FLOW_PROXY_NEUTRAL"},
     {"CLV_FLOW_PROXY_UNAVAILABLE"}),
    ("program", "프로그램 비차익 수급", "코스피 비차익 순매수 플러스 및 증가",
     {"PROGRAM_NON_ARBITRAGE_ACTUAL_FLOW"}, {"PROGRAM_FLOW_SLOPE_UNAVAILABLE", "PROGRAM_FLOW_UNAVAILABLE"}),
    ("futures", "KOSPI200 선물 확인", "선물 VWAP 위 + 단기 상승",
     {"FUTURES_PRICE_CONFIRMATION"}, {"FUTURES_PRICE_CONFIRMATION_UNAVAILABLE"}),
)


def _read_market_judgment(db_path, date, *, run_id=None, evaluated_at=None):
    """Fetch exact, unique MARKET judgment row from market_betting_judgments."""
    if not db_path.is_file() or (not run_id and not evaluated_at):
        return None
    try:
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            if run_id:
                rows = conn.execute(
                    """SELECT r.run_id, r.target_trade_date, r.evaluated_at_kst,
                              j.evidence_json, j.warnings_json, j.counter_evidence_json, j.blockers_json
                       FROM market_betting_runs r
                       JOIN market_betting_judgments j ON j.run_id = r.run_id
                       WHERE r.run_id=? AND j.scope_type='MARKET' LIMIT 2""",
                    (run_id,),
                ).fetchall()
                if len(rows) != 1:
                    return None
                row = rows[0]
                if row[1] != date or (evaluated_at and row[2] != evaluated_at):
                    return None
            else:
                rows = conn.execute(
                    """SELECT r.run_id, r.target_trade_date, r.evaluated_at_kst,
                              j.evidence_json, j.warnings_json, j.counter_evidence_json, j.blockers_json
                       FROM market_betting_runs r
                       JOIN market_betting_judgments j ON j.run_id = r.run_id
                       WHERE r.target_trade_date=? AND r.evaluated_at_kst=? AND j.scope_type='MARKET' LIMIT 2""",
                    (date, evaluated_at),
                ).fetchall()
                if len(rows) != 1:
                    return None
                row = rows[0]
    except sqlite3.Error:
        return None
    try:
        return {
            "run_id": row[0], "evaluated_at_kst": row[2],
            "buckets": [
                ("충족", json.loads(row[3]) if row[3] else []),
                ("주의", json.loads(row[4]) if row[4] else []),
                ("미충족", json.loads(row[5]) if row[5] else []),
                ("차단", json.loads(row[6]) if row[6] else []),
            ],
        }
    except (TypeError, ValueError):
        return None


def _axis_detail_text(code, message, status):
    if code == "CLV_FLOW_PROXY_NEUTRAL":
        return "분봉 종가 위치 기준 매수·매도 우위가 뚜렷하지 않아요."
    if code == "PROGRAM_FLOW_SLOPE_UNAVAILABLE" and isinstance(message, str) and "latest=" in message:
        match = re.search(r"latest=([-+0-9.]+)", message)
        if match:
            return f"최신 순매수 값만 확인({float(match.group(1)):,.0f}) · 직전 15분 추세 미확인"
    if code in REASONS:
        if code == "PRICE_VWAP_STRUCTURE" and status == "충족":
            return "장 후반 가격이 분봉 평균가격(VWAP) 위에 있고 최근 흐름이 개선됐어요."
        if code == "FUTURES_PRICE_CONFIRMATION":
            return ("KOSPI200 선물 흐름이 장 후반 가격 강세를 뒷받침했어요." if status == "충족"
                    else "KOSPI200 선물 흐름이 가격 강세를 뒷받침하지 못했어요.")
        return REASONS[code]
    if code.endswith("_UNAVAILABLE"):
        return "관측 자료 부족으로 판정하지 않았어요."
    return "세부 근거 확인 필요"


def _market_signals(evidence, judgment=None):
    """Structured 5-state status for the four market-engine axes."""
    if judgment and isinstance(judgment.get("buckets"), list):
        buckets = judgment["buckets"]
    else:
        buckets = []
        for idx, bucket_status in ((0, "충족"), (1, "주의"), (2, "미충족"), (3, "차단")):
            if idx < len(evidence) and isinstance(evidence[idx], list):
                buckets.append((bucket_status, evidence[idx]))
    axis_by_code = {}
    axis_by_name = {"price_action": "vwap", "actual_flow": "program", "futures": "futures"}
    for key, _, _, active_codes, unavail_codes in _SIGNAL_AXES:
        for code in active_codes | unavail_codes:
            axis_by_code[code] = key

    collected = {key: {"statuses": [], "codes": [], "details": [], "unknown": False}
                 for key, _, _, _, _ in _SIGNAL_AXES}
    any_entry = False
    for bucket_status, entries in buckets:
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            code = entry.get("code")
            if not isinstance(code, str) or not code:
                continue
            axis_key = axis_by_code.get(code)
            if not axis_key:
                raw_axis = entry.get("axis")
                axis_key = axis_by_name.get(raw_axis)
                if not axis_key:
                    continue
                collected[axis_key]["unknown"] = True
            any_entry = True
            if code.endswith("_UNAVAILABLE"):
                st_val = "자료 없음"
            elif code == "CLV_FLOW_PROXY_POSITIVE":
                st_val = "충족"
            elif code == "CLV_FLOW_PROXY_NEGATIVE":
                st_val = "미충족"
            elif code == "CLV_FLOW_PROXY_NEUTRAL":
                st_val = "주의"
            elif bucket_status == "차단":
                st_val = "미충족"
            else:
                st_val = bucket_status
            slot_data = collected[axis_key]
            if st_val not in slot_data["statuses"]:
                slot_data["statuses"].append(st_val)
            if code not in slot_data["codes"]:
                slot_data["codes"].append(code)
            detail = _axis_detail_text(code, entry.get("message"), st_val)
            if detail and detail not in slot_data["details"]:
                slot_data["details"].append(detail)
    if not any_entry:
        return []
    rows = []
    for key, label, rule, _, _ in _SIGNAL_AXES:
        data = collected[key]
        statuses = data["statuses"]
        if data["unknown"]:
            status = "확인 필요"
        elif not statuses:
            status = "자료 없음"
        elif len(statuses) == 1:
            status = statuses[0]
        elif set(statuses) <= {"미충족", "주의"}:
            status = "미충족"
        else:
            status = "확인 필요"
        rows.append({
            "key": key, "label": label, "rule": rule, "status": status,
            "codes": data["codes"], "details": data["details"],
        })
    return rows


def _close_decision(market, market_decision, gate, verified):
    """Return the conservative decision and its primary cause, without AI overrides."""
    if not market or market.get("quality_blocking") not in (False, 0):
        return "보류", "quality"
    if market_decision == "판단 유보" or gate == "판단 유보":
        return "보류", "undetermined"
    if not verified:
        return "보류", "rank"
    if market_decision == "보류" or gate == "보류":
        return "보류", "market"
    if "선별 검토" in (market_decision, gate):
        return "선별 검토", "selective"
    return "검토 가능", "clear"


def project_summary(packet, journal, gpt, day, slot, market_feature=None, external=None, market_judgment=None):
    date = day.isoformat()
    if is_krx_closed(day):
        return {"date": date, "slot": slot, "available": False, "holiday": True}
    if packet.get("date") != date or packet.get("slot") != slot:
        return {"date": date, "slot": slot, "available": False}
    market = packet.get("market") or {}
    verified = packet.get("rank_complete") is True
    close = slot == "16:00"
    captured = _text(packet.get("captured_at_kst"), 35)
    if not close or journal.get("day") != date or journal.get("captured") != captured:
        journal = {}
    market_decision = DECISIONS.get(market.get("market_decision"), "판단 유보")
    gate = DECISIONS.get(journal.get("close_decision"), "판단 유보") if "close_decision" in journal else market_decision
    decision, cause = _close_decision(market, market_decision, gate, verified) if close else ("장중 관찰", "intraday")
    can_show_candidates = decision in {"검토 가능", "선별 검토"}
    warnings = []
    if not market or market.get("quality_blocking") not in (False, 0):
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
            if (_text(stock.get("name"), 32) and
                    regular_stock_check(stock, rank_verified=True, market_allowed=True)["review"]):
                picks.append({"name": _text(stock["name"], 32), "excess_return": round(rs, 2),
                              "close_location_pct": round(clv, 1)})
        picks.sort(key=lambda x: (-x["excess_return"], -x["close_location_pct"], x["name"]))
    nq = _verified_nq(external or {}, packet)
    basis_lines = quantified_basis(packet, journal, market_feature or {}, nq)
    logged = journal.get("criteria_record") or {}
    briefing, criteria = briefing_evidence(logged, rank_verified=verified, nq=nq, external=external,
                                          quality_blocked=cause == "quality")
    index_context = []
    index_checks = []
    for row in logged.get("criteria", []):
        if not isinstance(row, dict) or row.get("id") != 2:
            continue
        for code, name in (("0001", "코스피"), ("1001", "코스닥")):
            values = (row.get("value") or {}).get(code) or {}
            move, position = values.get("late_pct"), values.get("clv_pct")
            if _number(move) and _number(position):
                index_context.append(f"{name} {move:+.2f}% · 마감 위치 {position:.1f}%")
                if logged.get("version") == "close-criteria-v1" and 0 <= position <= 100:
                    move_ok = move >= .10
                    position_ok = position >= 65
                    index_checks.append({
                        "name": name, "move": move, "position": position,
                        "up": move_ok and position_ok,
                        "move_ok": move_ok, "position_ok": position_ok,
                    })
    outlook = journal.get("market_index_outlook") or {}
    forecasts = {code: direction for code in ("0001", "1001")
                 if (direction := (outlook.get(code) or {}).get("direction")) in {"유보", "상승 예상", "하락 예상"}}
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
        "decision": decision, "market_decision": market_decision, "decision_cause": cause,
        "decision_policy": "close-gate-v2",
        "market_run_id": (market_judgment or {}).get("run_id") or market.get("run_id"),
        "market_evaluated_at_kst": (market_judgment or {}).get("evaluated_at_kst") or market.get("evaluated_at_kst"),
        "index_context": index_context, "index_checks": index_checks,
        "market_signals": _market_signals(evidence, market_judgment),
        "rank_status": ("검증 완료" if verified else "미확정") if close else "장중 예비",
        "reasons": reasons[:3], "cautions": (warnings + cautions)[:3],
        "observations": picks[:3], "events": _event_items(packet, date, slot),
        "source": "서버 자동 판정 요약",
        "gpt": gpt, "nq": nq, "nq_status": _nq_status(external, nq),
        "basis": basis_lines,
        "briefing_evidence": briefing, "criteria_lines": criteria, "index_outlook": forecasts,
    }


def regular_stock_check(stock, *, rank_verified, market_allowed):
    """Display-only close checklist; does not change entry verdicts in the journal."""
    late, turnover = stock.get("late") or {}, stock.get("turnover") or {}
    rs, clv, support = late.get("relative_strength_pp"), late.get("close_location_pct"), late.get("support_status")
    amount = turnover.get("정규장 거래대금(억원)")
    amount_pass = turnover.get("정규장 1,500억원 충족")
    passed, blocked, next_checks, checkpoints = [], [], [], {}

    def check(key, value, condition, ok, actual, revisit):
        checkpoints[key] = {"value": value, "status": "미확인" if ok is None else "충족" if ok else "미충족"}
        if ok is True:
            passed.append(actual)
        else:
            blocked.append(f"{actual} ({'미확인' if ok is None else '미충족'} · 기준 {condition})")
            next_checks.append(revisit)

    if not rank_verified:
        blocked.append("장 마감 거래대금 상위 60개 전체 순위 미검증")
        next_checks.append("정규장 거래대금 순위 확인")
    elif not market_allowed:
        blocked.append("정규장 시장 판단이 보류")
        next_checks.append("시장 판단이 검토 가능으로 바뀌는지 확인")
    if "close_mismatch" in (late.get("flags") or []):
        blocked.append("분봉 종가와 기준 종가 불일치")
        next_checks.append("종가 일치 확인")
    else:
        check("relative", rs if _number(rs) else None, "지수 대비 > 0%p", rs > 0 if _number(rs) else None,
              f"장 후반 지수 대비 {rs:+.2f}%p" if _number(rs) else "장 후반 상대강도", "지수보다 강해지는지 확인")
        check("position", clv if _number(clv) else None, "65% 이상", clv >= 65 if _number(clv) else None,
              f"당일 범위 내 마감 {clv:.1f}%" if _number(clv) else "마감 위치", "당일 범위 상단 마감 확인")
        held = support in {"held", "reclaimed"}
        flags = set(late.get("flags") or [])
        if support == "not_tested" and not ({"missing_1530_bar", "insufficient_support_bars"} & flags):
            sp, st_low = late.get("support_price"), late.get("support_test_low")
            detail_nums = (f" (지지 {sp:,.0f} / 후반 저가 {st_low:,.0f})"
                           if _number(sp) and _number(st_low) else "")
            label = ("관측 구간 내 이탈 미확인" if late.get("support_complete") is False
                     else "지지선 위 유지 · 미테스트") + detail_nums
            checkpoints["support"] = {"value": label, "status": "미테스트"}
            blocked.append(f"{label} (미테스트 · 기준 지지 유지·회복)")
            next_checks.append("지지선 테스트 후 유지·회복 여부 확인")
        else:
            check("support", {"held": "유지", "reclaimed": "회복", "broken": "이탈", "lost": "이탈",
                              "failed": "지지 실패", "insufficient_data": "분봉 자료 부족"}.get(support),
                  "지지 유지·회복", True if held else False if support in {"broken", "lost", "failed"} else None,
                  "지지 유지" if support == "held" else "지지 회복" if support == "reclaimed" else "장 후반 지지",
                  "장 후반 지지 유지·회복 확인")
    check("turnover", amount if _number(amount) else None, "1,500억 원 이상",
          amount_pass and amount >= 1500 if type(amount_pass) is bool and _number(amount) else None,
          f"정규장 거래대금 {amount:,.2f}억 원" if _number(amount) else "정규장 거래대금",
          "검증된 회차 자료에서 거래대금 1,500억 원 이상 확인")
    return {"review": not blocked, "passed": passed, "blocked": blocked, "checkpoints": checkpoints, "revisit": next_checks or
            ["실제 진입 전 지지 유지와 현재 호가·체결 확인"]}


def unranked_observations(stocks):
    """Only individually verified, same-round stock conditions; never promote to a ranked pick."""
    result = []
    for ticker, stock in stocks.items():
        name = _text(stock.get('name'), 32)
        if not name or not re.fullmatch(r'[A-Z0-9]{6}',ticker):
            continue
        check = regular_stock_check(stock, rank_verified=True, market_allowed=True)
        if check['review'] and stock['turnover']['정규장 거래대금(억원)'] >= 1500:
            result.append({'name': name, 'ticker': ticker, 'passed': check['passed']})
    return sorted(result, key=lambda x:x['ticker'])


def close_display_rank(path, day):
    """Current rank is separate from the frozen 16:00 verdict. Never publish candidate quotes."""
    empty = {"status": "unavailable", "rows": []}
    if not path.is_file():
        return empty
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            state = db.execute("SELECT status FROM krx_close_rank_status WHERE trade_date=?", (day,)).fetchone()
            if not state:
                return empty
            if state[0] == "complete":
                kis = db.execute("""SELECT ticker,name,sector,close,trading_value,fluctuation_rate
                    FROM daily_stocks WHERE date=? AND session='정규장(16:00)' AND category='VOLUME_TOP_60'
                    AND data_source='KIS_KRX_RANK' ORDER BY trading_value DESC,ticker LIMIT 61""", (day,)).fetchall()
                rows = db.execute("""SELECT ticker,name,sector,close,trading_value,fluctuation_rate
                    FROM daily_stocks WHERE date=? AND session='정규장(16:00)' AND category='VOLUME_TOP_60'
                    AND data_source='KIS_KRX_CLOSE_PRE1540' ORDER BY trading_value DESC,ticker LIMIT 61""", (day,)).fetchall()
                if kis:
                    rows = kis
                if len(rows) != 60 or len({r[0] for r in rows}) != 60:
                    return empty
            elif state[0] == "incomplete":
                pending = db.execute("SELECT payload FROM krx_close_pending WHERE trade_date=?", (day,)).fetchone()
                if not pending:
                    return empty
                data = json.loads(pending[0])
                sectors = dict(db.execute("SELECT ticker,sector FROM daily_stocks WHERE date=? AND sector<>'' ORDER BY collected_at_kst", (day,)))
                rows = []
                for candidate in data["candidates"]:
                    ticker = candidate["ticker"]
                    snap = data["snapshots"].get(ticker)
                    if not isinstance(snap, dict):
                        continue
                    price, value = snap.get("close"), snap.get("trading_value")
                    if not all(_number(x) and x > 0 for x in (price, value)) or value > candidate["trading_value"]:
                        continue
                    rows.append((ticker, candidate["name"], sectors.get(ticker, "미분류"), price, value, None))
                rows.sort(key=lambda r: (-r[4],r[0]))
                rows = rows[:60]
            else:
                return empty
        if not rows or len({r[0] for r in rows}) != len(rows) or any(
            not re.fullmatch(r"[0-9A-Z]{6}",r[0]) or not all(_number(x) and x > 0 for x in r[3:5]) for r in rows
        ):
            return empty
        return {"status": "kis" if state[0] == 'complete' and kis else state[0], "rows": [
            dict(ticker=t, name=_text(n, 40), sector=_text(s, 40) or "미분류", close=p, trading_value=v,
                 change=rate if _number(rate) else None) for t,n,s,p,v,rate in rows]}
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, AttributeError):
        return empty


def archived_display_rank(packet):
    """The original packet can outlive the pending quotes. It has turnover, not prices."""
    rows = []
    for stock in packet.get('stocks') or []:
        if not isinstance(stock, dict):
            continue
        value = (stock.get('turnover') or {}).get('정규장 거래대금(억원)')
        ticker = stock.get('ticker')
        if _number(value) and value > 0 and isinstance(ticker, str) and re.fullmatch(r'[0-9A-Z]{6}', ticker):
            rows.append(dict(ticker=ticker, name=_text(stock.get('name'),40), sector=_text(stock.get('sector'),40),
                             close=None, change=None, trading_value=round(value*100000000)))
    if not rows or len({r['ticker'] for r in rows}) != len(rows):
        return {'status': 'unavailable', 'rows': []}
    return {'status':'archived', 'rows': sorted(rows, key=lambda r:(-r['trading_value'],r['ticker']))[:60]}


def market_activity(path, day, slot):
    """Same KIS index series only. Do not compare intraday totals to full days."""
    if slot != "16:00":
        return []
    key = day.strftime("%Y%m%d")
    result = []
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            for code, name in (("0001", "코스피"), ("1001", "코스닥")):
                history = db.execute("""SELECT trade_date, trading_value_kis_raw, close
                    FROM market_index_daily WHERE index_code=? AND trade_date<? AND source='KIS_FHKUP03500100'
                    ORDER BY trade_date DESC LIMIT 60""", (code,key)).fetchall()
                row = db.execute("""SELECT turnover_kis_raw FROM market_cash_flow WHERE trade_date=?
                    AND market_code=? AND slot='16:00' AND phase='closing_preview' AND turnover_basis=?
                    AND turnover_source='KIS_FHKUP03500100'""", (key,code,key)).fetchone()
                if not row or not _number(row[0]) or row[0]<=0 or len(history)!=60:
                    continue
                if not all(_number(r[1]) and r[1]>0 for r in history):
                    continue
                close = db.execute("""SELECT close FROM intraday_index_bars WHERE trade_date=?
                    AND index_code=? AND bar_time='15:30'""", (key,code)).fetchone()
                change = None
                if close and _number(close[0]) and close[0]>0 and _number(history[0][2]) and history[0][2]>0:
                    change = round(100*(close[0]/history[0][2]-1),2)
                result.append(dict(name=name, multiple=round(row[0]*60/sum(r[1] for r in history),2),change=change))
    except sqlite3.Error:
        return []
    return result


def load_summary(day, slot, state_root=Path("/var/lib"), sync_root=Path("/home/ubuntu/scanner-docs-sync"),
                 market_db=Path("/home/ubuntu/my-stock-scanner/stock_data.db")):
    date = day.isoformat()
    if is_krx_closed(day):
        return {"date": date, "slot": slot, "available": False, "holiday": True}
    packet = _matching_row(sync_root / "close-analysis.sqlite3",
                          "SELECT payload FROM private_analysis_slots WHERE trade_date=? AND slot=?", (date, slot))
    journal = _matching_row(state_root / "scanner-automatic-journal/decisions.sqlite3",
                           "SELECT snapshot FROM decisions WHERE day=?", (date,)) if slot == "16:00" else {}
    gpt = _gpt_report(sync_root / "public-market-summaries" / f"{date}-{slot.replace(':', '')}.json", date, slot)
    market_record = _matching_row(market_db,
        "SELECT derived_evidence_json FROM market_betting_runs WHERE target_trade_date=? AND evaluated_at_kst=? LIMIT 1",
        (date, (packet.get("market") or {}).get("evaluated_at_kst")))
    feature = (market_record.get("bundle") or {}).get("market_features") or {}
    market_judgment = _read_market_judgment(
        market_db, date,
        run_id=(packet.get("market") or {}).get("run_id"),
        evaluated_at=(packet.get("market") or {}).get("evaluated_at_kst"),
    )
    external = _read_json(sync_root / "market-external-context" / f"{date}-{slot.replace(':', '')}.json", 8_192)
    summary = project_summary(packet, journal, gpt, day, slot, feature, external, market_judgment=market_judgment)
    if slot == "16:00":
        summary["market_activity"] = market_activity(market_db, day, slot)
        summary["close_display_rank"] = close_display_rank(market_db, day.strftime("%Y%m%d"))
        if summary['close_display_rank']['status'] == 'unavailable' and summary.get('available') and not packet.get('rank_complete'):
            summary['close_display_rank'] = archived_display_rank(packet)
    if slot == "16:00" and summary.get("available"):
        rows, current_rank = read_regular_observations(market_db, day.strftime("%Y%m%d"))
        rank = summary['close_display_rank']
        if rank['status'] == 'kis':
            rows = [r for r in rank['rows'] if r.get('change') is not None]
            current_rank = packet.get('rank_basis') == 'KIS_KRX_RANK'
            summary['rank_basis'] = 'KIS_KRX_RANK'
        verified = current_rank and packet.get("rank_complete") is True
        if not verified:
            summary.update(decision="보류", rank_status="미확정", observations=[])
            if summary["decision_cause"] not in {"quality", "undetermined"}:
                summary["decision_cause"] = "rank"
        allowed = summary["decision"] in {"검토 가능", "선별 검토"}
        late = {s["ticker"]: s.get("late") for s in packet.get("stocks", [])
                if isinstance(s, dict) and s.get("ticker")}
        stocks = {s['ticker']: s for s in packet.get('stocks', []) if isinstance(s, dict) and s.get('ticker')}
        if not verified:
            summary['unranked_observations'] = unranked_observations(stocks)
            summary['rank_recovered_later'] = current_rank
        sectors = group_leaders(rows, verified=verified, allowed=allowed, late_by_ticker=late)
        for sector in sectors:
            for leader in sector['representatives']:
                leader['close_check'] = regular_stock_check(stocks.get(leader['ticker']) or {},
                                                           rank_verified=verified, market_allowed=allowed)
        # Pending rank snapshots have shorter retention than the journal. Use only
        # same-capture recorded stocks, without inventing returns or sector breadth.
        archived = []
        if not sectors and journal.get('day') == date and journal.get('captured') == summary['captured']:
            for row in (journal.get('stocks') or [])[:3]:
                if not isinstance(row, dict) or not _text(row.get('name'), 32):
                    continue
                archived.append({'name': _text(row['name'], 32), 'change': None,
                                 'close_check': regular_stock_check(row, rank_verified=verified,
                                                                    market_allowed=allowed)})
        summary["regular_leaders"] = {"count": len(rows), "verified": verified,
                                      "sectors": sectors, "archived_stocks": archived}
        summary['daily_chart_context'] = read_daily_chart_context(market_db, day, summary['captured'])
        summary['daily_charts'] = read_daily_charts(market_db, day, summary['captured'])
        if verified and allowed:
            summary["eligible_evening"] = [r["ticker"] for r in rows if r.get("ticker") and
                                           isinstance(late.get(r["ticker"]), dict) and
                                           _night_eligible(late[r["ticker"]]) and
                                           regular_stock_check(
                                               stocks[r['ticker']],rank_verified=True,market_allowed=True)['review']]
            summary["evening_regular_evidence"] = {
                ticker: {key: late[ticker][key] for key in ("relative_strength_pp", "close_location_pct", "support_status")}
                for ticker in summary["eligible_evening"] if re.fullmatch(r"[A-Z0-9]{6}", ticker)
            }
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
