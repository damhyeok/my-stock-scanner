import sqlite3
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests

from crawler import KisCloseRequestError, StockCrawler
from krx_close_snapshot import (
    CloseRankingIncomplete, close_snapshot, inspect_close_snapshot,
    rank_at_close, rank_with_delayed_retry, inspect_intraday_close_fallback,
)


class CloseSnapshotTest(unittest.TestCase):
    def test_alternate_close_requires_actual_auction_and_matching_execution(self):
        today = "20261216"
        rows = [dict(stck_bsop_date=today, stck_cntg_hour=f"15{i:02d}00",
                     stck_prpr="110" if i >= 30 else "100",
                     acml_tr_pbmn="1200" if i >= 30 else "1000", cntg_vol="4" if i == 30 else "0")
                for i in range(29, 40)]
        def compute(data, trades):
            return inspect_intraday_close_fallback(dict(rt_cd="0", output2=data),
                                                  dict(rt_cd="0", output2=trades), today)
        tick = dict(stck_cntg_hour="153017", stck_pbpr="110")
        self.assertEqual(compute(rows, [tick]), {"close": 110, "trading_value": 1200})
        self.assertEqual(compute(rows, [dict(stck_cntg_hour="153017",stck_prpr="110")]),
                         {"close": 110, "trading_value": 1200})
        self.assertIsNone(compute(rows, [dict(tick, stck_prpr="109")]))
        self.assertIsNone(compute(rows, [dict(tick, stck_pbpr="111")]))
        self.assertIsNone(compute(rows, [dict(tick, stck_cntg_hour="154001")]))
        self.assertIsNone(compute(rows, [dict(tick, stck_bsop_date="20261215")]))
        self.assertIsNone(compute(rows[:1]+rows[2:], [tick]))
        fake = [dict(row, cntg_vol="0") for row in rows]
        self.assertIsNone(compute(fake, [tick]))

    def test_only_exact_krx_close_and_cutoff_turnover_are_used(self):
        row = dict(stck_bsop_date="20261204", stck_cntg_hour="153000",
                   stck_prpr="41450", cntg_vol="36990", acml_tr_pbmn="97567371700")
        payload = dict(rt_cd="0", output1=dict(stck_prdy_clpr="45000", stck_prpr="41850"),
                       output2=[dict(row, stck_cntg_hour="154000"), row])
        self.assertEqual(close_snapshot(payload, "20261204"),
                         dict(close=41450, trading_value=97567371700))
        self.assertIsNone(close_snapshot(payload, "20261203"))
        self.assertIsNone(close_snapshot(dict(payload, output2=payload["output2"][:1]), "20261204"))
        self.assertEqual(close_snapshot(dict(payload, output1={}), "20261204")["close"], 41450)

    def test_delayed_regular_auction_but_not_after_hours(self):
        rows = [
            ("151800", "8240", "66559629140"),
            ("154000", "8500", "75900000000"),
            ("153200", "8420", "75836212580"),
        ]
        def payload(rows):
            return dict(rt_cd="0", output2=[
                dict(stck_bsop_date="20261204", stck_cntg_hour=hour,
                     stck_prpr=close, acml_tr_pbmn=value)
                for hour, close, value in rows
            ])
        self.assertEqual(close_snapshot(payload(rows), "20261204"),
                         dict(close=8420, trading_value=75836212580))
        self.assertIsNone(close_snapshot(payload(rows[:2]), "20261204"))

    @staticmethod
    def candidate(ticker, upper):
        return dict(ticker=ticker, trading_value=upper, close=100, market_cap=10000,
                    prdy_vrss_sign="2", prdy_vrss="4")

    @staticmethod
    def verified(value):
        return dict(close=90, trading_value=value)

    def test_rank_can_promote_a_candidate_below_live_cut(self):
        rows = [self.candidate("A", 120), self.candidate("B", 115), self.candidate("C", 100)]
        data = {"A": self.verified(90), "B": self.verified(115), "C": self.verified(100)}
        result = rank_at_close(rows, data.get, limit=2)
        self.assertEqual([r["ticker"] for r in result], ["B", "C"])
        self.assertEqual(result[1]["market_cap"], 9000)
        self.assertEqual(result[1]["fluctuation_rate"], -6.25)

    def test_delayed_retry_only_queries_missing_contender(self):
        rows = [self.candidate("A", 120), self.candidate("B", 115)]
        data = {"A": None, "B": self.verified(115)}
        retries = []
        def refresh(ticker, check_only=False):
            if check_only:
                return data[ticker] is None
            retries.append(ticker)
            data[ticker] = self.verified(119)
        wait = Mock()
        result = rank_with_delayed_retry(rows, data.get, refresh, wait, limit=1)
        self.assertEqual([r["ticker"] for r in result], ["A"])
        self.assertEqual(retries, ["A"])
        wait.assert_called_once_with(120)

    def test_unresolved_close_is_never_replaced_with_live_quote(self):
        rows = [self.candidate("A", 120), self.candidate("B", 115)]
        data = {"A": None, "B": self.verified(115)}
        wait = Mock()
        refresh = Mock(side_effect=lambda ticker, check_only=False: check_only)
        with self.assertRaises(CloseRankingIncomplete) as ctx:
            rank_with_delayed_retry(rows, data.get, refresh, wait, limit=1)
        self.assertEqual(ctx.exception.tickers, ("A",))
        wait.assert_called_once_with(120)

    def test_incomplete_close_without_delayed_candidate_does_not_wait(self):
        rows = [self.candidate("A", 120)]
        wait = Mock()
        with self.assertRaises(CloseRankingIncomplete):
            rank_with_delayed_retry(rows, lambda _: None, lambda *a, **kw: False, wait, limit=1)
        wait.assert_not_called()

    def test_crawler_keeps_independent_rise_collection_when_close_is_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            crawler = StockCrawler.__new__(StockCrawler)
            crawler.db_path = str(Path(directory) / "test.db")
            crawler.target_date = "20261211"
            crawler.kst = timezone(timedelta(hours=9))
            crawler._get_session_name = Mock(return_value="정규장(16:00)")
            crawler.get_market_data = Mock(side_effect=CloseRankingIncomplete("missing close", ["A"]))
            crawler.get_investor_data = Mock(
                return_value=pd.DataFrame(columns=["ticker", "foreign_net", "inst_net"])
            )
            crawler._exclude_exchange_traded_products = Mock(side_effect=lambda frame: frame)
            crawler.get_rise_top_data = Mock(return_value=pd.DataFrame(columns=["ticker"]))
            crawler.save_to_db = Mock()
            self.assertTrue(crawler.run())
            self.assertFalse(crawler.close_ranking_complete)
            crawler.get_rise_top_data.assert_called_once()
            self.assertEqual(crawler.save_to_db.call_count, 1)
            self.assertNotEqual(crawler.save_to_db.call_args.args[1], "VOLUME_TOP_60")
            with sqlite3.connect(crawler.db_path) as conn:
                self.assertEqual(conn.execute(
                    "SELECT status, reason FROM krx_close_rank_status"
                ).fetchone(), ("incomplete", "missing close"))

    def test_no_live_fallback_for_a_competitive_missing_candidate(self):
        rows = [self.candidate("A", 120), self.candidate("B", 115)]
        with self.assertRaisesRegex(RuntimeError, "snapshot missing"):
            rank_at_close(rows, {"B": self.verified(110)}.get, limit=1)
        with self.assertRaisesRegex(RuntimeError, "exceeds KIS rank bound"):
            rank_at_close(rows, {"A": self.verified(121)}.get, limit=1)

    def test_reports_invalid_rank_reference_separately(self):
        issues = Mock()
        candidate = dict(self.candidate("A", 120), prdy_vrss_sign="")
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            rank_at_close([candidate], lambda _: self.verified(110), limit=1, report_issue=issues)
        issues.assert_called_once_with("A", "invalid_reference_price")

    def test_identifies_missing_close_bar_and_invalid_turnover(self):
        row = dict(stck_bsop_date="20261208", stck_cntg_hour="153000",
                   stck_prpr="199000", acml_tr_pbmn="")
        for bar, reason in [
            (dict(row, stck_cntg_hour="151900"), "no_regular_close_bar"),
            (dict(row, stck_bsop_date="20261207"), "wrong_trade_date"),
            (row, "invalid_close_turnover"),
        ]:
            self.assertEqual(inspect_close_snapshot(dict(rt_cd="0", output2=[bar]), "20261208"),
                             (None, reason))


class CloseRetryTest(unittest.TestCase):
    @staticmethod
    def response(payload, status=200):
        return Mock(status_code=status, headers={}, **{"json.return_value": payload})

    def setUp(self):
        self.crawler = StockCrawler.__new__(StockCrawler)
        self.crawler.target_date = "20261208"
        self.crawler.kis_base_url = "https://example.invalid"
        self.crawler._get_kis_access_token = Mock(return_value="token")

    @patch("crawler.time.sleep")
    @patch("crawler.requests.get")
    def test_retries_only_failed_close_and_recovers(self, get, sleep):
        get.side_effect = [
            requests.Timeout(),
            self.response(dict(rt_cd="0", output2=[])),
            self.response(dict(rt_cd="0", output2=[dict(
                stck_bsop_date="20261208", stck_cntg_hour="153000",
                stck_prpr="199000", acml_tr_pbmn="1000000000",
            )])),
        ]
        with patch("builtins.print") as log:
            result = self.crawler._retry_close_request("ticker=053800",
                lambda: self.crawler._get_regular_close_snapshot("053800", {}))
        self.assertEqual(result["close"], 199000)
        self.assertEqual(get.call_count, 3)
        self.assertIn("reason=Timeout", str(log.call_args_list))
        self.assertIn("reason=empty_minute_output", str(log.call_args_list))
        self.assertIn("recovered attempt=3", str(log.call_args_list))

    @patch("crawler.time.sleep")
    @patch("crawler.requests.get")
    def test_provider_expired_token_replaced_and_request_replayed(self, get, sleep):
        self.crawler._get_kis_access_token.side_effect = ["expired", "fresh"]
        get.side_effect = [self.response(dict(rt_cd="1", msg_cd="EGW00123"), 403),
                           self.response(dict(rt_cd="0"))]
        payload, _ = self.crawler._close_kis_json("quote", {}, {}, 8)
        self.assertEqual(payload["rt_cd"], "0")
        self.crawler._get_kis_access_token.assert_called_with(rejected_token="expired")
        self.assertEqual(get.call_args.kwargs["headers"]["authorization"], "Bearer fresh")

    @patch("crawler.time.sleep")
    def test_persistent_missing_data_is_bounded(self, sleep):
        fetch = Mock(side_effect=KisCloseRequestError("no_regular_close_bar"))
        with self.assertRaisesRegex(KisCloseRequestError, "no_regular_close_bar"):
            self.crawler._retry_close_request("ticker=053800", fetch)
        self.assertEqual(fetch.call_count, 3)
