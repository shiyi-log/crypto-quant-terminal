"""Typed, fail-closed configuration for the new application runtime."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when a runtime configuration is invalid or unsafe."""


@dataclass(frozen=True, slots=True)
class MarketDataConfig:
    enabled: bool = True
    venue: str = "binance_usdm"
    http_base_url: str = "https://fapi.binance.com"
    websocket_base_url: str = "wss://fstream.binance.com"
    request_timeout_seconds: int = 10


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    rebalance_interval_minutes: int = 15
    universe_size: int = 50
    long_target_count: int = 10
    short_target_count: int = 10
    momentum_timeframes: tuple[str, ...] = ("15m", "1h", "4h", "1d")
    minimum_listing_age_days: int | None = None
    extreme_volatility_threshold: Decimal | None = None


@dataclass(frozen=True, slots=True)
class RiskConfig:
    reference_equity_usdt: Decimal = Decimal("1000")
    maximum_gross_exposure_multiple: Decimal = Decimal("1.5")
    maximum_long_exposure_multiple: Decimal = Decimal("0.75")
    maximum_short_exposure_multiple: Decimal = Decimal("0.75")
    maximum_one_sided_exposure_multiple: Decimal = Decimal("0.5")
    maximum_single_asset_equity_fraction: Decimal = Decimal("0.12")
    daily_loss_stop_fraction: Decimal = Decimal("0.02")
    maximum_drawdown_fraction: Decimal = Decimal("0.10")
    target_net_annualized_return_fraction: Decimal = Decimal("0.08")
    require_positive_one_sided_95_lower_bound: bool = True


@dataclass(frozen=True, slots=True)
class PaperConfig:
    enabled: bool = False
    ledger_path: str = "data/paper-ledger.sqlite3"


@dataclass(frozen=True, slots=True)
class DemoConfig:
    enabled: bool = False
    account_read_enabled: bool = False
    order_submission_enabled: bool = False


@dataclass(frozen=True, slots=True)
class ReconciliationConfig:
    enabled: bool = False


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    market_data: MarketDataConfig = MarketDataConfig()
    strategy: StrategyConfig = StrategyConfig()
    risk: RiskConfig = RiskConfig()
    paper: PaperConfig = PaperConfig()
    demo: DemoConfig = DemoConfig()
    reconciliation: ReconciliationConfig = ReconciliationConfig()
    source: str = "defaults"


_ALLOWED_KEYS: dict[str, set[str]] = {
    "market_data": {"enabled", "venue", "http_base_url", "websocket_base_url", "request_timeout_seconds"},
    "strategy": {
        "rebalance_interval_minutes", "universe_size", "long_target_count", "short_target_count",
        "momentum_timeframes", "minimum_listing_age_days", "extreme_volatility_threshold",
    },
    "risk": {
        "reference_equity_usdt", "maximum_gross_exposure_multiple", "maximum_long_exposure_multiple",
        "maximum_short_exposure_multiple", "maximum_one_sided_exposure_multiple",
        "maximum_single_asset_equity_fraction", "daily_loss_stop_fraction",
        "maximum_drawdown_fraction", "target_net_annualized_return_fraction",
        "require_positive_one_sided_95_lower_bound",
    },
    "paper": {"enabled", "ledger_path"},
    "demo": {"enabled", "account_read_enabled", "order_submission_enabled"},
    "reconciliation": {"enabled"},
}


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    unknown = set(value) - _ALLOWED_KEYS[name]
    if unknown:
        raise ConfigError(f"unknown key(s) in [{name}]: {', '.join(sorted(unknown))}")
    return value


def _bool(values: dict[str, Any], key: str, default: bool) -> bool:
    value = values.get(key, default)
    if type(value) is not bool:
        raise ConfigError(f"{key} must be true or false")
    return value


def _int(values: dict[str, Any], key: str, default: int, *, minimum: int = 1) -> int:
    value = values.get(key, default)
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{key} must be an integer greater than or equal to {minimum}")
    return value


def _optional_int(values: dict[str, Any], key: str) -> int | None:
    value = values.get(key)
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ConfigError(f"{key} must be omitted or a positive integer")
    return value


def _decimal(values: dict[str, Any], key: str, default: Decimal) -> Decimal:
    value = values.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ConfigError(f"{key} must be a number")
    result = Decimal(value)
    if not result.is_finite():
        raise ConfigError(f"{key} must be finite")
    return result


def _optional_decimal(values: dict[str, Any], key: str) -> Decimal | None:
    if key not in values:
        return None
    return _decimal(values, key, Decimal(0))


def _string(values: dict[str, Any], key: str, default: str) -> str:
    value = values.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} must be a non-empty string")
    return value.strip()


def _validate(config: RuntimeConfig) -> None:
    strategy = config.strategy
    risk = config.risk
    if strategy.long_target_count > strategy.universe_size:
        raise ConfigError("long_target_count cannot exceed universe_size")
    if strategy.short_target_count > strategy.universe_size:
        raise ConfigError("short_target_count cannot exceed universe_size")
    if len(set(strategy.momentum_timeframes)) != len(strategy.momentum_timeframes):
        raise ConfigError("momentum_timeframes cannot contain duplicates")
    if not strategy.momentum_timeframes:
        raise ConfigError("momentum_timeframes must contain at least one timeframe")
    if strategy.extreme_volatility_threshold is not None and strategy.extreme_volatility_threshold <= 0:
        raise ConfigError("extreme_volatility_threshold must be positive when configured")

    positive_risk_limits = {
        "reference_equity_usdt": risk.reference_equity_usdt,
        "maximum_gross_exposure_multiple": risk.maximum_gross_exposure_multiple,
        "maximum_long_exposure_multiple": risk.maximum_long_exposure_multiple,
        "maximum_short_exposure_multiple": risk.maximum_short_exposure_multiple,
        "maximum_one_sided_exposure_multiple": risk.maximum_one_sided_exposure_multiple,
        "maximum_single_asset_equity_fraction": risk.maximum_single_asset_equity_fraction,
        "daily_loss_stop_fraction": risk.daily_loss_stop_fraction,
        "maximum_drawdown_fraction": risk.maximum_drawdown_fraction,
        "target_net_annualized_return_fraction": risk.target_net_annualized_return_fraction,
    }
    for name, value in positive_risk_limits.items():
        if value <= 0:
            raise ConfigError(f"{name} must be positive")
    if risk.maximum_gross_exposure_multiple > Decimal("1.5"):
        raise ConfigError("maximum_gross_exposure_multiple cannot exceed the approved 1.5x limit")
    if risk.maximum_long_exposure_multiple > Decimal("0.75"):
        raise ConfigError("maximum_long_exposure_multiple cannot exceed the approved 0.75x limit")
    if risk.maximum_short_exposure_multiple > Decimal("0.75"):
        raise ConfigError("maximum_short_exposure_multiple cannot exceed the approved 0.75x limit")
    if risk.maximum_one_sided_exposure_multiple > Decimal("0.5"):
        raise ConfigError("maximum_one_sided_exposure_multiple cannot exceed the approved 0.5x limit")
    if risk.maximum_single_asset_equity_fraction > Decimal("0.12"):
        raise ConfigError("maximum_single_asset_equity_fraction cannot exceed the approved 12% limit")
    if risk.daily_loss_stop_fraction > Decimal("0.02"):
        raise ConfigError("daily_loss_stop_fraction cannot exceed the approved 2% limit")
    if risk.maximum_drawdown_fraction > Decimal("0.10"):
        raise ConfigError("maximum_drawdown_fraction cannot exceed the approved 10% limit")
    if not risk.require_positive_one_sided_95_lower_bound:
        raise ConfigError("require_positive_one_sided_95_lower_bound is an approved acceptance gate")
    if risk.maximum_gross_exposure_multiple < (
        risk.maximum_long_exposure_multiple + risk.maximum_short_exposure_multiple
    ):
        raise ConfigError("maximum_gross_exposure_multiple must cover both side limits")
    if config.demo.order_submission_enabled:
        raise ConfigError(
            "demo order submission requires durable workflow recovery and exchange reconciliation, which are not composed"
        )


def load_config(path: str | Path | None = None) -> RuntimeConfig:
    """Load TOML or return safe defaults when no implicit config file exists."""
    explicit = path is not None or bool(os.environ.get("QUANT_CONFIG_FILE"))
    selected = Path(path or os.environ.get("QUANT_CONFIG_FILE", "config.toml"))
    if not selected.exists():
        if explicit:
            raise ConfigError(f"configuration file does not exist: {selected}")
        return RuntimeConfig()

    try:
        with selected.open("rb") as config_file:
            raw = tomllib.load(config_file, parse_float=Decimal)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read configuration file {selected}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("configuration root must be a TOML table")
    unknown_sections = set(raw) - set(_ALLOWED_KEYS)
    if unknown_sections:
        raise ConfigError(f"unknown section(s): {', '.join(sorted(unknown_sections))}")

    market = _section(raw, "market_data")
    strategy = _section(raw, "strategy")
    risk = _section(raw, "risk")
    paper = _section(raw, "paper")
    demo = _section(raw, "demo")
    reconciliation = _section(raw, "reconciliation")
    timeframe_value = strategy.get("momentum_timeframes", ("15m", "1h", "4h", "1d"))
    if not isinstance(timeframe_value, list | tuple) or not all(
        isinstance(item, str) and item.strip() for item in timeframe_value
    ):
        raise ConfigError("momentum_timeframes must be an array of non-empty strings")

    config = RuntimeConfig(
        market_data=MarketDataConfig(
            enabled=_bool(market, "enabled", True),
            venue=_string(market, "venue", "binance_usdm"),
            http_base_url=_string(market, "http_base_url", "https://fapi.binance.com"),
            websocket_base_url=_string(market, "websocket_base_url", "wss://fstream.binance.com"),
            request_timeout_seconds=_int(market, "request_timeout_seconds", 10),
        ),
        strategy=StrategyConfig(
            rebalance_interval_minutes=_int(strategy, "rebalance_interval_minutes", 15),
            universe_size=_int(strategy, "universe_size", 50),
            long_target_count=_int(strategy, "long_target_count", 10),
            short_target_count=_int(strategy, "short_target_count", 10),
            momentum_timeframes=tuple(item.strip() for item in timeframe_value),
            minimum_listing_age_days=_optional_int(strategy, "minimum_listing_age_days"),
            extreme_volatility_threshold=_optional_decimal(strategy, "extreme_volatility_threshold"),
        ),
        risk=RiskConfig(
            reference_equity_usdt=_decimal(risk, "reference_equity_usdt", Decimal("1000")),
            maximum_gross_exposure_multiple=_decimal(
                risk, "maximum_gross_exposure_multiple", Decimal("1.5")
            ),
            maximum_long_exposure_multiple=_decimal(
                risk, "maximum_long_exposure_multiple", Decimal("0.75")
            ),
            maximum_short_exposure_multiple=_decimal(
                risk, "maximum_short_exposure_multiple", Decimal("0.75")
            ),
            maximum_one_sided_exposure_multiple=_decimal(
                risk, "maximum_one_sided_exposure_multiple", Decimal("0.5")
            ),
            maximum_single_asset_equity_fraction=_decimal(
                risk, "maximum_single_asset_equity_fraction", Decimal("0.12")
            ),
            daily_loss_stop_fraction=_decimal(risk, "daily_loss_stop_fraction", Decimal("0.02")),
            maximum_drawdown_fraction=_decimal(risk, "maximum_drawdown_fraction", Decimal("0.10")),
            target_net_annualized_return_fraction=_decimal(
                risk, "target_net_annualized_return_fraction", Decimal("0.08")
            ),
            require_positive_one_sided_95_lower_bound=_bool(
                risk, "require_positive_one_sided_95_lower_bound", True
            ),
        ),
        paper=PaperConfig(
            enabled=_bool(paper, "enabled", False),
            ledger_path=_string(paper, "ledger_path", "data/paper-ledger.sqlite3"),
        ),
        demo=DemoConfig(
            enabled=_bool(demo, "enabled", False),
            account_read_enabled=_bool(demo, "account_read_enabled", False),
            order_submission_enabled=_bool(demo, "order_submission_enabled", False),
        ),
        reconciliation=ReconciliationConfig(enabled=_bool(reconciliation, "enabled", False)),
        source=str(selected),
    )
    _validate(config)
    return config
