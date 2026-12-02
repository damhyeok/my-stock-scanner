import csv
import io
import json
from pathlib import Path
import unittest
from fastapi.testclient import TestClient
from query_preview.app import create_app, GlobalReadLimit


class QueryPreviewTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app())

    def test_synthetic_only_and_timestamp_metadata(self):
        health = self.client.get('/api/health').json()
        self.assertFalse(health['production_db_connected'])
        self.assertFalse(health['broker_api_connected'])
        data = self.client.get('/api/demo').json()
        self.assertEqual(data['total'], 3)
        self.assertTrue(data['collection_time_is_synthetic'])
        self.assertIn('+09:00', data['generated_at_kst'])
        self.assertEqual(data['rows'][1]['volume'], 0)
        self.assertIsNone(data['rows'][2]['volume'])
        self.assertIsInstance(data['rows'][0]['ticker'], str)

    def test_pages_filters_and_invalid_limits(self):
        first = self.client.get('/api/demo?limit=1').json()
        self.assertEqual(first['next_offset'], 1)
        self.assertEqual(self.client.get('/api/demo?offset=1&limit=1').json()['rows'][0]['ticker'], '900002')
        self.assertEqual(self.client.get('/api/demo?ticker=900003').json()['returned'], 1)
        self.assertEqual(self.client.get('/api/demo?date=2026-01-01').json()['returned'], 0)
        for query in ['limit=1000','offset=-1','ticker=../../.env','format=xml']:
            self.assertEqual(self.client.get('/api/demo?'+query).status_code, 422)

    def test_html_csv_and_schema(self):
        self.assertIn('SCANNER-DEMO-V1', self.client.get('/demo').text)
        rows = list(csv.DictReader(io.StringIO(self.client.get('/api/demo?format=csv').text)))
        self.assertEqual(rows[1]['volume'], '0')
        self.assertEqual(rows[2]['volume'], '')
        self.assertEqual(self.client.get('/api/schema').json()['columns']['close']['unit'], 'KRW')

    def test_no_write_or_private_routes(self):
        self.assertEqual(self.client.post('/api/demo').status_code, 405)
        for path in ['/api/stock','/.env','/stock_data.db','/api/history']:
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get('/demo').headers['Cache-Control'], 'no-store')

    def test_rolling_shared_limit(self):
        clock = [0]
        gate = GlobalReadLimit(limit=2, clock=lambda: clock[0])
        self.assertTrue(gate.allow()); self.assertTrue(gate.allow())
        self.assertFalse(gate.allow())
        clock[0] = 60
        self.assertTrue(gate.allow())

    def test_fixed_https_snapshot_is_only_synthetic(self):
        root = Path(__file__).resolve().parents[1]
        public = root / 'query_preview' / 'public'
        self.assertEqual({p.name for p in public.iterdir()}, {'index.html', 'demo.json', '.nojekyll'})
        data = json.loads((public / 'demo.json').read_text(encoding='utf-8'))
        self.assertFalse(data['production_db_connected'])
        self.assertEqual(data['delivery_mode'], 'static_snapshot_not_live_api')
        self.assertEqual(data['rows'][1]['volume'], 0)
        self.assertIsNone(data['rows'][2]['volume'])
        html = (public / 'index.html').read_text(encoding='utf-8')
        self.assertIn(data['verification_code'], html)
        for row in data['rows']:
            self.assertIn(row['name'], html)
            self.assertIn(row['ticker'], html)
        workflow = (root / '.github/workflows/publish-query-preview.yml').read_text(encoding='utf-8')
        self.assertIn('path: query_preview/public', workflow)

    def test_http_rate_limit_and_query_size(self):
        self.assertEqual(self.client.get('/demo?x='+'a'*1100).status_code, 414)
        for _ in range(60):
            self.assertEqual(self.client.get('/api/health').status_code, 200)
        self.assertEqual(self.client.get('/api/health').status_code, 429)
