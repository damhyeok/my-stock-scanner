"""Read-only walk-forward evaluation for close-betting strategies (04-v1)."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import mean, median

from market_calendar import is_krx_closed


def _iso_to_ymd(day: str) -> str:
    return str(day).replace("-", "")[:8]


def _ymd_to_iso(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"


def _is_valid_day(ymd: str) -> bool:
    try:
        d = datetime.strptime(ymd, "%Y%m%d").date()
    except ValueError:
        return False
    return not is_krx_closed(d)


def _scanned_before_close(trade_ymd: str, scanned_at: str | None) -> bool:
    """Allow only scans completed on the same trade date at or before 15:20 KST."""
    if not scanned_at:
        return True
    text = str(scanned_at).replace("T", " ").strip()
    if len(text) < 16:
        return False
    day_part = text[:10].replace("-", "")
    hhmm = text[11:16]
    return day_part == trade_ymd and hhmm <= "15:20"


def _compute_stats(daily_records, *, cost_pct=0.30, missing_penalty_pct=None):
    """Aggregate day-clustered equal-weight portfolio metrics, including 0-pick cash days."""
    if not daily_records:
        return {
            "days": 0, "active_days": 0, "total_picks": 0,
            "missing_next_count": 0, "missing_rate_pct": 0.0,
            "mean_open_pct": None, "median_open_pct": None, "win_open_pct": None,
            "cum_open_pct": None, "mdd_open_pct": None,
            "mean_close_pct": None, "mean_mfe_pct": None, "mean_mae_pct": None,
        }
    day_open_rets, day_close_rets, day_mfe, day_mae = [], [], [], []
    active_days = 0
    total_picks = 0
    missing_next = 0
    for rec in daily_records:
        picks = rec["picks"]
        total_picks += len(picks)
        if not picks:
            day_open_rets.append(0.0)
            day_close_rets.append(0.0)
            continue
        open_vals, close_vals, mfe_vals, mae_vals = [], [], [], []
        for p in picks:
            if p["missing_next"]:
                missing_next += 1
                if missing_penalty_pct is not None:
                    open_vals.append(missing_penalty_pct - cost_pct)
                    close_vals.append(missing_penalty_pct - cost_pct)
                continue
            open_vals.append(p["open_ret_pct"] - cost_pct)
            close_vals.append(p["close_ret_pct"] - cost_pct)
            mfe_vals.append(p["mfe_pct"])
            mae_vals.append(p["mae_pct"])
        if open_vals:
            active_days += 1
            day_open_rets.append(mean(open_vals))
            day_close_rets.append(mean(close_vals))
            if mfe_vals:
                day_mfe.append(mean(mfe_vals))
            if mae_vals:
                day_mae.append(mean(mae_vals))
        else:
            day_open_rets.append(0.0)
            day_close_rets.append(0.0)

    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in day_open_rets:
        equity *= (1.0 + r / 100.0)
        if equity > peak:
            peak = equity
        dd = (equity / peak - 1.0) * 100.0
        if dd < max_dd:
            max_dd = dd

    active_open = [r for r, rec in zip(day_open_rets, daily_records) if rec["picks"]]
    return {
        "days": len(daily_records),
        "active_days": active_days,
        "total_picks": total_picks,
        "missing_next_count": missing_next,
        "missing_rate_pct": round(100.0 * missing_next / total_picks, 2) if total_picks else 0.0,
        "mean_open_pct": round(mean(day_open_rets), 3),
        "median_open_pct": round(median(active_open), 3) if active_open else 0.0,
        "win_open_pct": round(100.0 * sum(r > 0 for r in active_open) / len(active_open), 1) if active_open else 0.0,
        "cum_open_pct": round((equity - 1.0) * 100.0, 2),
        "mdd_open_pct": round(max_dd, 2),
        "mean_close_pct": round(mean(day_close_rets), 3),
        "mean_mfe_pct": round(mean(day_mfe), 2) if day_mfe else None,
        "mean_mae_pct": round(mean(day_mae), 2) if day_mae else None,
    }


def evaluate(db_path: str | Path) -> dict:
    path = Path(db_path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        # 1. Load daily OHLCV (indexed by (ymd, ticker)) and sorted valid trading dates.
        ohlcv = {}
        ohlcv_dates = set()
        ticker_history = defaultdict(list)
        for d, ticker, op, hi, lo, cl in db.execute(
            "SELECT date, ticker, open, high, low, close FROM model_ohlcv_daily ORDER BY date ASC"
        ):
            ymd = _iso_to_ymd(d)
            if not _is_valid_day(ymd):
                continue
            if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (op, hi, lo, cl)):
                continue
            ohlcv[(ymd, ticker)] = (float(op), float(hi), float(lo), float(cl))
            ohlcv_dates.add(ymd)
            ticker_history[ticker].append((ymd, float(hi), float(lo), float(cl)))

        sorted_dates = sorted(ohlcv_dates)
        next_day_map = {sorted_dates[i]: sorted_dates[i + 1] for i in range(len(sorted_dates) - 1)}

        # Precompute 20-day high-low position for each (ymd, ticker) using prior 20 sessions + D.
        pos20 = {}
        for ticker, hist in ticker_history.items():
            for idx, (ymd, _, _, cl) in enumerate(hist):
                if idx < 19:
                    continue
                window = hist[idx - 19:idx + 1]
                hi20 = max(x[1] for x in window)
                lo20 = min(x[2] for x in window)
                if hi20 > lo20:
                    pos20[(ymd, ticker)] = 100.0 * (cl - lo20) / (hi20 - lo20)

        # 2. Load daily_stocks for 14:50 (pre-close) and 16:00 (retrospective).
        top60_1450 = defaultdict(list)
        top60_1600 = defaultdict(list)
        foreign_1450 = defaultdict(set)
        inst_1450 = defaultdict(set)
        for d, session, category, ticker, tv, rate in db.execute(
            """SELECT date, session, category, ticker, trading_value, fluctuation_rate
               FROM daily_stocks
               WHERE session IN ('장중(14:50)', '정규장(16:00)')
                 AND category IN ('VOLUME_TOP_60', 'FOREIGN_TOP_30', 'INST_TOP_30')"""
        ):
            ymd = _iso_to_ymd(d)
            if not _is_valid_day(ymd):
                continue
            if session == "장중(14:50)":
                if category == "VOLUME_TOP_60":
                    top60_1450[ymd].append((ticker, float(tv or 0.0), float(rate or 0.0)))
                elif category == "FOREIGN_TOP_30":
                    foreign_1450[ymd].add(ticker)
                elif category == "INST_TOP_30":
                    inst_1450[ymd].add(ticker)
            elif session == "정규장(16:00)" and category == "VOLUME_TOP_60":
                top60_1600[ymd].append((ticker, float(tv or 0.0), float(rate or 0.0)))

        for store in (top60_1450, top60_1600):
            for ymd in list(store):
                dedup = {}
                for ticker, tv, rate in store[ymd]:
                    if ticker not in dedup or tv > dedup[ticker][0]:
                        dedup[ticker] = (tv, rate)
                store[ymd] = sorted(
                    [(t, v[0], v[1]) for t, v in dedup.items()],
                    key=lambda x: (-x[1], x[0]),
                )

        # 3. Load close_bet_scans (14:50 strictly <= 15:20).
        scans_1450 = defaultdict(list)
        scan_days_present = set()
        for d, ticker, grade, scanned_at in db.execute(
            """SELECT trade_date, ticker, grade, scanned_at_kst
               FROM close_bet_scans WHERE session = '장중(14:50)'"""
        ):
            ymd = _iso_to_ymd(d)
            if not _is_valid_day(ymd) or not _scanned_before_close(ymd, scanned_at):
                continue
            scan_days_present.add(ymd)
            scans_1450[ymd].append((ticker, str(grade or "")))

        # 4. Load pre-14:50 stock_news tickers per day.
        news_1450 = defaultdict(set)
        try:
            for d, session, ticker in db.execute(
                """SELECT date, session, ticker FROM stock_news
                   WHERE session IN ('장중(09:30)', '장중(09:50)', '장중(10:50)', '장중(11:30)',
                                     '장중(11:50)', '장중(12:50)', '장중(14:00)', '장중(14:50)')"""
            ):
                ymd = _iso_to_ymd(d)
                if ticker:
                    news_1450[ymd].add(ticker)
        except sqlite3.Error:
            pass

        # 5. Load market_betting_runs (latest <= 15:30 or latest of day for 30-day gate diagnostics).
        gate_by_day = {}
        try:
            for d, eval_at, decision in db.execute(
                """SELECT target_trade_date, evaluated_at_kst, market_decision
                   FROM market_betting_runs ORDER BY evaluated_at_kst ASC"""
            ):
                ymd = _iso_to_ymd(d)
                if not _is_valid_day(ymd):
                    continue
                hhmm = str(eval_at or "")[11:16]
                if hhmm <= "15:30":
                    gate_by_day[ymd] = decision
                elif ymd not in gate_by_day:
                    gate_by_day[ymd] = decision
        except sqlite3.Error:
            pass

        # 6. Load late_session_features (10-day exploration).
        late_by_day = defaultdict(dict)
        try:
            for d, ticker, payload in db.execute(
                "SELECT trade_date, ticker, payload FROM late_session_features"
            ):
                ymd = _iso_to_ymd(d)
                if not _is_valid_day(ymd):
                    continue
                try:
                    late_by_day[ymd][ticker] = json.loads(payload)
                except (TypeError, ValueError):
                    continue
        except sqlite3.Error:
            pass

        # 7. Index daily benchmark (KOSPI 0001 / KOSDAQ 1001).
        idx_ohlc = {}
        try:
            for code, d, op, cl in db.execute(
                "SELECT index_code, trade_date, open, close FROM market_index_daily WHERE index_code IN ('0001', '1001')"
            ):
                idx_ohlc[(code, _iso_to_ymd(d))] = (float(op), float(cl))
        except sqlite3.Error:
            pass

    # Intersection of valid trading days with 14:50 TOP60 AND next-day OHLCV available.
    common_days = sorted(
        ymd for ymd in top60_1450
        if ymd in next_day_map and ymd in scan_days_present
    )
    split_idx = max(1, int(len(common_days) * 0.70))
    train_days = common_days[:split_idx]
    holdout_days = common_days[split_idx:]

    def eval_picks(days, selector):
        records = []
        for ymd in days:
            nxt = next_day_map[ymd]
            tickers = selector(ymd)
            picks = []
            for ticker in tickers:
                cur = ohlcv.get((ymd, ticker))
                nx = ohlcv.get((nxt, ticker))
                if not cur or not nx:
                    picks.append({"ticker": ticker, "missing_next": True})
                    continue
                entry = cur[3]
                picks.append({
                    "ticker": ticker,
                    "missing_next": False,
                    "open_ret_pct": (nx[0] / entry - 1.0) * 100.0,
                    "close_ret_pct": (nx[3] / entry - 1.0) * 100.0,
                    "mfe_pct": (nx[1] / entry - 1.0) * 100.0,
                    "mae_pct": (nx[2] / entry - 1.0) * 100.0,
                })
            records.append({"day": ymd, "picks": picks})
        return {
            "cost_030": _compute_stats(records, cost_pct=0.30),
            "cost_050": _compute_stats(records, cost_pct=0.50),
            "conservative_missing_m10": _compute_stats(records, cost_pct=0.30, missing_penalty_pct=-10.0),
        }

    def idx_bench(days, code):
        rets = []
        for ymd in days:
            nxt = next_day_map[ymd]
            c0, c1 = idx_ohlc.get((code, ymd)), idx_ohlc.get((code, nxt))
            if c0 and c1 and c0[1] > 0:
                rets.append((c1[0] / c0[1] - 1.0) * 100.0)
        return round(mean(rets), 3) if rets else None

    strategies = {
        "benchmark_top60_1450": lambda d: [t for t, _, _ in top60_1450[d]],
        "scanner_1450_all": lambda d: sorted({t for t, _ in scans_1450[d]}),
        "scanner_1450_grade_A_S": lambda d: sorted({t for t, g in scans_1450[d] if g in {"S", "A", "A+", "STRONG"}}),
        "retro_top60_1600_info_only": lambda d: [t for t, _, _ in top60_1600.get(d, [])],
        # Exp 1: Liquidity scale on 14:50 TOP60
        "exp1_tv_ge_1500b": lambda d: [t for t, tv, _ in top60_1450[d] if tv >= 1500e8],
        "exp1_top20_1450": lambda d: [t for t, _, _ in top60_1450[d][:20]],
        "exp1_top30_1450": lambda d: [t for t, _, _ in top60_1450[d][:30]],
        # Exp 4: Point-in-time verified single features on 14:50 TOP60
        "exp4_foreign_top30": lambda d: [t for t, _, _ in top60_1450[d] if t in foreign_1450[d]],
        "exp4_inst_top30": lambda d: [t for t, _, _ in top60_1450[d] if t in inst_1450[d]],
        "exp4_foreign_and_inst": lambda d: [t for t, _, _ in top60_1450[d] if t in foreign_1450[d] and t in inst_1450[d]],
        "exp4_pos20_lt_80": lambda d: [t for t, _, _ in top60_1450[d] if pos20.get((d, t), 100.0) < 80.0],
        "exp4_pos20_ge_80": lambda d: [t for t, _, _ in top60_1450[d] if pos20.get((d, t), -1.0) >= 80.0],
        "exp4_news_pre1450": lambda d: [t for t, _, _ in top60_1450[d] if t in news_1450[d]],
    }

    results = {}
    for name, fn in strategies.items():
        results[name] = {
            "all": eval_picks(common_days, fn),
            "train_70": eval_picks(train_days, fn),
            "holdout_30": eval_picks(holdout_days, fn),
        }

    # Exp 3: 30-day market gate diagnostics (avoided loss vs missed gain on TOP60 14:50)
    gate_days = [d for d in common_days if d in gate_by_day]
    gate_summary = {}
    for state in ("ALLOW", "SELECTIVE", "BLOCK", "NOT_EVALUABLE"):
        subset = [d for d in gate_days if gate_by_day[d] == state]
        gate_summary[state] = eval_picks(subset, lambda d: [t for t, _, _ in top60_1450[d]])["cost_030"]

    # Exp 2: 10-day late_session_features support_status exploration (held/reclaimed vs not_tested)
    late_days = sorted(d for d in late_by_day if d in next_day_map and d in top60_1600)
    support_summary = {
        "days": len(late_days),
        "held_or_reclaimed": eval_picks(
            late_days,
            lambda d: [t for t, f in late_by_day[d].items()
                       if f.get("support_status") in {"held", "reclaimed"}
                       and (f.get("relative_strength_pp") or 0) > 0
                       and (f.get("close_location_pct") or 0) >= 65],
        )["cost_030"],
        "including_not_tested": eval_picks(
            late_days,
            lambda d: [t for t, f in late_by_day[d].items()
                       if f.get("support_status") in {"held", "reclaimed", "not_tested"}
                       and (f.get("relative_strength_pp") or 0) > 0
                       and (f.get("close_location_pct") or 0) >= 65],
        )["cost_030"],
    }

    return {
        "intersection_days": len(common_days),
        "date_range": [common_days[0], common_days[-1]] if common_days else [],
        "train_days": len(train_days),
        "holdout_days": len(holdout_days),
        "index_open_benchmark": {
            "kospi_all": idx_bench(common_days, "0001"),
            "kosdaq_all": idx_bench(common_days, "1001"),
            "kospi_holdout": idx_bench(holdout_days, "0001"),
            "kosdaq_holdout": idx_bench(holdout_days, "1001"),
        },
        "strategies": results,
        "gate_diagnostics": {"days": len(gate_days), "by_decision": gate_summary},
        "support_exploration": support_summary,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="stock_data.db")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.db), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
