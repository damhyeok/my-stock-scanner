import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from market_betting_engine.adapters import adapt_probe_payload
from market_betting_engine.collector import ProbeCollectionResult
from market_betting_engine.contracts import VerificationStatus
from market_betting_engine.runtime import run_market_betting_analysis
from market_betting_engine.positions import Position, upsert_position
from market_betting_engine.session import KST, SessionContext
from market_betting_engine.storage import load_decision_run


NOW = datetime(2026, 7, 31, 15, 25, tzinfo=KST)
CONTEXT = SessionContext(NOW.date(), NOW, True, "TEST")


def bar_payload(kind, start):
    rows = []
    for index in range(10):
        price = start + index
        row = {
            "stck_bsop_date": "20260731",
            "stck_cntg_hour": f"15{index:02d}00",
            "cntg_vol": str(100 if index < 5 else 300),
        }
        if kind == "index":
            row.update(
                bstp_nmix_oprc=str(price - 1), bstp_nmix_hgpr=str(price + 1),
                bstp_nmix_lwpr=str(price - 2), bstp_nmix_prpr=str(price),
                acml_tr_pbmn=str(price * 100),
            )
        elif kind == "futures":
            row.update(
                futs_oprc=str(price - 1), futs_hgpr=str(price + 1),
                futs_lwpr=str(price - 2), futs_prpr=str(price),
            )
        else:
            row.update(
                stck_oprc=str(price - 1), stck_hgpr=str(price + 1),
                stck_lwpr=str(price - 2), stck_prpr=str(price),
                acml_tr_pbmn=str(price * 100),
            )
        rows.append(row)
    return {"output2": rows}


class OracleRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stock_data.db"
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE daily_stocks (
                    date TEXT, session TEXT, ticker TEXT, name TEXT, sector TEXT,
                    trading_value REAL, fluctuation_rate REAL,
                    collected_at_kst TEXT, category TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO daily_stocks VALUES (?,?,?,?,?,?,?,?,?)",
                ("20260731", "정규장 (15:20)", "005930", "삼성전자", "반도체", 1000, 3.0, "2026-07-31 15:20:00", "VOLUME_TOP_60"),
            )

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def fake_collect(probe_id, *, context, instrument, ticker="005930", **kwargs):
        if probe_id == "kis_index_minute_kospi":
            payload = bar_payload("index", 200)
        elif probe_id == "kis_futures_minute_active":
            payload = bar_payload("futures", 300)
        elif probe_id == "kis_program_summary_kospi":
            payload = {"output": [
                {"bsop_hour": "151900", "whol_smtn_ntby_tr_pbmn": "10", "arbt_smtn_ntby_tr_pbmn": "0", "nabt_smtn_ntby_tr_pbmn": "10"},
                {"bsop_hour": "152000", "whol_smtn_ntby_tr_pbmn": "20", "arbt_smtn_ntby_tr_pbmn": "0", "nabt_smtn_ntby_tr_pbmn": "20"},
            ]}
        else:
            payload = bar_payload("stock", 100)
        adapted = adapt_probe_payload(
            probe_id,
            payload,
            context=CONTEXT,
            instrument=instrument,
            verification_status=VerificationStatus.VERIFIED,
        )
        probe = SimpleNamespace(
            probe_id=probe_id,
            execution_status="SUCCESS",
            verification_status="VERIFIED",
            output_row_count=10,
            source_trade_dates=["20260731"] if probe_id == "kis_index_minute_kospi" else [],
        )
        return ProbeCollectionResult(probe, adapted)

    def test_oracle_runtime_saves_cycle_and_completes_tracked_sector_sample(self):
        with patch(
            "market_betting_engine.runtime.collect_probe_observations",
            side_effect=self.fake_collect,
        ):
            receipt = run_market_betting_analysis(self.db_path, evaluated_at=NOW)

        detail = load_decision_run(self.db_path, receipt.run_id)
        judgments = {
            (row["scope_type"], row["scope_id"]): row for row in detail["judgments"]
        }
        self.assertEqual(judgments[("MARKET", "KOSPI")]["decision"], "ALLOW")
        sector = judgments[("SECTOR", "반도체")]
        self.assertEqual(sector["decision"], "NOT_EVALUABLE")
        self.assertFalse(
            any(item["code"] == "SECTOR_UNIVERSE_INCOMPLETE" for item in sector["blockers"])
        )
        self.assertEqual(
            judgments[("OVERNIGHT", "HOLD_EXISTING")]["decision"], "NOT_EVALUABLE"
        )

    def test_close_sample_preserves_first_snapshot_and_quotes_after_decision(self):
        start = NOW.replace(minute=18)
        finished = start.replace(second=12)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE daily_stocks SET collected_at_kst='2026-07-31 14:50:00'")
        with patch("market_betting_engine.runtime.collect_probe_observations", side_effect=self.fake_collect), \
             patch("market_betting_engine.runtime.datetime", wraps=datetime) as runtime_clock, \
             patch("market_betting_engine.close_capture.datetime", wraps=datetime) as quote_clock, \
             patch("market_betting_engine.close_capture.read_best_quote") as quote:
            runtime_clock.now.return_value = finished
            quote_clock.now.side_effect = [finished, finished.replace(second=14)]
            quote.return_value = {"aspr_acpt_hour": "151813", "askp1": "110", "bidp1": "109", "askp_rsqn1": "50"}
            first = run_market_betting_analysis(self.db_path, evaluated_at=start)
            run_market_betting_analysis(self.db_path, evaluated_at=start)
            quote.assert_called_once_with("005930")
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT run_id,sample_json,quotes_json FROM market_betting_close_samples").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], first.run_id)
        sample = json.loads(rows[0][1])
        self.assertEqual(sample["decision_at_kst"], finished.isoformat())
        self.assertEqual(sample["seed"][0]["rank"], 1)
        self.assertTrue(sample["config"]["placeholder"])
        self.assertEqual(sample["stocks"]["005930"]["last_bar_close"], 109)
        self.assertEqual(json.loads(rows[0][2])["005930"]["spread"], 1)

    def test_close_capture_skips_holiday_and_late_run(self):
        from market_betting_engine.close_capture import is_close_sample
        delayed = SessionContext(NOW.date(), NOW, True, "TEST")
        self.assertTrue(is_close_sample(delayed, NOW.replace(minute=18)))
        for start in (NOW.replace(year=2027, month=1, day=1, minute=18), NOW.replace(minute=20)):
            self.assertFalse(is_close_sample(SessionContext(start.date(), start, True, "TEST")))

    def test_stale_quote_is_not_usable(self):
        from market_betting_engine.close_capture import _quote
        start = NOW.replace(minute=18, second=12)
        with patch("market_betting_engine.close_capture.datetime", wraps=datetime) as clock, \
             patch("market_betting_engine.close_capture.read_best_quote") as quote:
            clock.now.return_value = start.replace(second=15)
            quote.return_value = {"aspr_acpt_hour": "151800", "askp1": "110", "bidp1": "109", "askp_rsqn1": "50"}
            self.assertEqual(_quote("005930", start)["status"], "outside_window")
            quote.side_effect = OSError("unavailable")
            self.assertEqual(_quote("005930", start)["status"], "unavailable")

    def test_user_position_is_collected_and_assessed_separately(self):
        upsert_position(
            self.db_path,
            Position("000660", "SK하이닉스", 100, 2, "ACTIVE", "", 90),
        )
        requested_tickers = []

        def collect_with_trace(probe_id, *, context, instrument, ticker="005930", **kwargs):
            if probe_id == "kis_stock_minute":
                requested_tickers.append(ticker)
            return self.fake_collect(
                probe_id, context=context, instrument=instrument, ticker=ticker, **kwargs
            )

        with patch(
            "market_betting_engine.runtime.collect_probe_observations",
            side_effect=collect_with_trace,
        ):
            receipt = run_market_betting_analysis(self.db_path, evaluated_at=NOW)

        detail = load_decision_run(self.db_path, receipt.run_id)
        assessments = detail["run"]["derived_evidence"]["position_assessments"]
        self.assertIn("000660", requested_tickers)
        self.assertEqual(assessments["000660"]["decision"], "HOLD")
        self.assertEqual(assessments["000660"]["current_price"], 109)


if __name__ == "__main__":
    unittest.main()
