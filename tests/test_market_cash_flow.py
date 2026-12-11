import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from index_daily_history import KST
from market_cash_flow import collect, minute_turnover

DAY = "20261211"
INTRADAY = datetime(2026, 12, 11, 9, 31, tzinfo=KST)
AFTER = datetime(2026, 12, 11, 18, 30, tzinfo=KST)


class CashFlowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "history.db"
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("CREATE TABLE market_index_daily (index_code TEXT,trade_date TEXT,"
                      "trading_value_kis_raw INT,collected_at_kst TEXT)")
            c.execute("INSERT INTO market_index_daily VALUES ('0001',?,100,'2026-12-11T16:10:00+09:00')", (DAY,))

    def fake(self, path, tr, params):
        if tr == "FHPTJ04030000":
            return {"output": {"prsn_ntby_tr_pbmn": "0", "frgn_ntby_tr_pbmn": "-4"}}
        if tr == "FHPTJ04040000":
            return {"output": [
                {"stck_bsop_date": "20261210", "prsn_ntby_tr_pbmn": "999"},
                {"stck_bsop_date": DAY, "prsn_ntby_tr_pbmn": "0", "frgn_ntby_tr_pbmn": "-4",
                 "orgn_ntby_tr_pbmn": "4"},
            ]}
        if tr == "FHKUP03500200":
            return {"output2": [{"stck_bsop_date": DAY, "stck_cntg_hour": "093000", "acml_tr_pbmn": "8"}]}
        return {"output2": [{"stck_bsop_date": DAY, "acml_tr_pbmn": "50"}]}

    def test_phases_are_separate_and_missing_is_not_zero(self):
        a = collect(self.db, cron="30 0 * * 1-5", fetch=self.fake, clock=lambda: INTRADAY)
        b = collect(self.db, daily_date=DAY, fetch=self.fake, clock=lambda: AFTER)
        collect(self.db, daily_date=DAY, fetch=self.fake, clock=lambda: AFTER)
        self.assertEqual((a["complete"], b["complete"]), (0, 2))
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT phase,individual_kis_raw,institution_kis_raw,turnover_kis_raw "
                                       "FROM market_cash_flow ORDER BY phase,market_code").fetchall(),
                             [("daily_reported", 0, 4, 100), ("daily_reported", 0, 4, 50),
                              ("intraday", 0, None, 8), ("intraday", 0, None, 8)])

    def test_rejects_future_stale_and_special_minute_markers(self):
        rows = [{"stck_bsop_date": d, "stck_cntg_hour": t, "acml_tr_pbmn": str(v)} for d,t,v in [
            ("20261210", "093000", 100), (DAY, "999999", 200), (DAY, "093100", 300), (DAY, "091000", 400),
        ]]
        self.assertEqual(minute_turnover({"output2": rows}, INTRADAY), (None, None))

    def test_does_not_backfill_missed_intraday_slot(self):
        result = collect(self.db, cron="30 0 * * 1-5", fetch=self.fake, clock=lambda: AFTER)
        self.assertEqual(result["status"], "outside_slot_window")
