import sqlite3
import unittest
from contextlib import closing
from datetime import datetime

from index_daily_history import KST
from late_session_features import ALL, compute, run


def rows(*, base=100, close=103, dips=100, end=True):
    seq = []
    for time in sorted(ALL):
        if not end and time > "14:50":
            continue
        value = close if time == "15:30" else base
        low = dips if time == "14:35" else min(base, value)
        seq.append(dict(bar_time=time, open=value, high=max(104, value), low=low, close=value))
    return seq


class LateSessionTests(unittest.TestCase):
    def test_calculates_all_four_signals(self):
        out = compute(rows(), rows(close=101), verified_close=103)
        self.assertEqual(out["relative_strength_pp"], 2.0)
        self.assertEqual(out["support_status"], "held")
        self.assertEqual(out["close_location_pct"], 75.0)
        self.assertEqual(out["drawdown_from_high_pct"], -0.9615)

    def test_breach_reclaim_and_no_benchmark(self):
        self.assertEqual(compute(rows(dips=97, close=99), rows())["support_status"], "broken")
        out = compute(rows(dips=97), [])
        self.assertEqual(out["support_status"], "reclaimed")
        self.assertIsNone(out["relative_strength_pp"])
        self.assertIsNotNone(out["close_location_pct"])

    def test_1430_partial_and_verified_close_mismatch_do_not_make_signals(self):
        for out, reason in [(compute(rows(end=False), rows()), "missing_1530_bar"),
                            (compute(rows(), rows(), verified_close=104), "close_mismatch")]:
            self.assertIsNone(out["relative_strength_pp"])
            self.assertIsNone(out["close_location_pct"])
            self.assertIn(reason, out["flags"])

    def test_requires_same_day_full_top60_and_cannot_save_legacy(self):
        import tempfile
        from pathlib import Path
        now = datetime(2026, 12, 12, 18, tzinfo=KST)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE daily_stocks(date,session,ticker,name,close,data_source,category,trading_value)")
            report = run(path, "20261211", now=now, exchanges={})
            self.assertEqual(report["status"], "missing_or_incomplete_close_top60")
            with self.assertRaisesRegex(ValueError, "diagnostics only"):
                run(path, "20261211", now=now, exchanges={}, save=True, allow_legacy=True)
