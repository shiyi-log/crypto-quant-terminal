"""Read-only order-flow projections shared by current and legacy HTTP routes."""

import inspect

from orderflow_detector import METHOD_VERSION as SURGE_METHOD_VERSION


def accepts_keywords(method, *names):
    """Adapt older store signatures without retrying internal TypeErrors."""
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    return any(parameter.kind == inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values()) or all(name in parameters for name in names)


def _zero_stats(pair=None):
    """A missing online sample has a known count and unknown performance."""
    def metrics():
        return {"sample_count": 0, "gross_return_mean": None,
                "win_rate": None, "mfe_mean": None, "mae_mean": None,
                "required_fee_rate": None, "actual_fee_rate": None}

    return {
        **({"pair": pair} if pair is not None else {}),
        "total": 0, "unknown": 0, "matured": 0, "invalid": 0, "known": 0,
        **metrics(), "statistics_horizon": "1h",
        "horizons": {horizon: metrics() for horizon in ("5m", "30m", "1h", "4h")},
    }


def read_warmup(store, pair):
    """Read the collector's warmup status in the caller's pair scope."""
    read_status = getattr(store, "get_document", None)
    stream_status = read_status("market_stream_status.json", {}) if callable(read_status) else {}
    warmup = stream_status.get("surge_warmup", {}) if isinstance(stream_status, dict) else {}
    if not isinstance(warmup, dict):
        return {}
    if pair is None:
        return warmup
    return {pair: warmup[pair]} if pair in warmup else {}


def read_surge_statistics(store, *, market, pair, timeframe):
    """Project scoped observations and warmup; None means no compatible reader."""
    raw = None
    stats_method = getattr(store, "surge_stats", None)
    if not callable(stats_method):
        stats_method = getattr(store, "get_surge_stats", None)
    if callable(stats_method) and accepts_keywords(stats_method, "method_version"):
        stats_kwargs = {"pair": pair, "timeframe": timeframe,
                        "method_version": SURGE_METHOD_VERSION}
        if not accepts_keywords(stats_method, "timeframe"):
            stats_kwargs.pop("timeframe")
        raw = stats_method(**stats_kwargs)
    if not isinstance(raw, dict):
        read_revisions = getattr(store, "read_orderflow_surges", None)
        if not callable(read_revisions):
            return None
        read_kwargs = {"market": market, "pair": pair, "timeframe": timeframe,
                       "limit": None, "include_revisions": False}
        if accepts_keywords(read_revisions, "method_version"):
            read_kwargs["method_version"] = SURGE_METHOD_VERSION
        rows = [row for row in read_revisions(**read_kwargs)
                if row.get("method_version") == SURGE_METHOD_VERSION]
        by_pair = {}
        for row in rows:
            key = row.get("pair") or "unknown"
            bucket = by_pair.setdefault(key, {"total": 0, "unknown": 0, "matured": 0, "invalid": 0, "known": 0})
            bucket["total"] += 1
            status = row.get("status") or "unknown"
            bucket[status] = bucket.get(status, 0) + 1
            if status == "matured":
                bucket["known"] += 1
        summary = {"total": sum(item["total"] for item in by_pair.values()),
                   "unknown": sum(item["unknown"] for item in by_pair.values()),
                   "matured": sum(item["matured"] for item in by_pair.values()),
                   "invalid": sum(item["invalid"] for item in by_pair.values()),
                   "known": sum(item["known"] for item in by_pair.values())}
        raw = {**summary, "by_pair": by_pair}

    raw = dict(raw)
    by_pair = raw.get("by_pair", raw.get("pairs", {}))
    pairs = ({str(row.get("pair")): row for row in by_pair if isinstance(row, dict)}
             if isinstance(by_pair, list) else dict(by_pair) if isinstance(by_pair, dict) else {})
    selected_pairs = [pair] if pair is not None else ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    if pair is not None:
        pairs = {key: value for key, value in pairs.items() if key == pair}
    for pair_name in selected_pairs:
        bucket = pairs.get(pair_name)
        if not isinstance(bucket, dict) or not bucket.get("total"):
            zero = _zero_stats(pair_name)
            bucket = {**zero, **(bucket or {})}
            bucket["horizons"] = {**zero["horizons"], **(bucket.get("horizons") or {})}
            pairs[pair_name] = bucket
    by_pair = list(pairs.values()) if isinstance(by_pair, list) else pairs
    summary = {key: value for key, value in raw.items() if key not in {"by_pair", "pairs"}}
    summary["method_version"] = SURGE_METHOD_VERSION
    if not summary.get("total"):
        zero = _zero_stats()
        summary = {**zero, **summary}
        summary["horizons"] = {**zero["horizons"], **(summary.get("horizons") or {})}
    # Keep the maturity semantics explicit for callers that display
    # performance metrics alongside the sample counts.
    return {
        **summary,
        "summary": summary,
        "by_pair": by_pair,
        "pairs": pairs,
        "warmup": read_warmup(store, pair),
        "market": market,
        "timeframe": timeframe,
        "limitations": ["各窗口 unknown 结果不计入该窗口表现；整体状态待四窗口完成，已成熟窗口即时统计"],
    }
