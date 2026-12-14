from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from analysis_slot_dispatch import SCHEDULED_ANALYSIS_TASKS, slot_start_delay

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
TIMERS = ROOT / "deploy" / "oracle-cloud"
if (Path(__file__).parent / "stock-analysis-0930.timer").is_file():
    TIMERS = Path(__file__).parent  # Isolated pre-deployment files.


class AnalysisSlotDispatchTest(unittest.TestCase):
    def test_all_nine_timers_target_separate_existing_service_instances(self):
        self.assertEqual(len(SCHEDULED_ANALYSIS_TASKS), 9)
        for task, slot in SCHEDULED_ANALYSIS_TASKS.items():
            suffix = task.rsplit("-", 1)[1]
            lines = (TIMERS / f"stock-analysis-{suffix}.timer").read_text(encoding="utf-8").splitlines()
            self.assertIn(f"Unit=stock-scanner@{task}.service", lines)
            self.assertIn(f"OnCalendar=Mon..Fri *-*-* {slot.minute // 60:02d}:{slot.minute % 60:02d}:00 Asia/Seoul", lines)

    def test_waiting_does_not_relabel_the_slot(self):
        slot = SCHEDULED_ANALYSIS_TASKS["full-analysis-0950"]
        self.assertEqual(slot.label, "장중(09:50)")
        self.assertEqual(slot.cron, "50 0 * * 1-5")
        self.assertEqual(slot_start_delay(slot, datetime(2026, 12, 14, 10, 26, tzinfo=KST)), 36)
        self.assertIsNone(slot_start_delay(slot, datetime(2026, 12, 14, 9, 49, tzinfo=KST)))

    def test_stale_intraday_task_cannot_publish_after_close(self):
        intraday = SCHEDULED_ANALYSIS_TASKS["full-analysis-1450"]
        close = SCHEDULED_ANALYSIS_TASKS["full-analysis-1600"]
        self.assertIsNone(slot_start_delay(intraday, datetime(2026, 12, 14, 15, 30, tzinfo=KST)))
        self.assertEqual(slot_start_delay(close, datetime(2026, 12, 14, 16, 9, tzinfo=KST)), 9)
        self.assertIsNone(slot_start_delay(close, datetime(2026, 12, 14, 18, 1, tzinfo=KST)))
