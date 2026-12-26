"""Immutable contracts for public Binance USDⓈ-M market observations."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

Interval = Literal["1m", "5m", "15m", "1h", "4h", "1d"]
QualityState = Literal["fresh", "stale", "missing", "incomplete", "gapped", "invalid", "unknown"]

INTERVAL_MS: dict[Interval, int] = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}
# Collector snapshots intentionally stay on these four intervals. Minute data
# is available through the adapter for explicit historical recovery jobs.
SUPPORTED_INTERVALS = ("15m", "1h", "4h", "1d")
ZERO = Decimal("0")


def decimal_value(value: object, field: str, *, positive: bool = False) -> Decimal:
    """Parse an exchange number without losing precision or accepting NaN/Infinity."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite decimal")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    if not result.is_finite() or (positive and result <= ZERO):
        raise ValueError(f"{field} must be {'positive and ' if positive else ''}finite")
    return result


@dataclass(frozen=True, slots=True)
class Candle:
    symbol: str
    interval: Interval
    open_time_ms: int
    close_time_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal | None
    trade_count: int | None
    is_closed: bool
    kind: Literal["trade", "mark"] = "trade"
    taker_buy_base: Decimal | None = None
    taker_buy_quote: Decimal | None = None


@dataclass(frozen=True, slots=True)
class MarkPrice:
    symbol: str
    mark_price: Decimal
    index_price: Decimal | None
    last_funding_rate: Decimal | None
    next_funding_time_ms: int | None
    event_time_ms: int
    fetched_at_ms: int


@dataclass(frozen=True, slots=True)
class FundingRate:
    symbol: str
    funding_time_ms: int
    rate: Decimal
    mark_price: Decimal | None
    fetched_at_ms: int


@dataclass(frozen=True, slots=True)
class ContractManifestEntry:
    symbol: str
    status: str
    contract_type: str
    quote_asset: str
    margin_asset: str
    onboard_time_ms: int | None
    delivery_time_ms: int | None
    tick_size: Decimal | None
    quantity_step: Decimal | None
    min_quantity: Decimal | None
    min_notional: Decimal | None


@dataclass(frozen=True, slots=True)
class ContractManifest:
    source: Literal["binance_usdm"]
    exchange_time_ms: int
    fetched_at_ms: int
    contracts: tuple[ContractManifestEntry, ...]


@dataclass(frozen=True, slots=True)
class Ticker24h:
    symbol: str
    quote_volume: Decimal
    event_time_ms: int | None
    fetched_at_ms: int


@dataclass(frozen=True, slots=True)
class QualityReport:
    state: QualityState
    as_of_ms: int | None
    age_ms: int | None
    expected_interval_ms: int | None = None
    closed_count: int = 0
    missing_intervals: int = 0
    partial_latest: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VolatilityAssessment:
    symbol: str
    state: Literal["included", "excluded", "unknown"]
    realized_vol_96: Decimal | None
    median_realized_vol_30d: Decimal | None
    cross_sectional_p95: Decimal | None
    closed_candle_count: int
    data_quality: QualityState
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SymbolMarketSnapshot:
    symbol: str
    ticker: Ticker24h
    candles: tuple[Candle, ...]
    mark_candles: tuple[Candle, ...]
    mark_price: MarkPrice | None
    funding: tuple[FundingRate, ...]
    quality: tuple[tuple[str, QualityReport], ...]
    errors: tuple[str, ...] = ()

    def quality_for(self, key: str) -> QualityReport:
        for item_key, report in self.quality:
            if item_key == key:
                return report
        return QualityReport("unknown", None, None, reasons=("quality_not_recorded",))


@dataclass(frozen=True, slots=True)
class CollectionBatch:
    source: Literal["binance_usdm"]
    collected_at_ms: int
    exchange_time_ms: int
    manifest: ContractManifest
    selected_symbols: tuple[str, ...]
    symbols: tuple[SymbolMarketSnapshot, ...]
    volatility_assessments: tuple[VolatilityAssessment, ...] = ()
    universe_quality: QualityState = "unknown"
