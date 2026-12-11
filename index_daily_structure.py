"""Compute private KOSPI/KOSDAQ price structure from completed daily bars."""

import argparse
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from statistics import median

from index_daily_history import INDEXES, KST

VERSION = "daily_structure_v1"
LOOKBACK = 60


def quantile(values, p):
    ordered = sorted(values)
    i = (len(ordered) - 1) * p
    left = int(i)
    return ordered[left] + (ordered[min(left + 1, len(ordered) - 1)] - ordered[left]) * (i - left)


def touch_count(values, level, tolerance, gap=4):
    # Consecutive touches at the same swing count as one episode.
    count, last = 0, -gap
    for index, value in enumerate(values):
        if abs(value - level) <= tolerance:
            if index - last >= gap:
                count += 1
            last = index
    return count


def correlation_sq(values):
    xmid = (len(values) - 1) / 2
    ymid = sum(values) / len(values)
    x = [i - xmid for i in range(len(values))]
    y = [v - ymid for v in values]
    scale = sum(v * v for v in x) * sum(v * v for v in y)
    return sum(a * b for a, b in zip(x, y)) ** 2 / scale if scale else 0


def swing_zones(bars, close, tolerance):
    zones = []
    for field, side in (("low", "support"), ("high", "resistance")):
        turns = []
        for i in range(2, len(bars) - 2):
            value = bars[i][field]
            nearby = [b[field] for b in bars[i - 2:i + 3]]
            edge = min(nearby) if side == "support" else max(nearby)
            if value == edge and nearby.count(value) == 1:
                turns.append((i, value))
        candidates = []
        for _, anchor in turns:
            group = [(i, v) for i, v in turns if abs(v - anchor) <= tolerance]
            if group[-1][0] - group[0][0] < 4:
                continue
            center = median([v for _, v in group])
            if (side == "support" and center < close) or (side == "resistance" and center > close):
                candidates.append(center)
        nearest = (max(candidates) if side == "support" else min(candidates)) if candidates else None
        zones.append(zone(nearest, tolerance / 2, "confirmed_swings", close))
    return zones


def zone(center, pad, source, close):
    if center is None:
        return None
    return {"low": round(center - pad, 2), "high": round(center + pad, 2),
            "center": round(center, 2), "distance_pct": round(100 * (center / close - 1), 2),
            "source": source}


def analyze(bars):
    recent = bars[-(LOOKBACK + 1):]
    if len(recent) < LOOKBACK + 1:
        return {"structure": "insufficient_data", "samples": len(recent)}
    dates = [str(b["trade_date"]) for b in recent]
    if len(set(dates)) != len(dates) or dates != sorted(dates):
        raise ValueError("daily bars must have unique increasing trade dates")
    for bar in recent:
        op, hi, lo, cl = (float(bar[key]) for key in ("open", "high", "low", "close"))
        if not all(math.isfinite(v) for v in (op, hi, lo, cl)) or not (0 < lo <= min(op, cl) <= max(op, cl) <= hi):
            raise ValueError("invalid index daily OHLC")

    # Fit on the 60 preceding sessions, leaving the decision day's close
    # out of both the fit and the tolerance used to assess a breakout.
    fit, current = recent[:-1], recent[-1]
    closes = [b["close"] for b in fit]
    n = len(fit)
    tr = [max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"]))
          for p, b in zip(fit, fit[1:])]
    atr = sum(tr[-20:]) / 20
    close = current["close"]
    typical = median(closes)
    tolerance = max(0.60 * atr, 0.002 * typical)
    slope = median([(closes[j] - closes[i]) / (j - i) for i in range(n) for j in range(i + 1, n)])
    drift = slope * (n - 1)
    fit_r2 = correlation_sq(closes)
    directional = abs(drift) >= max(3 * atr, 0.025 * typical) and fit_r2 >= 0.52
    flat = abs(drift) <= max(1.5 * atr, 0.018 * typical) and fit_r2 <= 0.36
    line_slope = slope if directional else 0.0
    lows = [bar["low"] - line_slope * i for i, bar in enumerate(fit)]
    highs = [bar["high"] - line_slope * i for i, bar in enumerate(fit)]
    low, high = quantile(lows, 0.12), quantile(highs, 0.88)
    lower_contacts = touch_count(lows, low, tolerance)
    upper_contacts = touch_count(highs, high, tolerance)
    inside = sum(low - tolerance <= v - line_slope * i <= high + tolerance
                 for i, v in enumerate(closes)) / n
    geometry_ok = (high - low >= max(1.7 * atr, 2 * tolerance)
                   and lower_contacts >= 2 and upper_contacts >= 2 and inside >= 0.75)
    near_support, near_resistance = swing_zones(fit[-30:], close, tolerance)
    max_near_distance = 100 * 2 * atr / close
    if near_support and abs(near_support["distance_pct"]) > max_near_distance:
        near_support = None
    if near_resistance and abs(near_resistance["distance_pct"]) > max_near_distance:
        near_resistance = None

    result = {
        "as_of": dates[-1], "fit_start": dates[0], "fit_end": dates[-2], "samples": n,
        "close": round(close, 2), "atr20_points": round(atr, 2), "linear_r2": round(fit_r2, 3),
        "slope_pct_per_session": round(100 * slope / typical, 4),
        "structure": "unclassified", "position": "undetermined",
        "support_zone": None, "resistance_zone": None,
        "nearby_support_zone": near_support, "nearby_resistance_zone": near_resistance,
        "upper_break_level": None, "lower_break_level": None,
        "boundary_contacts": {"lower": lower_contacts, "upper": upper_contacts},
    }
    if not geometry_ok or not (directional or flat):
        result["support_zone"], result["resistance_zone"] = swing_zones(fit, close, tolerance)
        return result

    lower, upper = low + line_slope * n, high + line_slope * n
    normalized_position = (close - lower) / (upper - lower)
    lower_break, upper_break = lower - tolerance, upper + tolerance
    position = ("break_above" if close > upper_break else "break_below" if close < lower_break else
                "upper" if normalized_position >= 2 / 3 else "lower" if normalized_position <= 1 / 3 else "middle")
    structure = ("ascending_channel" if slope > 0 else "descending_channel") if directional else "box"
    result.update(
        structure=structure, position=position, position_pct=round(100 * normalized_position, 1),
        support_zone=zone(lower, tolerance, "structure_lower_bound", close),
        resistance_zone=zone(upper, tolerance, "structure_upper_bound", close),
        upper_break_level=round(upper_break, 2), lower_break_level=round(lower_break, 2),
    )
    return result


def run(db_path="stock_data.db", *, as_of=None, save=False):
    if as_of is not None:
        as_of = datetime.strptime(as_of, "%Y%m%d").strftime("%Y%m%d")
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        if as_of is None:
            as_of = conn.execute(
                """SELECT max(trade_date) FROM (
                    SELECT trade_date FROM market_index_daily WHERE index_code IN ('0001','1001')
                    GROUP BY trade_date HAVING count(DISTINCT index_code)=2
                )"""
            ).fetchone()[0]
        if not as_of:
            raise RuntimeError("no shared KOSPI/KOSDAQ trading date")
        result, computed_at = {}, datetime.now(KST).isoformat(timespec="seconds")
        reference_dates = None
        for code, name in INDEXES.items():
            rows = conn.execute(
                "SELECT trade_date,open,high,low,close FROM market_index_daily "
                "WHERE index_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?",
                (code, as_of, LOOKBACK + 1)).fetchall()
            if not rows or rows[0]["trade_date"] != as_of:
                raise RuntimeError(f"{name}: no daily bar on requested date {as_of}")
            dates = [r["trade_date"] for r in rows]
            if reference_dates is not None and dates != reference_dates:
                raise RuntimeError("KOSPI and KOSDAQ lookback dates do not match")
            reference_dates = dates
            result[name] = dict(analyze(list(reversed(rows))), index_code=code,
                                as_of=as_of, version=VERSION)
        if save:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS market_index_structure (
                    trade_date TEXT NOT NULL, index_code TEXT NOT NULL, version TEXT NOT NULL,
                    payload TEXT NOT NULL, computed_at_kst TEXT NOT NULL,
                    PRIMARY KEY(trade_date,index_code,version))""")
                conn.executemany(
                    "INSERT INTO market_index_structure VALUES(?,?,?,?,?) "
                    "ON CONFLICT(trade_date,index_code,version) DO UPDATE SET "
                    "payload=excluded.payload, computed_at_kst=excluded.computed_at_kst "
                    "WHERE payload IS NOT excluded.payload",
                    [(as_of, result[name]["index_code"], VERSION,
                      json.dumps(result[name], ensure_ascii=False, sort_keys=True, allow_nan=False), computed_at)
                     for name in INDEXES.values()],
                )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    parser.add_argument("--as-of")
    parser.add_argument("--save", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.db, as_of=args.as_of, save=args.save), ensure_ascii=False))
