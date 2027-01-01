"""Private 15:18 research records. No order placement or changes to live decisions."""

from datetime import datetime, time
import json
import sqlite3
from contextlib import closing
import time as clock

from market_calendar import is_krx_closed
from .api_probe import read_best_quote
from .features import extract_bar_series
from .session import KST


def is_close_sample(context, job_started_at=None):
    start = (job_started_at or context.evaluated_at_kst).astimezone(KST)
    return (start.date() == context.evaluated_at_kst.date() == context.target_trade_date
            and not is_krx_closed(start.date())
            and time(15, 18) <= start.time() < time(15, 20))


def _stock_sample(symbol, collection, decision_at, bundle, result):
    evidence = bundle.stocks.get(symbol) if bundle else None
    transition = result.stocks.get(symbol)
    bars = extract_bar_series(collection.adapted.observations, f"stock.{symbol}")
    closed = [b for b in bars if b.timestamp.date() == decision_at.date()
              and b.timestamp < decision_at.replace(second=0, microsecond=0)]
    last = closed[-1] if closed else None
    return {
        "probe_status": collection.probe.execution_status,
        "received_at_kst": getattr(collection.probe, "completed_at_kst", None),
        "last_bar_at_kst": last.timestamp.isoformat() if last else None,
        "last_bar_close": last.close if last else None,
        "cumulative_turnover": last.cumulative_turnover if last else None,
        "features": evidence.features if evidence else None,
        "relative": evidence.relative if evidence else None,
        "signals": evidence.signals if evidence else (),
        "transition": transition,
    }


def build_close_sample(*, context, job_started_at, decision_at, config, engine_version, registry_version,
                       seed, universe, collections, bundle, result, overnight):
    """Keep the entire source ranking and each selected stock, including failed probes."""
    selected = [str(row["ticker"]).zfill(6) for row in universe]
    stocks = {ticker: _stock_sample(ticker, probe, decision_at, bundle, result)
              for ticker, probe in zip(selected, collections[3:])}
    return {
        "schema_version": 1,
        "slot": "15:18",
        "job_started_at_kst": job_started_at.astimezone(KST).isoformat() if job_started_at else None,
        "started_at_kst": context.evaluated_at_kst.isoformat(),
        "decision_at_kst": decision_at.isoformat(),
        "before_auction": (context.evaluated_at_kst <= decision_at
                           and decision_at.date() == context.target_trade_date
                           and decision_at.time() < time(15, 20)),
        "session_confirmed": context.is_exchange_session_date,
        "engine_version": engine_version,
        "registry_version": registry_version,
        "config": config,
        "seed": seed,
        "selected": selected,
        "tracked_universe": universe,
        "input_probes": [
            {"probe": item.probe.probe_id, "status": item.probe.execution_status,
             "received_at_kst": getattr(item.probe, "completed_at_kst", None)}
            for item in collections[:3]
        ],
        "stocks": stocks,
        "market": result.market,
        "market_features": bundle.market_features if bundle else None,
        "quality": result.quality,
        "sectors": result.sectors,
        "overnight": overnight.close_new_entry,
        "observations": result.observation_count,
    }


def _quote(ticker, decision_at):
    requested = datetime.now(KST)
    if requested.date() != decision_at.date() or requested.time() >= time(15, 20):
        return {"status": "window_closed"}
    try:
        fields = read_best_quote(ticker)
        received = datetime.now(KST)
        timestamp = datetime.strptime(str(fields["aspr_acpt_hour"]), "%H%M%S").time()
        ask, bid, quantity = (int(fields[k]) for k in ("askp1", "bidp1", "askp_rsqn1"))
        if ask <= 0 or bid <= 0 or ask < bid or quantity <= 0:
            raise ValueError("Invalid book")
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        return {"status": "unavailable", "error": type(exc).__name__,
                "requested_at_kst": requested.isoformat(), "received_at_kst": datetime.now(KST).isoformat()}
    observed = datetime.combine(requested.date(), timestamp, tzinfo=KST)
    valid = decision_at <= observed <= received and received.time() < time(15, 20)
    return {
        "status": "observed" if valid else "outside_window",
        "requested_at_kst": requested.isoformat(), "received_at_kst": received.isoformat(),
        "quote_at_kst": observed.isoformat(), "quote_date_source": "request_date", "ask": ask, "bid": bid,
        "ask_quantity": quantity, "spread": ask - bid,
    }


def save_quotes(db_path, run_id, sample):
    """Record quotes only after the decision is committed. A quote is never a fill."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        if not conn.execute("SELECT 1 FROM market_betting_close_samples WHERE run_id=?", (run_id,)).fetchone():
            return
    quotes = {}
    if sample["session_confirmed"] and sample["before_auction"]:
        decision_at = datetime.fromisoformat(sample["decision_at_kst"])
        for ticker in sample["selected"]:
            quotes[ticker] = _quote(ticker, decision_at)
            if quotes[ticker]["status"] == "window_closed":
                break
            clock.sleep(0.1)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE market_betting_close_samples SET quotes_json=? WHERE run_id=? AND quotes_json IS NULL",
                     (json.dumps(quotes, ensure_ascii=False), run_id))
