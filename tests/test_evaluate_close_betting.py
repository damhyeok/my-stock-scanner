import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.evaluate_close_betting import evaluate


class EvaluateCloseBettingTest(unittest.TestCase):
    def test_cutoff_zero_pick_cash_and_missing_next_day_accounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            db = sqlite3.connect(db_path)
            db.executescript("""
                CREATE TABLE model_ohlcv_daily(date TEXT, ticker TEXT, open REAL, high REAL, low REAL, close REAL);
                CREATE TABLE daily_stocks(date TEXT, session TEXT, category TEXT, ticker TEXT, trading_value REAL, fluctuation_rate REAL);
                CREATE TABLE close_bet_scans(trade_date TEXT, session TEXT, ticker TEXT, grade TEXT, scanned_at_kst TEXT);
                CREATE TABLE market_index_daily(index_code TEXT, trade_date TEXT, open REAL, close REAL);
                -- 4 trading days (Mon-Thu): 3 evaluable days + 1 next-day exit
                INSERT INTO model_ohlcv_daily VALUES
                    ('20261207','000001',100,105,98,100),
                    ('20261208','000001',103,106,99,102),
                    ('20261209','000001',102,104,97,100),
                    ('20261210','000001',101,103,99,101),
                    ('20261207','000002',100,102,99,100);
                -- 000002 has no 20261208 row (simulates suspension / missing next-day bar)
                INSERT INTO daily_stocks VALUES
                    ('20261207','장중(14:50)','VOLUME_TOP_60','000001',200000000000,5.0),
                    ('20261207','장중(14:50)','VOLUME_TOP_60','000002',100000000000,3.0),
                    ('20261208','장중(14:50)','VOLUME_TOP_60','000001',200000000000,2.0),
                    ('20261209','장중(14:50)','VOLUME_TOP_60','000001',100000000000,1.0);
                -- Day 1: valid scan; Day 2: valid scan; Day 3: scan after 15:20 (must be excluded!)
                INSERT INTO close_bet_scans VALUES
                    ('20261207','장중(14:50)','000001','A','2026-12-07T14:55:00+09:00'),
                    ('20261208','장중(14:50)','000001','B','2026-12-08T14:55:00+09:00'),
                    ('20261209','장중(14:50)','000001','A','2026-12-09T16:05:00+09:00');
            """)
            db.commit()
            db.close()

            res = evaluate(db_path)
            # 20261209 excluded because scan was after 15:20 -> 2 valid intersection days
            self.assertEqual(res["intersection_days"], 2)
            # Benchmark TOP60 includes missing 000002 on day 1 -> missing_next_count == 1
            b_all = res["strategies"]["benchmark_top60_1450"]["all"]["cost_030"]
            self.assertEqual(b_all["missing_next_count"], 1)
            self.assertGreater(b_all["missing_rate_pct"], 0.0)
            # Grade A/S has 1 pick on Day 1 and 0 picks on Day 2 (0-pick cash day included!)
            g_all = res["strategies"]["scanner_1450_grade_A_S"]["all"]["cost_030"]
            self.assertEqual(g_all["days"], 2)
            self.assertEqual(g_all["active_days"], 1)


if __name__ == "__main__":
    unittest.main()
