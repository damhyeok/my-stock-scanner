"""Secret-protected fictional SQLite gateway; no production database access."""
from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from html import escape
import os
from pathlib import Path
import sqlite3
import time
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse


def create_app(db_path=None, token_hash=None, expires_at=None):
    db_path = db_path or os.environ.get('PRIVATE_QUERY_DB','')
    token_hash = token_hash or os.environ.get('PRIVATE_QUERY_TOKEN_SHA256','')
    expires_at = expires_at or os.environ.get('PRIVATE_QUERY_TOKEN_EXPIRES_AT','')
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    calls = deque()

    def configured():
        try:
            expiry = datetime.fromisoformat(expires_at)
            return (len(token_hash)==64 and all(x in '0123456789abcdef' for x in token_hash)
                    and bool(db_path) and expiry.tzinfo is not None
                    and datetime.now(timezone.utc) < expiry)
        except (TypeError, ValueError):
            return False

    @app.middleware('http')
    async def guard(request: Request, call_next):
        def reject(status, code):
            return JSONResponse({'error':code}, status_code=status)
        current = time.monotonic()
        while calls and calls[0] <= current-60:
            calls.popleft()
        if len(calls)>=30:
            response = reject(429,'rate_limit')
            response.headers['Retry-After']='60'
        else:
            calls.append(current)
            if request.method not in {'GET','HEAD'}:
                response = reject(405,'read_only')
                response.headers['Allow']='GET, HEAD'
            elif len(request.url.query)>1024:
                response = reject(414,'query_too_long')
            elif request.url.path == '/health':
                response = await call_next(request)
            elif not configured():
                response = reject(503,'not_configured_or_expired')
            else:
                header = request.headers.get('Authorization','')
                header_key = header[7:] if header.startswith('Bearer ') else None
                keys = request.query_params.getlist('key')
                key = header_key if header_key is not None else (keys[0] if len(keys)==1 else '')
                ambiguous = len(keys)>1 or (header_key is not None and bool(keys))
                valid = (not ambiguous and 32<=len(key)<=128 and
                         hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(),token_hash))
                response = await call_next(request) if valid else reject(401,'unauthorized')
        response.headers.update({'Cache-Control':'private, no-store', 'Pragma':'no-cache',
                                 'Referrer-Policy':'no-referrer', 'X-Robots-Tag':'noindex, nofollow, noarchive',
                                 'X-Content-Type-Options':'nosniff', 'X-Frame-Options':'DENY',
                                 'Content-Security-Policy':"default-src 'none'; frame-ancestors 'none'"})
        return response

    def read_snapshot(limit, offset, ticker):
        if not db_path:
            raise ValueError('Snapshot not configured')
        uri = Path(db_path).resolve().as_uri()+'?mode=ro'
        with sqlite3.connect(uri, uri=True, timeout=2) as db:
            db.execute('PRAGMA query_only=ON')
            metadata = dict(db.execute('SELECT name,value FROM metadata'))
            if metadata.get('data_kind') != 'synthetic':
                raise ValueError('Only synthetic snapshots are permitted in this stage')
            db.row_factory = sqlite3.Row
            where = ' WHERE ticker=?' if ticker is not None else ''
            params = (ticker,) if ticker is not None else ()
            total = db.execute('SELECT COUNT(*) FROM demo_quotes'+where, params).fetchone()[0]
            rows = [dict(row) for row in db.execute('SELECT date,ticker,name,volume FROM demo_quotes'+where+
                    ' ORDER BY ticker LIMIT ? OFFSET ?',params+(limit,offset))]
        return {'verification_code':metadata['verification_code'], 'data_kind':'synthetic',
                'snapshot_created_at_kst':metadata['snapshot_created_at_kst'],
                'response_generated_at_kst':datetime.now(timezone(timedelta(hours=9))).isoformat(),
                'volume_unit':'shares', 'null_policy':'null=missing; zero is a supplied value',
                'total':total, 'returned':len(rows), 'limit':limit, 'offset':offset,
                'next_offset':offset+len(rows) if offset+len(rows)<total else None, 'rows':rows}

    @app.get('/health')
    def health():
        return {'status':'ok', 'mode':'private_synthetic_only', 'credential_active':bool(configured()),
                'production_db_connected':False}

    @app.get('/api/quotes')
    def quotes(limit: int=Query(3, ge=1, le=3), offset: int=Query(0, ge=0, le=3),
               ticker: Optional[str]=Query(None,pattern=r'^\d{6}$')):
        try:
            return read_snapshot(limit,offset,ticker)
        except (sqlite3.Error, ValueError, KeyError):
            return JSONResponse({'error':'snapshot_unavailable'},status_code=503)

    @app.get('/data', response_class=HTMLResponse)
    def table():
        try:
            data=read_snapshot(3,0,None)
        except (sqlite3.Error, ValueError, KeyError):
            return JSONResponse({'error':'snapshot_unavailable'},status_code=503)
        body=''.join('<tr>'+''.join('<td>'+escape('미수집(null)' if value is None else str(value))+'</td>'
                                  for value in row.values())+'</tr>' for row in data['rows'])
        return ('<!doctype html><html lang="ko"><meta charset="utf-8"><title>비공개 가상 DB 테스트</title>'
                '<h1>비공개 가상 DB 조회</h1><p>확인 코드: '+escape(data['verification_code'])+'</p>'
                '<p>인증 후 별도 SQLite 사본에서 읽은 가상 자료입니다. 실제 시세가 아닙니다.</p>'
                '<p>거래량 단위: 주. 0과 미수집은 구분합니다.</p>'
                '<table border="1"><tr><th>기준일</th><th>가상 코드</th><th>가상 종목명</th><th>거래량</th></tr>'+body+
                '</table><p>사본 생성: '+escape(data['snapshot_created_at_kst'])+'</p></html>')
    return app


app=create_app()
