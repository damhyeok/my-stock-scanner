from contextlib import closing
from datetime import datetime
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from close_analysis_packet import (CLOSE_CRON, KST, MARKER, SESSION, TITLE, enrich_saved_close,
                                   packet, render, store, sync, verified_turnover)

DAY = "20261211"
NOW = datetime(2026, 12, 11, 16, 35, tzinfo=KST)


class ClosePacketTests(unittest.TestCase):
    def test_threshold_uses_unrounded_krw_and_missing_is_not_zero(self):
        self.assertIsNone(verified_turnover(None))
        self.assertIsNone(verified_turnover(0))
        self.assertIs(verified_turnover(149_999_999_999)["정규장 1,500억원 충족"], False)
        self.assertIs(verified_turnover(150_000_000_000)["정규장 1,500억원 충족"], True)

    def test_frozen_individual_turnover_does_not_certify_the_rank(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE krx_close_pending(trade_date,payload)")
            db.execute("INSERT INTO krx_close_pending VALUES(?,?)", (DAY, json.dumps(
                {"snapshots": {"000001": {"trading_value": 160_000_000_000}, "000002": None}})))
            data = packet(db, DAY, None, NOW)
            data["stocks"] = [{"ticker": t, "turnover": None, "name": "test", "sector": "test"}
                              for t in ("000001", "000002")]
            revised = enrich_saved_close(db, data)
        self.assertIs(data["stocks"][0]["turnover"], None)
        self.assertIs(revised["rank_complete"], False)
        self.assertIs(revised["stocks"][0]["turnover"]["정규장 1,500억원 충족"], True)
        self.assertIs(revised["stocks"][1]["turnover"], None)
        text = render(revised)
        self.assertIn("확정 Top60 아님", text)
        self.assertIn("자동 수집 아님", text)
        self.assertIn("전체 이벤트가 없다는 뜻은 아님", text)

    def test_packet_handles_real_flow_and_news_rows_on_python38(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE market_cash_flow(trade_date,slot,phase,market_code,flow_observed_at_kst,
                    individual_kis_raw,foreign_kis_raw,institution_kis_raw);
                INSERT INTO market_cash_flow VALUES('20261211','16:00','closing_preview',
                    '0001','2026-12-11T16:01:00+09:00',100,0,NULL);
                CREATE TABLE overnight_context(trade_date,version,observed_at_kst,payload);
            """)
            ctx = dict(news={"items":[{"source_links":[{"link":"https://example.com/article"}]}]})
            db.execute("INSERT INTO overnight_context VALUES(?,?,?,?)",
                       (DAY,"overnight_context_v1","2026-12-11T16:02:00+09:00",json.dumps(ctx)))
            data = packet(db, DAY, None, NOW)
            self.assertEqual(data["cash_flow"][0]["individual"], "순매수")
            self.assertEqual(data["cash_flow"][0]["foreign"], "0")
            self.assertIsNone(data["cash_flow"][0]["institution"])
            self.assertEqual(data["news"][0]["source_url"], "https://example.com/article")

    def test_no_fallback_to_intraday_or_stale_run(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE market_betting_runs(target_trade_date, run_id, evaluated_at_kst,
                    market_decision, quality_blocking, session_phase);
                INSERT INTO market_betting_runs VALUES('2026-12-11','early',
                    '2026-12-11T15:47:10+09:00','BLOCK',0,'x');
                CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                    ticker,name,sector,trading_value,collected_at_kst);
                INSERT INTO daily_stocks VALUES('20261211','15:00','VOLUME_TOP_60','KIS','x',
                    '005930','not-close','sector',500,'2026-12-11 15:00:00');
            """)
            data = packet(db, DAY, "early", NOW)
            self.assertFalse(data["rank_complete"])
            self.assertEqual(data["stocks"], [])
            self.assertIsNone(data["market"])
            self.assertNotIn("not-close", render(data))
            with self.assertRaises(ValueError):
                packet(db, DAY, "early", NOW.replace(hour=15))

    def test_verified_universe_uses_derived_allowlist(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE krx_close_rank_status(trade_date,status,checked_at_kst);
                INSERT INTO krx_close_rank_status VALUES('20261211','complete','2026-12-11T16:10:00+09:00');
                CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                    ticker,name,sector,trading_value,collected_at_kst);
                CREATE TABLE late_session_features(trade_date,ticker,version,payload);
            """)
            db.executemany("INSERT INTO daily_stocks VALUES(?,?,?,?,?,?,?,?,?,?)", [
                (DAY,SESSION,"VOLUME_TOP_60","KIS_KRX_CLOSE_PRE1540",CLOSE_CRON,
                 f"{i:06d}","sample","sector",i,"2026-12-11 16:00:00")
                for i in range(60)
            ])
            db.execute("INSERT INTO late_session_features VALUES(?,?,?,?)",
                       (DAY, "000059", "late_session_v1",
                        json.dumps({"relative_strength_pp": 0, "raw_secret": "discard_me"})))
            data = packet(db, DAY, None, NOW)
            self.assertTrue(data["rank_complete"])
            self.assertEqual(len(data["stocks"]), 60)
            self.assertEqual(data["stocks"][0]["late"]["relative_strength_pp"], 0)
            self.assertNotIn("discard_me", render(data))
            self.assertNotIn("trading_value", data["stocks"][0])

    def test_packet_storage_is_private_and_once_per_day(self):
        with tempfile.TemporaryDirectory() as temp:
            source, private = Path(temp) / "source.db", Path(temp) / "private.db"
            sqlite3.connect(source).close()
            first = store(source, DAY, None, now=NOW, private_path=private)
            self.assertEqual(first, store(source, DAY, None, now=NOW.replace(minute=40), private_path=private))
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])

    def test_publish_requires_exact_marker_and_revision(self):
        with sqlite3.connect(":memory:") as db:
            data = packet(db, DAY, None, NOW)
        session = Mock()
        doc = dict(documentId="a"*24, title=TITLE, revisionId="revision",
                   body={"content":[{"endIndex":80,"paragraph":{"elements":[
                       {"textRun":{"content":TITLE+"\n"+MARKER+"\nwaiting\n"}}
                   ]}}]})
        session.get.return_value.json.return_value = doc
        self.assertEqual(sync(session, "a"*24, data, commit=False), "would_update")
        session.post.assert_not_called()
        self.assertEqual(sync(session, "a"*24, data, commit=True), "updated")
        self.assertEqual(session.post.call_args.kwargs["json"]["writeControl"],
                         {"requiredRevisionId":"revision"})
        doc["title"] = "other document"
        with self.assertRaises(ValueError):
            sync(session, "a"*24, data, commit=True)

    def test_intraday_captures_same_slot_does_not_show_close_metrics(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE daily_stocks(date,session,category,data_source,scheduled_cron,
                    ticker,name,sector,trading_value,collected_at_kst);
                CREATE TABLE intraday_relative_strength_snapshots(trade_date,session,cutoff_time,
                    ticker,excess_return,matched_bars,classification);
                INSERT INTO intraday_relative_strength_snapshots VALUES
                    ('20261211','장중(09:30)','09:30','000059',2.5,30,'strong'),
                    ('20261211','장중(09:30)','09:31','000058',99,31,'future');
            """)
            db.executemany("INSERT INTO daily_stocks VALUES(?,?,?,?,?,?,?,?,?,?)", [
                (DAY,"장중(09:30)","VOLUME_TOP_60","KIS","30 0 * * 1-5",
                 f"{i:06d}","sample","sector",i,"2026-12-11 09:30:00") for i in range(60)
            ])
            data = packet(db, DAY, None, NOW.replace(hour=9), slot="09:30",
                          cron="30 0 * * 1-5", session="장중(09:30)")
            self.assertEqual(len(data["stocks"]), 60)
            self.assertEqual(data["stocks"][0]["relative"]["excess_return"], 2.5)
            self.assertIsNone(data["stocks"][1]["relative"])
            self.assertIn("장중 예비", render(data))
            self.assertNotIn("종목별 마감 지표", render(data))
            self.assertEqual(render(data).count("장중 상대강도:"), 12)

    def test_history_keeps_earlier_slots_without_displacing_latest(self):
        with tempfile.TemporaryDirectory() as temp:
            source, private = Path(temp) / "source.db", Path(temp) / "private.db"
            sqlite3.connect(source).close()
            store(source, DAY, None, now=NOW, private_path=private)
            data = store(source, DAY, None, now=NOW, private_path=private,
                         slot="09:30", cron="30 0 * * 1-5", session="장중(09:30)")
            self.assertEqual(data["slot"], "16:00")
            self.assertEqual([item["slot"] for item in data["history"]], ["09:30", "16:00"])
            self.assertTrue(all(row["entered"] == "비교 불가" for row in data["history"]))

    def test_morning_publish_cannot_overwrite_same_day_close(self):
        with sqlite3.connect(":memory:") as db:
            data = packet(db, DAY, None, NOW, slot="09:30",
                          cron="30 0 * * 1-5", session="장중(09:30)")
        session = Mock()
        session.get.return_value.json.return_value = dict(
            documentId="a"*24, title=TITLE, revisionId="revision",
            body={"content": [{"endIndex": 130, "paragraph": {"elements": [
                {"textRun": {"content": TITLE+"\n"+MARKER+"\n거래일: 2026-12-11\n회차: 16:00 KST (정규장 마감)\n"}}
            ]}}]},
        )
        self.assertEqual(sync(session, "a"*24, data, commit=True), "older_slot_skipped")
        session.post.assert_not_called()
