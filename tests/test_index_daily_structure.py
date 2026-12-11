import math
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from index_daily_structure import analyze, run


def series(slope=0, last=None):
    data = []
    for i in range(61):
        d = date(2026, 9, 1) + timedelta(days=i)
        price = 1000 + slope * i + 15 * math.sin(i * math.tau / 12)
        if i == 60 and last is not None:
            price = last
        data.append(dict(trade_date=d.strftime("%Y%m%d"), open=price, close=price,
                         high=price + 3, low=price - 3))
    return data


class IndexStructureTest(unittest.TestCase):
    def test_separates_rising_falling_flat_and_no_clear_structure(self):
        self.assertEqual(analyze(series(4))["structure"], "ascending_channel")
        self.assertEqual(analyze(series(-4))["structure"], "descending_channel")
        self.assertEqual(analyze(series())["structure"], "box")
        self.assertIsNone(analyze(series())["nearby_support_zone"])
        self.assertLess(analyze(series(last=990))["nearby_support_zone"]["center"], 990)
        self.assertGreater(analyze(series(last=1010))["nearby_resistance_zone"]["center"], 1010)
        smooth = [dict(b, open=1000, high=1003, low=997, close=1000) for b in series()]
        self.assertEqual(analyze(smooth)["structure"], "unclassified")
        self.assertEqual(analyze(series()[:20])["structure"], "insufficient_data")

    def test_breakout_bar_does_not_move_the_fitted_lines(self):
        base = analyze(series())
        top = analyze(series(last=1100))
        bottom = analyze(series(last=900))
        self.assertEqual(top["position"], "break_above")
        self.assertEqual(bottom["position"], "break_below")
        self.assertEqual(base["upper_break_level"], top["upper_break_level"])
        self.assertEqual(base["lower_break_level"], bottom["lower_break_level"])
        self.assertLess(base["fit_end"], base["as_of"])

    def test_saves_once_per_date_and_rejects_future_or_incomplete_index_pair(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "index.db"
            bars = series()
            as_of = bars[-1]["trade_date"]
            with closing(sqlite3.connect(db)) as c, c:
                c.execute("CREATE TABLE market_index_daily(index_code,trade_date,open,high,low,close)")
                for index in ("0001", "1001"):
                    c.executemany("INSERT INTO market_index_daily VALUES(?,?,?,?,?,?)", [
                        (index, b["trade_date"], b["open"], b["high"], b["low"], b["close"])
                        for b in bars])
                c.execute("INSERT INTO market_index_daily VALUES('0001','20261231',100,101,99,100)")
            for _ in range(2):
                self.assertEqual(run(db, save=True)["KOSPI"]["as_of"], as_of)
            with self.assertRaisesRegex(RuntimeError, "KOSDAQ"):
                run(db, as_of="20261231")
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM market_index_structure").fetchone()[0], 2)
