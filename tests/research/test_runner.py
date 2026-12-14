from __future__ import annotations

import json
import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from apps.research.runner import ArchiveFormatError, ArchiveRecord, ResearchRunner, _stress_passed, load_archive
from packages.research_protocol import StrategyIdentity


def _row(day: int, *, include_costs: bool = True) -> dict[str, object]:
    timestamp = datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=day)
    timestamp_ms = int(timestamp.timestamp() * 1000)
    initial_equity = 1000 * (1.00028**day)
    equity = initial_equity * 1.00028
    row: dict[str, object] = {
        "timestamp": timestamp.isoformat(),
        "gross_return": 0.0003,
        "initial_equity": initial_equity,
        "equity": equity,
        "equity_path": [
            {
                "timestamp_ms": timestamp_ms + step * 900_000,
                "equity": initial_equity + (equity - initial_equity) * step / 96,
            }
            for step in range(97)
        ],
        "max_position_fraction": 0.08,
    }
    if include_costs:
        row.update({"fee_return": 0.00001, "funding_return": 0.0, "slippage_return": 0.00001})
    return row


def test_runner_accepts_complete_three_year_archive(tmp_path) -> None:
    path = tmp_path / "archive.jsonl"
    rows = [_row(day) for day in range(1095)]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    records = load_archive(path)
    t0_ms = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    identity = StrategyIdentity.freeze(
        strategy_id="test-cs-momentum",
        version="1",
        universe={"top_n": 50},
        features={"periods": ["15m", "1h", "4h", "1d"]},
        portfolio={"gross_limit": "1.5"},
        costs={"model": "per-fill"},
        risk={"drawdown_limit": "0.10"},
        data_manifest={"archive": "three-year-fixture"},
        created_at_ms=int(datetime(2022, 1, 1, tzinfo=UTC).timestamp() * 1000),
    )
    candidate_manifest = tmp_path / "candidates.json"
    candidate_manifest.write_text(json.dumps({
        "registered_at_ms": int(datetime(2022, 12, 1, tzinfo=UTC).timestamp() * 1000),
        "t0_ms": t0_ms,
        "strategy_identity_hash": identity.identity_hash,
        "candidate_ids": ["candidate-a", "candidate-b", "candidate-c"],
    }), encoding="utf-8")
    archive_hash = hashlib.sha256(path.name.encode() + b"\0" + path.read_bytes() + b"\0").hexdigest()
    fills = []
    for day, row in enumerate(rows):
        initial_equity = float(row["initial_equity"])
        fills.append({
            "trade_id": f"fill-{day}",
            "symbol": "BTCUSDT",
            "timestamp_ms": int((datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=day)).timestamp() * 1000),
            "side": "BUY",
            "quantity": 1,
            "expected_price": 100,
            "actual_price": 100 + initial_equity * 0.00001,
            "commission_asset": "USDT",
            "commission_usdt": initial_equity * 0.00001,
        })
    cost_manifest = tmp_path / "costs.json"
    cost_manifest.write_text(json.dumps({"archive_sha256": archive_hash, "fills": fills, "funding": []}), encoding="utf-8")
    report = ResearchRunner(
        records,
        archive_path=str(path),
        candidate_count=3,
        strategy_identity=identity,
        candidate_evidence_path=str(candidate_manifest),
        cost_evidence_path=str(cost_manifest),
        n_resamples=100,
    ).run(t0_ms=t0_ms)

    assert report.decision == "passed"
    assert report.evidence["candidate_count"] == 3
    assert report.evidence["candidate_manifest_sha256"]
    assert report.evidence["cost_manifest_sha256"]
    assert report.forward["acceptance"]["annualized_return"] > 0.08
    assert report.forward["acceptance"]["maximum_drawdown"] == 0


def test_runner_does_not_infer_forward_window_from_archive_end(tmp_path) -> None:
    path = tmp_path / "archive.json"
    path.write_text(json.dumps([_row(0)]), encoding="utf-8")
    report = ResearchRunner(load_archive(path), archive_path=str(path)).run()

    assert report.t0_ms is None
    assert report.decision == "insufficient_evidence"
    assert "day_window" in report.reasons
    assert "window_preregistration" in report.reasons


def test_missing_cost_field_is_never_treated_as_zero(tmp_path) -> None:
    path = tmp_path / "archive.json"
    path.write_text(json.dumps([_row(0, include_costs=False)]), encoding="utf-8")

    with pytest.raises(ArchiveFormatError, match="missing required field"):
        load_archive(path)


def test_directory_archive_rejects_duplicate_timestamps(tmp_path) -> None:
    (tmp_path / "a.json").write_text(json.dumps([_row(0)]), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps([_row(0)]), encoding="utf-8")

    with pytest.raises(ArchiveFormatError, match="duplicate timestamps"):
        load_archive(tmp_path)


def test_stress_uses_intraday_path_for_drawdown() -> None:
    record = ArchiveRecord.from_mapping(
        {
            "timestamp_ms": 1_609_459_200_000,
            "gross_return": 0.01,
            "fee_return": 0.0,
            "funding_return": 0.0,
            "slippage_return": 0.0,
            "initial_equity": 1000.0,
            "equity": 1010.0,
            "equity_path": [
                {"timestamp_ms": 1_609_459_200_000, "equity": 1000.0},
                {"timestamp_ms": 1_609_460_100_000, "equity": 880.0},
                {"timestamp_ms": 1_609_461_000_000, "equity": 1010.0},
            ],
        }
    )

    assert _stress_passed([record], funding=False, drawdown_limit=0.10) is False
