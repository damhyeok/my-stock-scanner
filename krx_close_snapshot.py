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
