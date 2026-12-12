from contextlib import closing
from datetime import datetime
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from close_analysis_packet import CLOSE_CRON, KST, MARKER, SESSION, TITLE, packet, render, store, sync

DAY = "20261211"
NOW = datetime(2026, 12, 11, 16, 35, tzinfo=KST)


class ClosePacketTests(unittest.TestCase):
    def test_no_fallback_to_intraday_or_stale_run(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE market_betting_runs(target_trade_date, run_id, evaluated_at_kst,
                    market_decision, quality_blocking, session_phase);
                INSERT INTO market_betting_runs VALUES('2026-12-11','early',
                    '2026-12-11T15:47:10+09:00','BLOCK',0,'x');
                CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                    ticker,name,sector,trading_value);
                INSERT INTO daily_stocks VALUES('20261211','15:00','VOLUME_TOP_60','KIS','x',
                    '005930','not-close','sector',500);
            """)
            data = packet(db, DAY, "early", NOW)
            self.assertFalse(data["rank_complete"])
            self.assertEqual(data["stocks"], [])
            self.assertIsNone(data["market"])
            self.assertNotIn("not-close", render(data))
            with self.assertRaises(ValueError):
                packet(db, DAY, "early", NOW.replace(hour=15))

    def test_verified_universe_uses_derived_allowlist(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE krx_close_rank_status(trade_date,status,checked_at_kst);
                INSERT INTO krx_close_rank_status VALUES('20261211','complete','2026-12-11T16:10:00+09:00');
                CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                    ticker,name,sector,trading_value);
                CREATE TABLE late_session_features(trade_date,ticker,version,payload);
            """)
            db.executemany("INSERT INTO daily_stocks VALUES(?,?,?,?,?,?,?,?,?)", [
                (DAY,SESSION,"VOLUME_TOP_60","KIS_KRX_CLOSE_PRE1540",CLOSE_CRON,
                 f"{i:06d}","sample","sector",i)
                for i in range(60)
            ])
            db.execute("INSERT INTO late_session_features VALUES(?,?,?,?)",
                       (DAY, "000059", "late_session_v1",
                        json.dumps({"relative_strength_pp": 0, "raw_secret": "discard_me"})))
            data = packet(db, DAY, None, NOW)
            self.assertTrue(data["rank_complete"])
            self.assertEqual(len(data["stocks"]), 60)
            self.assertEqual(data["stocks"][0]["late"]["relative_strength_pp"], 0)
            self.assertNotIn("discard_me", render(data))
            self.assertNotIn("trading_value", data["stocks"][0])

    def test_packet_storage_is_private_and_once_per_day(self):
        with tempfile.TemporaryDirectory() as temp:
            source, private = Path(temp) / "source.db", Path(temp) / "private.db"
            sqlite3.connect(source).close()
            first = store(source, DAY, None, now=NOW, private_path=private)
            self.assertEqual(first, store(source, DAY, None, now=NOW.replace(minute=40), private_path=private))
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])

    def test_publish_requires_exact_marker_and_revision(self):
        with sqlite3.connect(":memory:") as db:
            data = packet(db, DAY, None, NOW)
        session = Mock()
        doc = dict(documentId="a"*24, title=TITLE, revisionId="revision",
                   body={"content":[{"endIndex":80,"paragraph":{"elements":[
                       {"textRun":{"content":TITLE+"\n"+MARKER+"\nwaiting\n"}}
                   ]}}]})
        session.get.return_value.json.return_value = doc
        self.assertEqual(sync(session, "a"*24, data, commit=False), "would_update")
        session.post.assert_not_called()
        self.assertEqual(sync(session, "a"*24, data, commit=True), "updated")
        self.assertEqual(session.post.call_args.kwargs["json"]["writeControl"],
                         {"requiredRevisionId":"revision"})
        doc["title"] = "other document"
        with self.assertRaises(ValueError):
            sync(session, "a"*24, data, commit=True)
