import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime

from market_calendar import KST
from news_discovery import init_discovery
from overnight_context import WATCHLIST, news_window, next_open, scheduled_events


class OvernightContextTests(unittest.TestCase):
    def test_weekend_holidays_and_event_timezone(self):
        self.assertEqual(next_open(date(2026, 12, 11)).date(), date(2026, 12, 14))
        self.assertEqual(next_open(date(2026, 12, 24)).date(), date(2026, 12, 28))
        self.assertIsNone(next_open(date(2026, 12, 30)))
        config = json.loads(WATCHLIST.read_text(encoding="utf-8"))
        result = scheduled_events(config, datetime(2026, 12, 17, 16, tzinfo=KST),
                                  next_open(date(2026, 12, 17)))
        self.assertEqual([(x["id"], x["scheduled_at_kst"]) for x in result["overnight"]],
                         [("mu-2027q1-call", "2026-12-18T06:30+09:00")])
        self.assertEqual(scheduled_events(config, datetime(2026, 12, 11, 16, tzinfo=KST),
                                           next_open(date(2026, 12, 11)))["status"], "no_calendar_as_of")

    def test_five_sessions_and_no_future_or_late_discovery(self):
        with closing(sqlite3.connect(":memory:")) as c:
            c.row_factory = sqlite3.Row
            c.execute("CREATE TABLE market_index_daily(index_code,trade_date)")
            c.executemany("INSERT INTO market_index_daily VALUES('0001',?)",
                          [(d,) for d in ("20261204", "20261207", "20261208", "20261209", "20261210", "20261211")])
            init_discovery(c)
            c.executemany("INSERT INTO news_discovery_articles VALUES(?,?,?,?,?,?,?,?,?)", [
                (key, "005930", "삼성전자", "반도체", "삼성전자 공급계약 체결",
                 "https://example.com/" + key, "매체 " + key, pub, seen)
                for key, pub, seen in [
                    ("a", "2026-12-06 12:00:00", "2026-12-07 09:20:00"),
                    ("b", "2026-12-07 11:00:00", "2026-12-07 12:01:00"),
                    ("future", "2026-12-11 22:00:00", "2026-12-11 15:00:00"),
                    ("late", "2026-12-11 15:00:00", "2026-12-11 17:00:00"),
                    ("old", "2026-12-04 12:00:00", "2026-12-04 12:30:00"),
                ]])
            result = news_window(c, "20261211", "2026-12-11 16:00:00")
        self.assertEqual(result["source_articles"], 2)
        self.assertEqual(len(result["trading_dates"]), 5)
        self.assertEqual(result["items"][0]["first_seen"], "2026-12-07 09:20:00")
        self.assertEqual(result["items"][0]["verification"], "headline_only")
        self.assertTrue(result["items"][0]["possible_repeat_coverage"])
