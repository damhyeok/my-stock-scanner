import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

from model_schema import init_model_tables
from stock_daily_history import MIN_CAP, collect_from_db, read_adjusted_history


class StockDailyHistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        init_model_tables(self.path)
        end = date(2026, 12, 9)
        self.dates = [(end - timedelta(days=i)).strftime("%Y%m%d") for i in range(119, -1, -1)]
        self.day = self.dates[-1]
        self.stamp = self.day + "T18:30:00+09:00"
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE market_index_daily (index_code TEXT, trade_date TEXT)")
            c.executemany("INSERT INTO market_index_daily VALUES ('0001',?)", [(d,) for d in self.dates])
            c.executemany(
                "INSERT INTO model_ohlcv_daily (date,ticker,open,high,low,close,source,universe_type) "
                "VALUES (?,'000001',100,110,90,105,'KIS_DAILY_ITEM_CHARTPRICE','existing')",
                [(d,) for d in self.dates[:-1]],
            )
        self.api = Mock()
        self.api.fetch_market_cap_universe.return_value = [
            dict(ticker=f"{i:06d}", name=f"Name {i}", market_cap=MIN_CAP, current_price=100,
                 listed_shares=5_000_000_000) for i in range(1, 251)
        ]

    def test_uses_existing_history_and_only_fills_missing_dates(self):
        self.api.fetch_bars.return_value = {self.day: (100, 110, 90, 105, 0, None)}
        result = collect_from_db(self.path, self.api, self.day, self.stamp, max_fetches=1)
        self.api.fetch_bars.assert_called_once_with("000001", self.day, self.day)
        self.assertEqual((result["inserted"], result["deferred"]), (1, 249))
        rows = read_adjusted_history(self.path, "000001", self.dates[0], self.day)
        self.assertEqual(len(rows), 120)
        self.assertEqual((rows[-1]["volume"], rows[-1]["trading_value"]), (0, None))
        result = collect_from_db(self.path, self.api, self.day, self.stamp, max_fetches=0)
        self.assertEqual((result["inserted"], result["reused_tickers"]), (0, 1))
        self.api.fetch_market_cap_universe.assert_called_once_with(min_market_cap=MIN_CAP)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_ohlcv_daily").fetchone()[0], 119)

    def test_missing_index_date_does_not_publish_a_universe(self):
        with self.assertRaisesRegex(RuntimeError, "waits for confirmed"):
            collect_from_db(self.path, self.api, "20261210", self.stamp)
        self.api.fetch_market_cap_universe.assert_not_called()
