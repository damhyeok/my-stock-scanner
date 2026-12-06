"""Price and KIS KRX cumulative turnover as of the regular close, not a live quote."""


def _positive_int(value):
    try:
        result = int(str(value))
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def close_snapshot(payload, trade_date):
    if payload.get("rt_cd") != "0":
        return None
    # A closing auction can run past 15:30. Stop before KRX time-out
    # closing-price trading opens at 15:40; never use a pre-auction quote.
    rows = [
        row for row in payload.get("output2") or []
        if row.get("stck_bsop_date") == trade_date
        and "153000" <= str(row.get("stck_cntg_hour", "")) < "154000"
    ]
    if not rows:
        return None
    row = max(rows, key=lambda item: item["stck_cntg_hour"])
    close = _positive_int(row.get("stck_prpr"))
    value = _positive_int(row.get("acml_tr_pbmn"))
    return {"close": close, "trading_value": value} if close and value else None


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


def rank_at_close(rows, get_close, limit=60):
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
            unresolved.append(row)
            continue
        verified.append(dict(row, **snapshot,
                             market_cap=shares * snapshot["close"],
                             fluctuation_rate=round((snapshot["close"] - reference) * 100 / reference, 2)))
        verified.sort(key=lambda item: (-item["trading_value"], item["ticker"]))
        del verified[limit:]
    if len(verified) < limit:
        raise RuntimeError(f"KRX close ranked data incomplete: {len(verified)}/{limit}")
    floor = verified[-1]["trading_value"]
    blocking = [row["ticker"] for row in unresolved if row["trading_value"] >= floor]
    if blocking:
        raise RuntimeError(f"KRX close snapshot missing for ranking candidates: {', '.join(blocking)}")
    return verified
