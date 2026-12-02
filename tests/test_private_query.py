from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from fastapi.testclient import TestClient
from private_query.app import create_app
from private_query.snapshot import initialize


class PrivateQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.directory=Path(self.temp.name)
        self.result=initialize(self.directory)
        self.key=(self.directory/'access-token').read_text().strip()
        self.expiry=self.result['expires_at_kst']
        self.digest=hashlib.sha256(self.key.encode()).hexdigest()
        self.client=TestClient(create_app(str(self.directory/'demo.db'), self.digest, self.expiry))

    def tearDown(self):
        self.temp.cleanup()

    def test_no_key_wrong_key_and_duplicate_are_denied(self):
        for url in ['/api/quotes','/data?key=incorrect','/data?key='+self.key+'&key='+self.key]:
            response=self.client.get(url)
            self.assertEqual(response.status_code,401)
            self.assertNotIn(self.key,response.text)
            self.assertNotIn('가상테스트',response.text)

    def test_query_key_and_bearer_can_read_the_snapshot(self):
        response=self.client.get('/api/quotes?key='+self.key)
        data=response.json()
        self.assertEqual(response.status_code,200)
        self.assertEqual(data['rows'][1]['volume'],0)
        self.assertIsNone(data['rows'][2]['volume'])
        self.assertEqual(data['verification_code'],'SCANNER-PRIVATE-DEMO-V1')
        self.assertIn('SCANNER-PRIVATE-DEMO-V1',self.client.get('/data',headers={'Authorization':'Bearer '+self.key}).text)

    def test_expired_and_missing_configuration_fail_closed(self):
        expired=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        for client in [TestClient(create_app('', '', '')), TestClient(create_app(str(self.directory/'demo.db'),self.digest,expired))]:
            self.assertEqual(client.get('/data?key='+self.key).status_code,503)

    def test_write_private_paths_and_arbitrary_sql_unavailable(self):
        self.assertEqual(self.client.post('/data?key='+self.key).status_code,405)
        self.assertEqual(self.client.get('/.env?key='+self.key).status_code,404)
        self.assertEqual(self.client.get('/api/quotes?key='+self.key+'&ticker=900002').json()['returned'],1)
        self.assertEqual(self.client.get('/api/quotes?key='+self.key+'&limit=100').status_code,422)
        with sqlite3.connect((self.directory/'demo.db').as_uri()+'?mode=ro',uri=True) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('DELETE FROM demo_quotes')

    def test_response_does_not_reflect_key_and_disables_cache(self):
        response=self.client.get('/data?key='+self.key)
        self.assertNotIn(self.key,response.text)
        self.assertEqual(response.headers['Referrer-Policy'],'no-referrer')
        self.assertIn('no-store',response.headers['Cache-Control'])
        self.assertIn('noindex',response.headers['X-Robots-Tag'])

    def test_credentials_not_printed_or_overwritten(self):
        self.assertNotIn(self.key,json.dumps(self.result))
        with self.assertRaises(ValueError):
            initialize(self.directory)
        self.assertEqual((self.directory/'access-token').read_text().strip(),self.key)

    def test_non_synthetic_snapshot_is_rejected(self):
        with sqlite3.connect(str(self.directory/'demo.db')) as db:
            db.execute("UPDATE metadata SET value='real' WHERE name='data_kind'")
        response=self.client.get('/data?key='+self.key)
        self.assertEqual(response.status_code,503)
        self.assertNotIn(str(self.directory),response.text)
