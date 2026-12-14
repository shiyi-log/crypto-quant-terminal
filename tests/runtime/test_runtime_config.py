from __future__ import annotations

from pathlib import Path
from decimal import Decimal

import pytest

from apps.config import ConfigError, RuntimeConfig, load_config


def test_defaults_are_read_only_and_disabled() -> None:
    config = RuntimeConfig()

    assert config.market_data.enabled is True
    assert config.paper.enabled is False
    assert config.demo.enabled is False
    assert config.demo.account_read_enabled is False
    assert config.demo.order_submission_enabled is False
    assert config.reconciliation.enabled is False


def test_example_config_loads_user_approved_limits() -> None:
    config = load_config(Path("config.example.toml"))

    assert config.strategy.rebalance_interval_minutes == 15
    assert config.strategy.universe_size == 50
    assert config.risk.reference_equity_usdt == Decimal("1000")
    assert config.risk.maximum_gross_exposure_multiple == Decimal("1.5")
    assert config.risk.maximum_single_asset_equity_fraction == Decimal("0.12")


def test_rejects_exposure_above_approved_cap(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("[risk]\nmaximum_gross_exposure_multiple = 1.6\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="approved 1.5x limit"):
        load_config(config_path)


def test_rejects_order_submission_even_when_enabled(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("[demo]\norder_submission_enabled = true\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="durable workflow recovery"):
        load_config(config_path)
