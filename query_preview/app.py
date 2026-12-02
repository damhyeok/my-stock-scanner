"""Public GET-only connectivity test. No DB, .env, or broker API access."""
from collections import deque
import csv
from datetime import datetime, timedelta, timezone
from html import escape
import io
import time
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

KST = timezone(timedelta(hours=9))
DEMO_DATE = "2026-12-02"
DEMO_COLLECTED = "2026-12-02T15:30:00+09:00"
FIELDS = {
    "date": {"type": "string", "unit": "KST date", "description": "가상 기준일, YYYY-MM-DD"},
    "ticker": {"type": "string", "unit": None, "description": "실제 종목이 아닌 6자리 가상 코드"},
    "name": {"type": "string", "unit": None, "description": "가상 종목명"},
    "close": {"type": "number|null", "unit": "KRW", "description": "가상 종가, null은 결측"},
    "change_rate": {"type": "number|null", "unit": "%", "description": "가상 전일 대비 등락률, 2.5는 +2.5%"},
    "volume": {"type": "integer|null", "unit": "shares", "description": "가상 거래량, 0과 결측은 다름"},
}
ROWS = (
    dict(date=DEMO_DATE, ticker="900001", name="가상테스트 A", close=10000, change_rate=2.5, volume=1200),
    dict(date=DEMO_DATE, ticker="900002", name="가상테스트 B", close=20000, change_rate=-1.0, volume=0),
    dict(date=DEMO_DATE, ticker="900003", name="가상테스트 C", close=None, change_rate=None, volume=None),
)


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


class GlobalReadLimit:
    """A shared rolling limit, independent of spoofable proxy/IP headers."""
    def __init__(self, limit=60, window=60, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.events = deque()

    def allow(self):
        current = self.clock()
        while self.events and self.events[0] <= current-self.window:
            self.events.popleft()
        if len(self.events) >= self.limit:
            return False
        self.events.append(current)
        return True


def create_app():
    app = FastAPI(title="Stock scanner synthetic connectivity preview", docs_url=None, redoc_url=None)
    gate = GlobalReadLimit()

    @app.middleware("http")
    async def safety(request: Request, call_next):
        if request.method not in {"GET", "HEAD"}:
            return JSONResponse({"error": "read_only"}, status_code=405, headers={"Allow": "GET, HEAD"})
        if len(request.url.query) > 1024:
            return JSONResponse({"error": "query_too_long"}, status_code=414)
        if not gate.allow():
            return JSONResponse({"error": "rate_limit", "limit": "60 requests/minute, shared"}, status_code=429, headers={"Retry-After": "60"})
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Data-Mode": "synthetic", "X-Frame-Options": "DENY"})
        return response

    @app.get("/api/health")
    def health():
        return {"status": "ok", "mode": "synthetic_only", "production_db_connected": False,
                "broker_api_connected": False, "generated_at_kst": now()}

    @app.get("/api/schema")
    def schema():
        return {"schema_version": 1, "data_kind": "synthetic", "timezone": "Asia/Seoul",
                "description": "연결 시험 전용. 실제 주식 데이터나 매매 신호가 아닙니다.",
                "columns": FIELDS, "null_policy": "null=missing; zero is a real demo value; CSV missing cells are empty",
                "pagination": {"maximum_limit": 3, "offset": "zero-based"},
                "collected_at_kst": "가상 데이터에 부여한 고정 시각이며 실제 수집 기록이 아님",
                "generated_at_kst": "실제 API 응답 생성 시각"}

    @app.get("/api/dates")
    def dates():
        return {"data_kind": "synthetic", "dates": [DEMO_DATE], "generated_at_kst": now()}

    @app.get("/api/demo")
    def demo(limit: int = Query(3, ge=1, le=3), offset: int = Query(0, ge=0, le=3),
             ticker: Optional[str] = Query(None, pattern=r"^\d{6}$"),
             date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
             format: str = Query("json", pattern="^(json|csv)$")):
        selected = [r for r in ROWS if (ticker is None or r["ticker"] == ticker) and (date is None or r["date"] == date)]
        page = selected[offset:offset+limit]
        if format == "csv":
            content = io.StringIO(newline="")
            writer = csv.DictWriter(content, fieldnames=list(FIELDS))
            writer.writeheader(); writer.writerows(page)
            return Response(content.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"X-Data-Kind": "synthetic", "X-Total-Count": str(len(selected))})
        return {"data_kind": "synthetic", "warning": "가상 자료입니다. 실제 시세·투자판단에 사용하지 마세요.",
                "collected_at_kst": DEMO_COLLECTED, "collection_time_is_synthetic": True,
                "generated_at_kst": now(), "total": len(selected), "returned": len(page),
                "limit": limit, "offset": offset,
                "next_offset": offset+len(page) if offset+len(page)<len(selected) else None,
                "columns": FIELDS, "rows": page}

    @app.get("/", response_class=HTMLResponse)
    @app.get("/demo", response_class=HTMLResponse)
    def table():
        body = "".join("<tr>"+"".join("<td>"+escape("미수집(null)" if row[k] is None else str(row[k]))+"</td>" for k in FIELDS)+"</tr>" for row in ROWS)
        return ('<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Stock scanner public connectivity test</title><h1>주식 스캐너 연결 테스트</h1>'
                '<p><strong>가상 데이터 3행입니다. 실제 종목·시세가 아닙니다. 실제 DB와 연결되지 않았습니다.</strong></p>'
                '<p>확인 코드: SCANNER-DEMO-V1 / 기준일: '+DEMO_DATE+'</p>'
                '<p>가상 수집 시각: '+DEMO_COLLECTED+' / 실제 응답 생성 시각: '+now()+'</p>'
                '<p>close: 원 / change_rate: % / volume: 주. 0과 미수집은 구분합니다.</p>'
                '<div style="overflow-x:auto"><table border="1"><thead><tr>'+
                ''.join('<th>'+escape(k)+'</th>' for k in FIELDS)+'</tr></thead><tbody>'+body+'</tbody></table></div>'
                '<p><a href="/api/demo">JSON</a> | <a href="/api/demo?format=csv">CSV</a> | '
                '<a href="/api/schema">컬럼 설명</a> | <a href="/api/dates">날짜</a> | <a href="/api/health">상태</a></p>'
                '<p>이 테스트만으로 전체 DB 자동 조회·백테스트 기능이 검증되지는 않습니다.</p></html>')
    return app


app = create_app()
