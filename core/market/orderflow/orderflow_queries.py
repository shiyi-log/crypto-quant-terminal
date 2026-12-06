"""Read-only order-flow projections shared by current and legacy HTTP routes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import inspect
import re

from core.market.orderflow.orderflow_detector import METHOD_VERSION as SURGE_METHOD_VERSION
from core.market.orderflow.orderflow_projection import DEFAULT_HORIZONS, project_surge_observation

SURGE_PAIRS = ("BTC/USDT:USDT", "ETH/USDT:USDT")


@dataclass(frozen=True, slots=True)
class SurgeQuery:
    market: str
    pair: str | None
    timeframe: str
    status: str | None
    limit: int | None
    start: int | None
    end: int | None


def parse_surge_query(
    query: Mapping[str, Sequence[str]], *, allow_status: bool = False,
    allow_limit: bool = False, allow_bounds: bool = False,
) -> SurgeQuery:
    """Validate filters shared by the order-flow HTTP entry points."""
    names = ["pair", "market", "timeframe"]
    if allow_status:
        names.append("status")
    if allow_limit:
        names.append("limit")
    if allow_bounds:
        names.extend(("start", "end"))
    for name in names:
        if len(query.get(name, [])) > 1:
            raise ValueError(f"{name} 只能指定一次")

    market = (query.get("market") or ["futures"])[0].strip().lower()
    if market != "futures":
        raise ValueError("market 仅支持 futures")
    pair = (query.get("pair") or [None])[0]
    if pair is not None:
        pair = pair.strip().upper()
        if pair not in SURGE_PAIRS:
            raise ValueError("pair 仅支持 BTC/USDT:USDT 或 ETH/USDT:USDT")
    timeframe = (query.get("timeframe") or ["5m"])[0]
    if timeframe != "5m":
        raise ValueError("timeframe 仅支持 5m")

    status = (query.get("status") or [None])[0] if allow_status else None
    if status is not None and status not in {"unknown", "matured", "invalid"}:
        raise ValueError("status 仅支持 unknown、matured 或 invalid")

    limit = None
    if allow_limit:
        value = (query.get("limit") or ["100"])[0]
        try:
            limit = _nonnegative_int(value)
        except ValueError:
            raise ValueError("limit 必须是 1 到 500 之间的整数") from None
        if not 1 <= limit <= 500:
            raise ValueError("limit 必须是 1 到 500 之间的整数")

    start = end = None
    if allow_bounds:
        try:
            start, end = (_timestamp_bound(query.get(name)) for name in ("start", "end"))
        except ValueError:
            raise ValueError("start 和 end 必须是有效的非负整数毫秒时间戳") from None
        if start is not None and end is not None and start > end:
            raise ValueError("start 不能晚于 end")
    return SurgeQuery(market, pair, timeframe, status, limit, start, end)


def _nonnegative_int(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError
    return int(value)


def _timestamp_bound(values: Sequence[str] | None) -> int | None:
    if not values:
        return None
    timestamp = _nonnegative_int(values[0])
    if timestamp > 9_007_199_254_740_991:
        raise ValueError
    return timestamp


def validate_surge_event_id(value: str) -> str:
    """Accept opaque identifiers after HTTP path decoding."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:._-]{0,255}", value):
        raise ValueError("event_id 非法")
    return value


def accepts_keywords(method, *names):
    """Adapt older store signatures without retrying internal TypeErrors."""
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    return any(parameter.kind == inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values()) or all(name in parameters for name in names)


def read_surge_list(store, query: SurgeQuery):
    """Read observations, applying version and time bounds before the page size."""
    read_revisions = getattr(store, "read_orderflow_surges", None)
    bounds = {name: value for name, value in (("start", query.start), ("end", query.end))
              if value is not None}
    if callable(read_revisions):
        read_kwargs = {"market": query.market, "pair": query.pair, "timeframe": query.timeframe,
                       "status": query.status, "limit": query.limit, "include_revisions": False}
        if accepts_keywords(read_revisions, "method_version"):
            read_kwargs["method_version"] = SURGE_METHOD_VERSION
        else:
            read_kwargs["limit"] = None
        if not bounds or accepts_keywords(read_revisions, *bounds):
            read_kwargs.update(bounds)
        else:
            # Older readers must return a broad page so bounds are applied before limiting.
            read_kwargs["limit"] = None
        items = read_revisions(**read_kwargs)
    else:
        list_observations = getattr(store, "list_surge_observations", None)
        if not callable(list_observations):
            return None
        read_kwargs = {name: value for name, value in bounds.items()
                       if accepts_keywords(list_observations, name)}
        items = list_observations(pair=query.pair, timeframe=query.timeframe,
                                  status=query.status, limit=None, **read_kwargs)

    items = [item for item in items if item.get("method_version") == SURGE_METHOD_VERSION]
    if query.start is not None:
        items = [item for item in items if int(item.get("timestamp", -1)) >= query.start]
    if query.end is not None:
        items = [item for item in items if int(item.get("timestamp", -1)) <= query.end]
    return {
        "items": items[:query.limit],
        "pair": query.pair,
        "timeframe": query.timeframe,
        "limit": query.limit,
        "method_version": SURGE_METHOD_VERSION,
        "maturity": {
            "unknown_is_unmatured": True,
            "unknown_excluded_from_performance_statistics": True,
            "performance_statistics_status_scope": "horizon",
            "overall_maturity_requires_all_horizons": True,
        },
    }


def read_surge_detail(store, event_id: str, query: SurgeQuery):
    """Prefer the canonical store projection; adapt older revision readers."""
    get_observation = getattr(store, "get_surge_observation", None)
    if callable(get_observation):
        item = get_observation(event_id)
        if isinstance(item, dict):
            item = dict(item)
            revisions = item.pop("revisions", item.pop("events", []))
            if (item.get("market", "futures") != query.market
                    or item.get("timeframe", "5m") != query.timeframe
                    or (query.pair is not None and item.get("pair") != query.pair)):
                return None
            return item, revisions if isinstance(revisions, list) else []

    read_revisions = getattr(store, "read_orderflow_surges", None)
    if not callable(read_revisions):
        return None
    read_kwargs = {"market": query.market, "pair": query.pair, "timeframe": query.timeframe,
                   "limit": None, "include_revisions": True}
    if accepts_keywords(read_revisions, "event_id"):
        read_kwargs["event_id"] = event_id
    rows = read_revisions(**read_kwargs)
    if not isinstance(rows, list):
        return None
    revisions = [row for row in rows if isinstance(row, dict) and row.get("event_id") == event_id]
    if not revisions:
        return None
    # Old adapters sometimes omit the observed marker and used the newest row in that case.
    return project_surge_observation(revisions, prefer_latest_if_unmarked=True)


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
        "horizons": {horizon: metrics() for horizon in DEFAULT_HORIZONS},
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
    selected_pairs = (pair,) if pair is not None else SURGE_PAIRS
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
