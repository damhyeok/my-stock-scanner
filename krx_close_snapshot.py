"""Price and KIS KRX cumulative turnover as of the regular close, not a live quote."""


class CloseRankingIncomplete(RuntimeError):
    def __init__(self, message, tickers=()):
        super().__init__(message)
        self.tickers = tuple(tickers)


def rank_with_delayed_retry(rows, get_close, retry_missing, wait, **options):
    """Keep the cached verified snapshots and recheck only unresolved contenders."""
    try:
        return rank_at_close(rows, get_close, **options)
    except CloseRankingIncomplete as error:
        pending = [ticker for ticker in error.tickers if retry_missing(ticker, check_only=True)]
        if not pending:
            raise
    wait(120)
    for ticker in pending:
        retry_missing(ticker)
    return rank_at_close(rows, get_close, **options)


def _positive_int(value):
    try:
        result = int(str(value))
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def inspect_close_snapshot(payload, trade_date):
    if payload.get("rt_cd") != "0":
        return None, "provider_rejected"
    output = payload.get("output2")
    if not isinstance(output, list) or any(not isinstance(row, dict) for row in output):
        return None, "invalid_minute_output"
    if not output:
        return None, "empty_minute_output"
    # A closing auction can run past 15:30. Stop before KRX time-out
    # closing-price trading opens at 15:40; never use a pre-auction quote.
    rows = [
        row for row in output
        if row.get("stck_bsop_date") == trade_date
        and "153000" <= str(row.get("stck_cntg_hour", "")) < "154000"
    ]
    if not rows:
        reason = ("no_regular_close_bar" if any(row.get("stck_bsop_date") == trade_date
                                               for row in output) else "wrong_trade_date")
        return None, reason
    row = max(rows, key=lambda item: item["stck_cntg_hour"])
    close = _positive_int(row.get("stck_prpr"))
    value = _positive_int(row.get("acml_tr_pbmn"))
    if not close:
        return None, "invalid_close_price"
    if not value:
        return None, "invalid_close_turnover"
    return {"close": close, "trading_value": value}, None


def close_snapshot(payload, trade_date):
    return inspect_close_snapshot(payload, trade_date)[0]


def inspect_intraday_close_fallback(minutes, executions, trade_date):
    """Verify the actual auction print, not the flat synthetic post-auction bars."""
    minute_rows = minutes.get("output2")
    trade_rows = executions.get("output2")
    if (minutes.get("rt_cd") != "0" or executions.get("rt_cd") != "0"
            or not isinstance(minute_rows, list) or not isinstance(trade_rows, list)
            or any(not isinstance(row, dict) for row in minute_rows + trade_rows)):
        return None
    expected = {f"15{minute:02d}00" for minute in range(29, 40)}
    window = [row for row in minute_rows if row.get("stck_bsop_date") == trade_date
              and row.get("stck_cntg_hour") in expected]
    by_time = {row["stck_cntg_hour"]: row for row in window}
    if len(window) != len(expected) or by_time.keys() != expected:
        return None
    post = [by_time[t] for t in sorted(expected - {"152900"})]
    actual = [row for row in post if _positive_int(row.get("cntg_vol"))]
    if not actual:
        return None
    last = actual[-1]
    minute = last["stck_cntg_hour"]
    price = _positive_int(last.get("stck_prpr"))
    amount = _positive_int(last.get("acml_tr_pbmn"))
    previous = _positive_int(by_time["152900"].get("acml_tr_pbmn"))
    if not price or not amount or not previous or amount <= previous:
        return None
    for row in post:
        if row["stck_cntg_hour"] > minute and (_positive_int(row.get("stck_prpr")) != price
                or _positive_int(row.get("acml_tr_pbmn")) != amount
                or str(row.get("cntg_vol")) != "0"):
            return None
    trades = [row for row in trade_rows
              if isinstance(row.get("stck_cntg_hour"), str) and len(row["stck_cntg_hour"]) == 6
              and row["stck_cntg_hour"].isdigit() and "153000" <= row["stck_cntg_hour"] < "154000"
              and row.get("stck_bsop_date", trade_date) == trade_date]
    if not trades:
        return None
    trade = max(trades, key=lambda row: row["stck_cntg_hour"])
    trade_prices = [_positive_int(trade[key]) for key in ("stck_prpr", "stck_pbpr") if key in trade]
    if (trade["stck_cntg_hour"][:4] != minute[:4] or not trade_prices
            or any(value != price for value in trade_prices)):
        return None
    return {"close": price, "trading_value": amount}


def _reference_price(row):
    # Use the coherent comparison base of the candidate quote. The minute
    # response's output1 header is not tied to the requested historical date.
    sign = str(row.get("prdy_vrss_sign", ""))
    try:
        diff = abs(int(str(row.get("prdy_vrss"))))
    except (TypeError, ValueError):
        return None
    if sign == "3" and not diff:
        return row["close"]
    if sign in {"1", "2", "4", "5"}:
        return row["close"] - diff if sign in {"1", "2"} else row["close"] + diff
    return None


def rank_at_close(rows, get_close, limit=60, report_issue=None):
    """Use post-close rank turnover only as a candidate upper bound, never as output."""
    rows = sorted(rows, key=lambda row: (-row["trading_value"], row["ticker"]))
    verified = []
    unresolved = []
    for row in rows:
        upper = row["trading_value"]
        if len(verified) == limit and upper < verified[-1]["trading_value"]:
            break
        snapshot = get_close(row["ticker"])
        if snapshot is None:
            unresolved.append(row)
            continue
        if snapshot["trading_value"] > upper:
            raise RuntimeError(f"KRX close turnover exceeds KIS rank bound: {row['ticker']}")
        # KIS candidate market cap was built from last price * listed shares.
        shares = round(row["market_cap"] / row["close"]) if row["close"] > 0 else 0
        reference = _reference_price(row)
        if not shares or not reference or reference <= 0:
            if report_issue is not None:
                report_issue(row["ticker"], "invalid_listed_shares" if not shares else "invalid_reference_price")
            unresolved.append(row)
            continue
        verified.append(dict(row, **snapshot,
                             market_cap=shares * snapshot["close"],
                             fluctuation_rate=round((snapshot["close"] - reference) * 100 / reference, 2)))
        verified.sort(key=lambda item: (-item["trading_value"], item["ticker"]))
        del verified[limit:]
    if len(verified) < limit:
        raise CloseRankingIncomplete(
            f"KRX close ranked data incomplete: {len(verified)}/{limit}",
            (row["ticker"] for row in unresolved),
        )
    floor = verified[-1]["trading_value"]
    blocking = [row["ticker"] for row in unresolved if row["trading_value"] >= floor]
    if blocking:
        raise CloseRankingIncomplete(
            f"KRX close snapshot missing for ranking candidates: {', '.join(blocking)}", blocking,
        )
    return verified
