// Synthetic D1 read-only test. No production DB, broker keys, accounts, or SQL input.
const events = [];
const headers = {
  'Cache-Control': 'private, no-store',
  'Pragma': 'no-cache',
  'Referrer-Policy': 'no-referrer',
  'X-Robots-Tag': 'noindex, nofollow, noarchive',
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'DENY',
  'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'",
};
const json = (value, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { ...headers, 'Content-Type': 'application/json; charset=utf-8' },
});
const htmlEscape = value => String(value).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const kstNow = () => new Date(Date.now() + 9 * 3600 * 1000).toISOString().replace('Z', '+09:00');

async function authorized(request, url, env) {
  const expected = env.READ_KEY_SHA256 || '';
  const expiry = Date.parse(env.READ_KEY_EXPIRES_AT || '');
  if (!/^[a-f0-9]{64}$/.test(expected) || !Number.isFinite(expiry) || Date.now() >= expiry) return 'unconfigured_or_expired';
  const bearer = request.headers.get('Authorization');
  const keys = url.searchParams.getAll('key');
  if (keys.length > 1 || (bearer && keys.length)) return false;
  const key = bearer?.startsWith('Bearer ') ? bearer.slice(7) : (keys[0] || '');
  if (key.length < 32 || key.length > 128) return false;
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key)));
  const hex = [...digest].map(x => x.toString(16).padStart(2, '0')).join('');
  let difference = 0;
  for (let i = 0; i < 64; i++) difference |= hex.charCodeAt(i) ^ expected.charCodeAt(i);
  return difference === 0;
}

export default {
  async fetch(request, env) {
    // This is an isolate-local safety limit, not a guaranteed account-wide WAF rule.
    const current = Date.now();
    while (events.length && events[0] <= current - 60000) events.shift();
    if (events.length >= 60) return json({ error: 'rate_limit' }, 429);
    events.push(current);
    if (!['GET', 'HEAD'].includes(request.method)) return json({ error: 'read_only' }, 405);
    const url = new URL(request.url);
    if (url.search.length > 1024) return json({ error: 'query_too_long' }, 414);
    if (url.pathname === '/health') return json({ status: 'ok', mode: 'private_synthetic_d1_test', production_db_connected: false });
    const auth = await authorized(request, url, env);
    if (auth === 'unconfigured_or_expired') return json({ error: auth }, 503);
    if (!auth) return json({ error: 'unauthorized' }, 401);
    if (!['/data', '/api/quotes', '/'].includes(url.pathname)) return json({ error: 'not_found' }, 404);
    if (!env.DB) return json({ error: 'snapshot_unavailable' }, 503);
    const number = (name, fallback, min, max) => {
      const raw = url.searchParams.get(name);
      if (raw === null) return fallback;
      if (!/^\d+$/.test(raw)) return null;
      const value = Number(raw);
      return Number.isSafeInteger(value) && value >= min && value <= max ? value : null;
    };
    const limit = number('limit', 3, 1, 3);
    const offset = number('offset', 0, 0, 3);
    const ticker = url.searchParams.get('ticker');
    if (limit === null || offset === null || (ticker !== null && !/^\d{6}$/.test(ticker))) return json({ error: 'invalid_parameters' }, 422);
    try {
      const metaResult = await env.DB.prepare('SELECT name,value FROM metadata').all();
      const metadata = Object.fromEntries(metaResult.results.map(r => [r.name, r.value]));
      if (metadata.data_kind !== 'synthetic') return json({ error: 'synthetic_only' }, 503);
      const where = ticker === null ? '' : ' WHERE ticker=?';
      const params = ticker === null ? [] : [ticker];
      const count = await env.DB.prepare('SELECT COUNT(*) AS total FROM demo_quotes' + where).bind(...params).first();
      const result = await env.DB.prepare('SELECT date,ticker,name,volume FROM demo_quotes' + where + ' ORDER BY ticker LIMIT ? OFFSET ?').bind(...params, limit, offset).all();
      const data = {
        verification_code: metadata.verification_code,
        data_kind: 'synthetic', storage: 'separate_private_d1_sqlite',
        snapshot_created_at_kst: metadata.snapshot_created_at_kst,
        response_generated_at_kst: kstNow(),
        volume_unit: 'shares', null_policy: 'null=missing; zero is a supplied fictional value',
        total: count.total, returned: result.results.length, limit, offset,
        next_offset: offset + result.results.length < count.total ? offset + result.results.length : null,
        rows: result.results,
      };
      if (url.pathname === '/api/quotes') return json(data);
      const body = data.rows.map(row => '<tr>' + [row.date, row.ticker, row.name, row.volume].map(v => '<td>' + htmlEscape(v === null ? '미수집(null)' : v) + '</td>').join('') + '</tr>').join('');
      const html = '<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
        '<title>비밀키 인증 가상 DB 테스트</title><h1>비공개 가상 DB 조회</h1><p>확인 코드: ' + htmlEscape(data.verification_code) + '</p>' +
        '<p>비밀키 인증 후 별도 D1 SQLite 사본에서 읽은 가상 자료입니다. 실제 시세나 매매 추천이 아닙니다.</p>' +
        '<p>거래량 단위: 주. 0과 미수집은 다릅니다.</p><table border="1"><tr><th>기준일</th><th>가상 코드</th><th>가상 종목명</th><th>거래량</th></tr>' + body +
        '</table><p>사본 생성: ' + htmlEscape(data.snapshot_created_at_kst) + '</p><p>응답 생성: ' + htmlEscape(data.response_generated_at_kst) + '</p></html>';
      return new Response(request.method === 'HEAD' ? null : html, { headers: { ...headers, 'Content-Type': 'text/html; charset=utf-8' } });
    } catch {
      // Never return a URL, SQL error, credential, stack, account, or database identifier.
      return json({ error: 'snapshot_unavailable' }, 503);
    }
  },
};
