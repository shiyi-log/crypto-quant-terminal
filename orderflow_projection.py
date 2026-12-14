"""Pure order-flow observation projection shared by storage and read APIs."""

from copy import deepcopy

DEFAULT_HORIZONS = ("5m", "30m", "1h", "4h")


def project_surge_observation(revisions, *, prefer_latest_if_unmarked=False):
    """Rebuild an observation and its ordered history from nonempty revisions."""
    ordered = sorted(revisions, key=lambda row: (row.get("revision_no", 0), row.get("created_at") or ""))
    fallback = ordered[-1] if prefer_latest_if_unmarked else ordered[0]
    original = next((row for row in ordered if row.get("revision_kind") == "observed"), fallback)
    observation = deepcopy(original)
    latest_horizons = {}
    for revision in ordered:
        result = revision.get("result")
        if revision.get("revision_kind") != "maturity" or not isinstance(result, dict):
            continue
        horizon = result.get("horizon")
        if horizon in DEFAULT_HORIZONS:
            latest_horizons[horizon] = revision

    completed = []
    for horizon in DEFAULT_HORIZONS:
        revision = latest_horizons.get(horizon)
        if (revision is not None and revision.get("status") == "matured"
                and revision["result"].get("status", "matured") == "matured"):
            completed.append(horizon)
    observation["completed_horizons"] = completed
    observation["required_horizons"] = list(DEFAULT_HORIZONS)
    observation["status"] = (
        "matured" if len(completed) == len(DEFAULT_HORIZONS)
        else "invalid" if ordered[-1].get("status") == "invalid"
        else "unknown"
    )
    return observation, ordered
