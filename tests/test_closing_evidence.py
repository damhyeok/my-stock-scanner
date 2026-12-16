from contextlib import closing
from datetime import datetime
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest

from close_analysis_packet import CLOSE_CRON, KST, SESSION, latest, render, store, store_close_recovery
from closing_evidence import verified_universe


class ClosingEvidenceTest(unittest.TestCase):
    def test_partial_universe_excludes_unverified_candidate(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
              CREATE TABLE krx_close_rank_status(trade_date,status);
              INSERT INTO krx_close_rank_status VALUES('20261216','incomplete');
              CREATE TABLE krx_close_pending(trade_date,payload);
              CREATE TABLE daily_stocks(date,ticker,sector,collected_at_kst);
            """)
            frozen = {"candidates": [{"ticker": "005930", "name": "A"}, {"ticker": "000660", "name": "B"}],
                      "snapshots": {"005930": {"close": 100, "trading_value": 200}, "000660": None}}
            db.execute("INSERT INTO krx_close_pending VALUES(?,?)", ("20261216", json.dumps(frozen)))
            rows, complete = verified_universe(db, "20261216")
            self.assertFalse(complete)
            self.assertEqual([row["ticker"] for row in rows], ["005930"])

    def test_recovered_close_preserves_original_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, private = Path(tmp) / "source.db", Path(tmp) / "private.db"
            with closing(sqlite3.connect(source)) as db, db:
                db.executescript("""
                    CREATE TABLE krx_close_rank_status(trade_date,status,checked_at_kst);
                    INSERT INTO krx_close_rank_status VALUES('20261216','incomplete',NULL);
                    CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                        ticker,name,sector,trading_value,collected_at_kst);
                """)
            early = datetime(2026, 12, 16, 16, 35, tzinfo=KST)
            store(source, "20261216", None, now=early, private_path=private)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE krx_close_rank_status SET status='complete'")
                db.executemany("INSERT INTO daily_stocks VALUES(?,?,?,?,?,?,?,?,?,?)", [
                    ("20261216", SESSION, "VOLUME_TOP_60", "KIS_KRX_CLOSE_PRE1540", CLOSE_CRON,
                     f"{i:06d}", "name", "sector", i, "2026-12-16 20:50:00") for i in range(60)])
            self.assertTrue(store_close_recovery(source, "20261216", private_path=private,
                                                now=early.replace(hour=21)))
            with closing(sqlite3.connect(private)) as db:
                data = latest(db, "2026-12-16")
            self.assertTrue(data["rank_complete"])
            self.assertEqual(len(data["stocks"]), 60)
            self.assertEqual(data["history"][-1]["rank"], "미완료")
            self.assertIn("16시 당시에는 미완료", render(data))
