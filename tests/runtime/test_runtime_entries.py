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


def test_enabled_paper_is_reported_composed_but_not_running() -> None:
    config = RuntimeConfig(paper=PaperConfig(enabled=True))

    status = build_status(config)

    assert status["status"] == "idle"
    assert status["services"]["paper"]["state"] == "composed_not_running"
    assert status["services"]["paper"]["reason"] == "paper_cycle_not_running"
    assert status["can_trade"] is False


def test_reconciliation_entry_does_not_create_account_data(capsys) -> None:
    result = reconciliation_main([])

    assert result == 0
    assert '"status": "not_configured"' in capsys.readouterr().out


def test_api_uses_explicit_toml_before_loading_runtime(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    alternate = tmp_path / "alternate.toml"
    alternate.write_text("[paper]\nenabled = true\n", encoding="utf-8")
    monkeypatch.setenv("QUANT_CONFIG_FILE", str(tmp_path / "missing.toml"))
    # Run the actual CLI import order, but never open a socket or the keychain.
    probe = """
import os, runpy, sys, uvicorn
from unittest.mock import patch

def inspect_app(*args, **kwargs):
    from apps.api.main import _runtime_provider
    assert _runtime_provider.config.paper.enabled
    print("explicit_config_loaded")

uvicorn.run = inspect_app
sys.argv = ["run.py", "api", "--config", sys.argv[1]]
with patch("os.uname", return_value=os.uname_result(("Linux", *os.uname()[1:]))):
    runpy.run_path("run.py", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(alternate)],
        capture_output=True, text=True, timeout=15,
        env={k: v for k, v in os.environ.items() if not k.startswith("BINANCE_")},
    )
    assert result.returncode == 0, result.stderr
    assert "explicit_config_loaded" in result.stdout
