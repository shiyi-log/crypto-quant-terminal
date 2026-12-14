from __future__ import annotations

from apps.config import PaperConfig, RuntimeConfig
from apps.reconciliation.main import main as reconciliation_main
from apps.supervisor.main import build_status


def test_supervisor_does_not_report_connections_or_trading() -> None:
    status = build_status(RuntimeConfig())

    assert status["connected"] is False
    assert status["can_trade"] is False
    assert status["services"]["market_data"]["state"] == "not_started"
    assert status["services"]["paper"]["state"] == "disabled"


def test_enabled_paper_is_reported_blocked_until_engine_exists() -> None:
    config = RuntimeConfig(paper=PaperConfig(enabled=True))

    status = build_status(config)

    assert status["status"] == "blocked"
    assert status["services"]["paper"]["reason"] == "paper_engine_not_composed"
    assert status["can_trade"] is False


def test_reconciliation_entry_does_not_create_account_data(capsys) -> None:
    result = reconciliation_main([])

    assert result == 0
    assert '"status": "not_configured"' in capsys.readouterr().out
