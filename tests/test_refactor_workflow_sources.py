"""新重构后端必须进入 CI 与 CD 的源码检查清单。"""

from pathlib import Path
import shlex

import pytest

ROOT = Path(__file__).resolve().parents[1]
FORMER_ROOT_LAUNCHERS = {
    "auth_service.py", "serve_web.py", "data_sync.py", "market_stream.py", "market_live.py",
    "strategy_lab_service.py",
}


@pytest.mark.parametrize("workflow", ["ci.yml", "cd.yml"])
@pytest.mark.parametrize("command", ["python -m compileall -q", "ruff check"])
def test_refactor_backend_modules_are_compiled_and_linted_in_ci_and_cd(workflow, command):
    required = {
        "core/research/strategies/strategy_2x2_experiment.py",
        "core/research/strategies/strategy_2x2_scope.py",
        "core/research/strategies/strategy_factorial_signals.py",
        "core/research/strategies/strategy_factorial.py",
        "core/research/strategies/strategy_fnew_signals.py",
        "core/research/strategies/strategy_fnew.py",
        "core/research/strategies/strategy_microstructure.py",
        "core/research/strategies/strategy_pair_signals.py",
        "core/research/strategies/strategy_signals.py",
        "core/research/strategies/strategy_simulation.py",
        "run.py",
        *(f"core/runtime/entrypoints/{name}" for name in FORMER_ROOT_LAUNCHERS),
        "core/runtime/manage.py",
        "core/runtime/service_log_view.py",
        "core/demo/evidence/demo_acceptance_service.py",
        "core/demo/evidence/demo_account_collector.py",
        "core/demo/evidence/demo_collection_run.py",
        "core/demo/exchange/binance/binance_demo_adapter.py",
        "core/demo/exchange/binance/binance_demo_credentials.py",
        "core/demo/storage/demo_command_store.py",
        "core/demo/storage/demo_conditional_store.py",
        "core/demo/storage/demo_evidence_store.py",
        "core/demo/storage/demo_risk_reservation_store.py",
        "core/demo/storage/demo_schema.py",
        "core/demo/storage/demo_store.py",
        "core/demo/evidence/demo_equity_observation.py",
        "core/demo/runtime/demo_safety_runtime.py",
        "core/demo/evidence/demo_archive_providers.py",
        "core/research/research_artifact_verifier.py",
        "core/research/research_ledger.py",
        "core/research/research_registry_store.py",
        "core/research/research_statistics.py",
        "core/research/research_two_stage.py",
        "core/research/strategy_lab_service.py",
        "core/shared/evidence_redaction.py",
        "core/api/iterations_api.py",
        "core/execution/audit/trading_audit.py",
        "core/market/features/orderbook_feature_service.py",
        "tools/shot.py",
        "tools/database_backup.py",
        "tools/database_restore_verification.py",
    }
    source = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    # 分别检查两个实际命令，避免模块仅在注释或另一条命令中出现而漏检。
    assert source.count(command) == 1
    body = source.split(command, 1)[1]
    arguments = set()
    for line in body.splitlines():
        if line.strip().startswith(("- name:", "uv run ")):
            break
        # CD 使用 shell 续行；逐行移除续行符后解析，注释不计作源码参数。
        arguments.update(shlex.split(line.rstrip().removesuffix(chr(92)), comments=True))
    missing = required - arguments
    retired = FORMER_ROOT_LAUNCHERS & arguments
    assert not missing, f"{workflow}: {command} omits {sorted(missing)}"
    assert not retired, f"{workflow}: {command} still uses root launchers {sorted(retired)}"
