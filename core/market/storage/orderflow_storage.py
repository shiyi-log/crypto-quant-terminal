"""PostgreSQL order-flow revision queries and statistics."""

import copy

from core.market.storage.storage_values import number, serializable, timestamp


def read_orderflow_surges(conn, *, market="futures", pair=None, timeframe="5m", status=None,
                          limit=100, include_revisions=False, start=None, end=None, event_id=None,
                          method_version=None):
    """Project the latest fact before status filtering and final limiting."""
    conditions, params = [], []
    for key, value in (("market", market), ("pair", pair), ("timeframe", timeframe),
                       ("event_id", event_id), ("method_version", method_version)):
        if value is not None:
            conditions.append(key + "=%s")
            params.append(str(value).upper() if key == "pair" else str(value))
    if start is not None:
        conditions.append("timestamp >= %s")
        params.append(timestamp(start))
    if end is not None:
        conditions.append("timestamp <= %s")
        params.append(timestamp(end))
    if start is not None and end is not None and timestamp(start) > timestamp(end):
        raise ValueError("start 不能晚于 end")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    if include_revisions:
        query = "SELECT * FROM orderflow_surge_events" + where
        status_prefix = " AND " if conditions else " WHERE "
    else:
        # Latest revision facts and observation completion are separate:
        # a single 5m result is mature, while the observation stays unknown
        # until the full default set is available.  This SQL projection
        # must run before filtering status or applying the caller's limit.
        query = ("""WITH scoped AS (SELECT * FROM orderflow_surge_events""" + where + """),
            latest AS (SELECT DISTINCT ON (event_id) * FROM scoped
                ORDER BY event_id,revision_no DESC),
            latest_horizons AS (SELECT DISTINCT ON (event_id,result->>'horizon')
                event_id,result->>'horizon' AS horizon,status,result
                FROM scoped WHERE revision_kind='maturity' AND result->>'horizon' IS NOT NULL
                ORDER BY event_id,result->>'horizon',revision_no DESC),
            completion AS (SELECT event_id,
                array_agg(horizon ORDER BY CASE horizon WHEN '5m' THEN 1 WHEN '30m' THEN 2
                    WHEN '1h' THEN 3 WHEN '4h' THEN 4 ELSE 5 END)
                FILTER (WHERE status='matured' AND COALESCE(result->>'status','matured')='matured')
                    AS completed_horizons,
                COUNT(*) FILTER (WHERE horizon IN ('5m','30m','1h','4h') AND status='matured'
                    AND COALESCE(result->>'status','matured')='matured') AS completed_count
                FROM latest_horizons GROUP BY event_id)
            SELECT latest.*,
                CASE WHEN COALESCE(completion.completed_count,0)=4 THEN 'matured'
                     WHEN latest.status='invalid' THEN 'invalid' ELSE 'unknown' END AS projected_status,
                COALESCE(completion.completed_horizons,ARRAY[]::TEXT[]) AS completed_horizons,
                ARRAY['5m','30m','1h','4h']::TEXT[] AS required_horizons
                FROM latest LEFT JOIN completion USING (event_id)""")
        query = "SELECT * FROM (" + query + ") AS projected"
        status_prefix = " WHERE "
    if status is not None:
        if status not in {"unknown", "matured", "invalid"}:
            raise ValueError("突增事件 status 必须是 unknown、matured 或 invalid")
        query += status_prefix + ("status=%s" if include_revisions else "projected_status=%s")
        params.append(status)
    query += " ORDER BY timestamp DESC,event_id,revision_no DESC"
    if limit is not None:
        query += " LIMIT %s"
        params.append(max(0, int(limit)))
    rows = conn.execute(query, params).fetchall()
    result = []
    for row in rows:
        # Flat fields keep older importers useful; row metadata and nested
        # immutable facts take precedence over similarly named payload keys.
        projected = copy.deepcopy(row.get("observation") or {})
        projected.update(copy.deepcopy(row.get("payload") or {}))
        projected.update(row)
        if not include_revisions:
            projected["revision_status"] = projected["status"]
            projected["status"] = projected.pop("projected_status")
        result.append(projected)
    return serializable(result)

def surge_stats(conn, *, pair=None, timeframe=None, horizon="1h", method_version=None):
    """Counts use latest observations; returns use one result per horizon.

    The pair summary names its selected horizon explicitly.  All other
    horizons remain available separately, and costs stay unknown unless
    an execution/fee evidence source is introduced.
    """
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    scope = dict(market="futures", pair=pair, timeframe=timeframe or "5m",
                 limit=None, method_version=method_version)
    rows = read_orderflow_surges(conn, **scope)
    def counts():
        return {"total": 0, "unknown": 0, "matured": 0, "invalid": 0, "known": 0}
    result = counts()
    result["total"] = len(rows)
    pair_names = [pair] if pair is not None else ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    by_pair = {name: {"pair": name, **counts()} for name in pair_names}
    for row in rows:
        status = row.get("status", "unknown")
        result[status] = result.get(status, 0) + 1
        if status == "matured":
            result["known"] += 1
        pair_key = row.get("pair")
        entry = by_pair.setdefault(pair_key, {"pair": pair_key, **counts()})
        entry["total"] += 1
        entry[status] = entry.get(status, 0) + 1
        if status == "matured":
            entry["known"] += 1
    revisions = read_orderflow_surges(conn, include_revisions=True, **scope)
    latest_results = {}
    for revision in revisions:
        mature_result = revision.get("result")
        if revision.get("revision_kind") != "maturity" or not isinstance(mature_result, dict):
            continue
        horizon_key = mature_result.get("horizon")
        if not isinstance(horizon_key, str) or not horizon_key:
            continue
        key = (revision["event_id"], horizon_key)
        previous = latest_results.get(key)
        if previous is None or revision["revision_no"] > previous["revision_no"]:
            latest_results[key] = revision
    samples = {}
    for (_event_id, horizon_key), revision in latest_results.items():
        mature_result = revision["result"]
        if revision.get("status") != "matured" or mature_result.get("status", "matured") != "matured":
            continue
        pair_key = revision["pair"]
        for bucket in ((None, horizon_key), (pair_key, horizon_key)):
            values = samples.setdefault(bucket, {"return": [], "mfe": [], "mae": []})
            for metric in values:
                value = mature_result.get(metric)
                if value is not None:
                    try:
                        values[metric].append(number(value, metric))
                    except (ValueError, TypeError, OverflowError):
                        continue
    def metric_summary(values=None):
        values = values or {"return": [], "mfe": [], "mae": []}
        returns = values["return"]
        return {"sample_count": len(returns),
                "gross_return_mean": sum(returns) / len(returns) if returns else None,
                "win_rate": sum(value > 0 for value in returns) / len(returns) if returns else None,
                "mfe_mean": sum(values["mfe"]) / len(values["mfe"]) if values["mfe"] else None,
                "mae_mean": sum(values["mae"]) / len(values["mae"]) if values["mae"] else None,
                "required_fee_rate": None, "actual_fee_rate": None}
    horizons = list(dict.fromkeys(["5m", "30m", "1h", "4h", *sorted({key[1] for key in samples})]))
    result["horizons"] = {key: metric_summary(samples.get((None, key))) for key in horizons}
    result.update(metric_summary(samples.get((None, str(horizon)))))
    result["statistics_horizon"] = str(horizon)
    if method_version is not None:
        result["method_version"] = str(method_version)
    result["unknown_excluded_from_performance_statistics"] = True
    result["invalid_excluded_from_performance_statistics"] = True
    for pair_key, entry in by_pair.items():
        entry["horizons"] = {key: metric_summary(samples.get((pair_key, key))) for key in horizons}
        entry.update(metric_summary(samples.get((pair_key, str(horizon)))))
        entry["statistics_horizon"] = str(horizon)
    result["by_pair"] = list(by_pair.values())
    return result
