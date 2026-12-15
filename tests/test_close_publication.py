from contextlib import closing
from datetime import timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from crawler import StockCrawler
from dashboard_session_display import build_dashboard_sessions
from krx_close_snapshot import CloseRankingIncomplete


class ClosingPublicationTest(unittest.TestCase):
    def test_incomplete_close_is_a_session_without_any_fake_stock_rows(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE daily_stocks(date,session);
                INSERT INTO daily_stocks VALUES ('20261215','장중(14:50)');
                CREATE TABLE krx_close_rank_status(trade_date,status);
                INSERT INTO krx_close_rank_status VALUES ('20261215','incomplete');
            """)
            rows = build_dashboard_sessions(db).to_dict("records")
            self.assertEqual(rows[0]["session"], "정규장(16:00)")
            self.assertEqual(rows[0]["rank_status"], "incomplete")
            self.assertEqual(db.execute("SELECT count(*) FROM daily_stocks").fetchone()[0], 1)
            db.execute("INSERT INTO daily_stocks VALUES ('20261215','정규장(16:00)')")
            self.assertEqual(len(build_dashboard_sessions(db)), 2)

    def test_deferred_recovery_uses_original_universe_and_cached_closes(self):
        with tempfile.TemporaryDirectory() as folder:
            crawler = StockCrawler.__new__(StockCrawler)
            crawler.db_path = str(Path(folder) / "stock.db")
            crawler.target_date = "20261215"
            crawler.kst = timezone(timedelta(hours=9))
            crawler.kis_app_key = ""
            crawler.kis_app_secret = ""
            crawler._get_session_name = Mock(return_value="정규장(16:00)")
            crawler._save_rows = Mock()
            crawler._get_regular_close_snapshot = Mock(return_value={"close": 110, "trading_value": 900})
            with closing(sqlite3.connect(crawler.db_path)) as db, db:
                db.execute("CREATE TABLE daily_stocks(date,ticker,sector,collected_at_kst)")
            candidates = [dict(ticker=f"{i:06d}", name=f"test{i}", trading_value=1000, market_cap=10000,
                               close=100, prdy_vrss=0, prdy_vrss_sign="3") for i in range(60)]
            snapshots = {row["ticker"]: {"close": 105, "trading_value": 800} for row in candidates[1:]}
            crawler.save_pending_close_ranking(candidates, snapshots)
            crawler.save_close_rank_status("incomplete")
            with patch("crawler.time.sleep"):
                self.assertTrue(crawler.recover_close_ranking())
                self.assertFalse(crawler.recover_close_ranking())
            self.assertEqual(crawler._get_regular_close_snapshot.call_count, 1)
            frame = crawler._save_rows.call_args.args[1]
            self.assertEqual(len(frame), 60)
            self.assertEqual(frame.iloc[0]["ticker"], "000000")
            self.assertTrue(frame["volume"].isna().all())
            with closing(sqlite3.connect(crawler.db_path)) as db:
                self.assertEqual(db.execute("SELECT status,reason FROM krx_close_rank_status").fetchone(),
                                 ("complete", "delayed_recovery"))
