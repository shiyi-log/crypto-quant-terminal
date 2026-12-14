"""Offline contracts for the two-stage research v2 overlay."""

from fractions import Fraction
import importlib
from pathlib import Path

import pytest

from tests.test_research_protocol import family_spec


def api():
    try:
        return importlib.import_module("research_two_stage")
    except ModuleNotFoundError:
        pytest.fail("research_two_stage implementation is missing")


def family():
    return importlib.import_module("research_protocol").freeze_experiment_family(
        family_spec()
    )


def identities():
    return {key: char * 64 for key, char in zip(
        ("code_hash", "data_hash", "cost_hash", "risk_hash", "strategy_hash"),
        "abcde",
    )}


def inference(frozen):
    return {
        "protocol_version": "validation-block-bootstrap-v2",
        "family_sha256": frozen.sha256,
        "inference_sha256": "1" * 64,
        "identities": identities(),
        "selection_policy_sha256": "2" * 64,
        "holdout_policy_sha256": "3" * 64,
        "seed": 7,
    }


def mappings(frozen):
    return [
        {
            "config_id": row["config_id"],
            "attempt_id": f"attempt-{n}",
            "producer_id": "worker-1",
            "inference_sha256": "1" * 64,
            "stage": "validation",
        }
        for n, row in enumerate(frozen.to_dict()["configurations"])
    ]


def test_freeze_plan_requires_every_validation_configuration_and_freezes_policies():
    frozen = family()
    plan = api().freeze_validation_plan(
        frozen,
        inference(frozen),
        attempt_mappings=mappings(frozen),
        selection_policy={"version": "pair-select-v1", "alpha": "0.05"},
        holdout_policy={"version": "holdout-pair-bootstrap-v1", "replicates": 99999},
    )
    value = plan.to_dict()
    assert value["protocol_version"] == "research-two-stage-v2"
    assert value["validation"]["configuration_count"] == 12
    assert value["validation"]["registration_order_verified"] is False
    assert value["holdout"]["calculator_available"] is False
    assert value["acceptance_eligible"] is False
    assert value["production_authorized"] is False
    original = plan.canonical_json
    value["validation"]["attempts"].clear()
    assert plan.canonical_json == original


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "duplicate",
        "wrong-family",
        "wrong-stage",
        "wrong-inference",
    ],
)
def test_plan_rejects_incomplete_or_misbound_attempt_grid(change):
    frozen = family()
    rows = mappings(frozen)
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows[-1] = dict(rows[-2])
    elif change == "wrong-family":
        rows[0]["family_sha256"] = "f" * 64
    elif change == "wrong-stage":
        rows[0]["stage"] = "final_holdout"
    else:
        rows[0]["inference_sha256"] = "9" * 64
    with pytest.raises(ValueError):
        api().freeze_validation_plan(
            frozen, inference(frozen), attempt_mappings=rows,
            selection_policy={"version": "pair-select-v1", "alpha": "0.05"},
            holdout_policy={"version": "holdout-pair-bootstrap-v1", "replicates": 99999},
        )


def test_selection_oracle_uses_exact_values_and_deterministic_tie_breaking():
    policy = {"version": "pair-select-v1", "alpha": "0.05"}
    results = [
        {"config_id": "base-b", "stress_config_id": "stress-b",
         "adjusted_p": Fraction(1, 100), "lower_bound": Fraction(3, 10),
         "stress_adjusted_p": Fraction(1, 100), "stress_lower_bound": Fraction(3, 10),
         "execution_gates_passed": True},
        {"config_id": "base-a", "stress_config_id": "stress-a",
         "adjusted_p": Fraction(1, 100), "lower_bound": Fraction(3, 10),
         "stress_adjusted_p": Fraction(1, 100), "stress_lower_bound": Fraction(3, 10),
         "execution_gates_passed": True},
    ]
    selected = api().select_validation_pair(results, policy)
    assert selected["config_id"] == "base-a"
    assert selected["stress_config_id"] == "stress-a"


def test_selection_refuses_unknown_stress_or_execution_gate():
    result = {
        "config_id": "base-a", "stress_config_id": "stress-a",
        "adjusted_p": Fraction(1, 100), "lower_bound": Fraction(1, 10),
        "stress_adjusted_p": Fraction(1, 100), "stress_lower_bound": Fraction(1, 10),
        "execution_gates_passed": False,
    }
    assert api().select_validation_pair([result], {"version": "pair-select-v1", "alpha": "0.05"}) is None


def test_holdout_claim_is_explicitly_unavailable_and_never_issues_ticket():
    frozen = family()
    plan = api().freeze_validation_plan(
        frozen, inference(frozen), attempt_mappings=mappings(frozen),
        selection_policy={"version": "pair-select-v1", "alpha": "0.05"},
        holdout_policy={"version": "holdout-pair-bootstrap-v1", "replicates": 99999},
    )
    refusal = api().claim_holdout_v2(plan, selection={"status": "selected"})
    assert refusal == {"execution_ticket": False, "status": "not_estimable",
                       "reason_codes": ["holdout_calculator_unavailable"]}


def test_migration_adds_only_append_only_v2_tables_and_replica_guards():
    sql = (Path(__file__).resolve().parents[1] / "database/demo_migrations/0008_research_two_stage.sql").read_text()
    for table in (
        "refactor_research_inferences_v2",
        "refactor_research_validation_results_v2",
        "refactor_research_selections_v2",
        "refactor_research_candidate_results_v2",
    ):
        assert f"CREATE TABLE {table}" in sql
        assert f"{table}_immutable" in sql
    assert "ENABLE ALWAYS TRIGGER" in sql
    assert "DROP TABLE" not in sql.upper()
