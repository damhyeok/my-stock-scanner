import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from index_daily_history import KST, fetch_history, write_history


def sample(day, volume="0", turnover=""):
    return {
        "stck_bsop_date": day,
        "bstp_nmix_oprc": "100", "bstp_nmix_hgpr": "105",
        "bstp_nmix_lwpr": "98", "bstp_nmix_prpr": "104",
        "acml_vol": volume, "acml_tr_pbmn": turnover,
    }


class IndexDailyHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.db"
        self.start = date(2026, 12, 7)
        self.end = date(2026, 12, 8)
        self.stamp = datetime(2026, 12, 8, 17, tzinfo=KST)

    def test_two_indexes_repeat_without_duplicates_and_preserve_null(self):
        def fetch(code, first, last):
            return [sample(last.strftime("%Y%m%d"))]

        for expected in (4, 0):
            result = write_history(self.db, fetch, self.start, self.end, collected_at=self.stamp)
            self.assertEqual(result["changed_rows"], expected)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*), MIN(volume_kis_raw), COUNT(trading_value_kis_raw) FROM market_index_daily"
            ).fetchone(), (4, 0, 0))

    def test_mismatched_market_is_not_written(self):
        def fetch(code, first, last):
            return [sample(first.strftime("%Y%m%d"))] if code == "0001" else []

        with self.assertRaisesRegex(RuntimeError, "coverage"):
            write_history(self.db, fetch, self.start, self.end, collected_at=self.stamp)
        self.assertFalse(self.db.exists())

    def test_does_not_accept_future_oops_or_short_bootstrap(self):
        with self.assertRaisesRegex(RuntimeError, "ignored requested end"):
            fetch_history(lambda *args: [sample("20261209")], "0001", self.start, self.end)
        with self.assertRaisesRegex(RuntimeError, "full year"):
            write_history(self.db, lambda *args: [sample("20261207")], self.start, self.end,
                          collected_at=self.stamp, bootstrap=True)
        self.assertFalse(self.db.exists())
