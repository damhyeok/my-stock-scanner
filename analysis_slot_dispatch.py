"""Bind a timer activation to its original scanner slot, even after a lock wait."""
from typing import NamedTuple

from analysis_schedule import FULL_ANALYSIS_SLOTS


class AnalysisSlot(NamedTuple):
    minute: int
    cron: str
    label: str


SCHEDULED_ANALYSIS_TASKS = {
    f"full-analysis-{minute // 60:02d}{minute % 60:02d}": AnalysisSlot(minute, cron, label)
    for minute, cron, label in FULL_ANALYSIS_SLOTS
}


def slot_start_delay(slot, now):
    """Minutes late; do not pass morning slots off as observations after close."""
    minute = now.hour * 60 + now.minute
    end = 15 * 60 + 30 if slot.minute < 16 * 60 else 18 * 60
    if now.weekday() >= 5 or not slot.minute <= minute < end:
        return None
    return minute - slot.minute
