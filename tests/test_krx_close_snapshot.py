import unittest

from krx_close_snapshot import close_snapshot, rank_at_close


class CloseSnapshotTest(unittest.TestCase):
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

    def test_no_live_fallback_for_a_competitive_missing_candidate(self):
        rows = [self.candidate("A", 120), self.candidate("B", 115)]
        with self.assertRaisesRegex(RuntimeError, "snapshot missing"):
            rank_at_close(rows, {"B": self.verified(110)}.get, limit=1)
        with self.assertRaisesRegex(RuntimeError, "exceeds KIS rank bound"):
            rank_at_close(rows, {"A": self.verified(121)}.get, limit=1)
