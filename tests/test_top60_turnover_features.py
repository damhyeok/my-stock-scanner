import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from index_daily_history import KST
from top60_turnover_features import THRESHOLD_KRW, calculate, capture_minutes, run


class TurnoverTests(unittest.TestCase):
    def test_threshold_and_same_20_sessions(self):
        self.assertEqual(calculate(THRESHOLD_KRW, [THRESHOLD_KRW // 2] * 20),
                         (True, float(THRESHOLD_KRW // 2), 2.0))
        self.assertEqual(calculate(THRESHOLD_KRW - 1, [1] * 19), (False, None, None))
        self.assertEqual(calculate(None, [1] * 20), (None, None, None))
        self.assertEqual(calculate(0, [0] * 20), (False, 0.0, None))

    def test_only_dated_closed_minute_is_retained(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            capture_minutes(conn, "20261211", "005930", {
                "09:29": {"stck_bsop_date": "20261211", "acml_tr_pbmn": "0"},
                "09:49": {"stck_bsop_date": "20261210", "acml_tr_pbmn": "999"},
                "10:49": {"stck_bsop_date": "20261211", "acml_tr_pbmn": "999"},
            }, "2026-12-11 09:50:10")
            self.assertEqual(conn.execute("SELECT bar_time,kis_turnover_krw FROM stock_turnover_minutes").fetchall(),
                             [("09:29", 0)])

    def test_no_rank_snapshot_fallback_and_no_claim_of_regular_only(self):
        now = datetime(2026, 12, 11, 16, 10, tzinfo=KST)
        day = now.strftime("%Y%m%d")
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "history.db"
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("CREATE TABLE daily_stocks(date,session,ticker,name,close,trading_value,data_source,category)")
                conn.executemany("INSERT INTO daily_stocks VALUES(?,?,?,?,?,?,?,?)", [
                    (day, "장중(14:50)", f"{i:06d}", "Stock", 1000, THRESHOLD_KRW,
                     "KIS", "VOLUME_TOP_60") for i in range(60)])
                conn.execute("CREATE TABLE market_index_daily(index_code,trade_date)")
                conn.executemany("INSERT INTO market_index_daily VALUES('0001',?)", [
                    ((now - timedelta(days=i)).strftime("%Y%m%d"),) for i in range(1, 21)])
                capture_minutes(conn, day, "000000", {"14:49": {
                    "stck_bsop_date": day, "acml_tr_pbmn": str(THRESHOLD_KRW)}}, "2026-12-11 14:51:00")
            report = run(db, day, "장중(14:50)", save=True, now=now)
            self.assertEqual(report["kis_turnover_available"], 1)
            self.assertEqual(report["comparable_20_day_multiples"], 0)
            first = next(row for row in report["rows"] if row["ticker"] == "000000")
            self.assertTrue(first["kis_reached_1500eok"])
            self.assertIsNone(first["regular_only_reached_1500eok"])
            self.assertIsNone(next(row for row in report["rows"] if row["ticker"] == "000001")["kis_turnover_krw"])
            self.assertEqual(run(db, day, "정규장(16:00)", now=now)["status"], "missing_or_incomplete_top60")
