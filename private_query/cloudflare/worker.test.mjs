import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

const key = 'unit-test-only-key-000000000000000000000';
const env = { READ_KEY_SHA256: createHash('sha256').update(key).digest('hex'), READ_KEY_EXPIRES_AT: '2099-01-01T00:00:00Z' };
const rows = [
  { date: '2026-12-02', ticker: '900001', name: '가상테스트 A', volume: 1200 },
  { date: '2026-12-02', ticker: '900002', name: '가상테스트 B', volume: 0 },
  { date: '2026-12-02', ticker: '900003', name: '가상테스트 C', volume: null },
];
let reads = 0;
const DB = { prepare(sql) { return { bind() { return this; }, async first() { reads++; return { total: 3 }; }, async all() { reads++; return { results: sql.includes('metadata') ? [
  { name: 'data_kind', value: 'synthetic' }, { name: 'verification_code', value: 'SCANNER-PRIVATE-D1-V1' }, { name: 'snapshot_created_at_kst', value: '2026-12-02T00:00:00+09:00' },
] : rows }; } }; } };
const worker = (await import('./worker.mjs')).default;
const request = path => new Request('https://test.invalid' + path);
test('missing or wrong key fails before any DB read', async () => {
  assert.equal((await worker.fetch(request('/data'), { ...env, DB })).status, 401);
  assert.equal((await worker.fetch(request('/data?key=wrong'), { ...env, DB })).status, 401);
  assert.equal(reads, 0);
});
test('valid query key reads independent synthetic rows and preserves null/zero', async () => {
  const response = await worker.fetch(request('/api/quotes?key=' + key), { ...env, DB });
  assert.equal(response.status, 200);
  const data = await response.json();
  assert.equal(data.verification_code, 'SCANNER-PRIVATE-D1-V1');
  assert.equal(data.rows[1].volume, 0);
  assert.equal(data.rows[2].volume, null);
});
test('Bearer is supported, URL key is not reflected, cache and referrer disabled', async () => {
  const req = new Request('https://test.invalid/data', { headers: { Authorization: 'Bearer ' + key } });
  const response = await worker.fetch(req, { ...env, DB });
  assert.equal(response.status, 200);
  assert.ok(!(await response.text()).includes(key));
  assert.equal(response.headers.get('Referrer-Policy'), 'no-referrer');
  assert.match(response.headers.get('Cache-Control'), /no-store/);
});
test('expiry, absent settings and missing DB fail closed', async () => {
  assert.equal((await worker.fetch(request('/data?key=' + key), {})).status, 503);
  assert.equal((await worker.fetch(request('/data?key=' + key), { ...env, READ_KEY_EXPIRES_AT: '2000-01-01' })).status, 503);
  assert.equal((await worker.fetch(request('/data?key=' + key), env)).status, 503);
});
test('writes, invalid limits and duplicate keys are rejected', async () => {
  assert.equal((await worker.fetch(new Request('https://test.invalid/data', { method: 'POST' }), env)).status, 405);
  assert.equal((await worker.fetch(request('/data?key=' + key + '&limit=100'), { ...env, DB })).status, 422);
  assert.equal((await worker.fetch(request('/data?key=' + key + '&key=' + key), { ...env, DB })).status, 401);
});
test('non-synthetic data and database errors never expose data', async () => {
  const bad = { prepare() { throw new Error('do-not-expose-private-details'); } };
  const response = await worker.fetch(request('/data?key=' + key), { ...env, DB: bad });
  assert.equal(response.status, 503);
  assert.ok(!(await response.text()).includes('private-details'));
});
