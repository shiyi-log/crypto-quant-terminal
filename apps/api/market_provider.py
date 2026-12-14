"""Read-only public market provider for the dashboard.

The provider owns one short lived collector cache. It exposes only observations
that came from Binance USDⓈ-M public endpoints. Account, order and execution
records remain unknown until an explicitly configured account provider is
attached.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from apps.collector.service import PublicMarketCollector
from packages.market_data.models import CollectionBatch
from packages.signals import calculate_cross_sectional_momentum
from packages.signals.features import rolling_features
from packages.domain import SymbolObservation


class PublicMarketProvider:
    """Cache a real public market snapshot for API reads.

    Collection is deliberately lazy. Constructing the API app never opens a
    network connection, and a failed public endpoint is represented as an
    unavailable snapshot instead of being replaced with fabricated values.
    """

    def __init__(self, collector: PublicMarketCollector | None = None, *, ttl_seconds: float = 45.0):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.collector = collector or PublicMarketCollector()
        self.ttl_seconds = ttl_seconds
        self._batch: CollectionBatch | None = None
        self._last_attempt_monotonic = 0.0
        self._error: dict[str, str] | None = None
        self._lock = asyncio.Lock()

    async def _snapshot(self) -> CollectionBatch | None:
        now = time.monotonic()
        if self._batch is not None and now - self._last_attempt_monotonic < self.ttl_seconds:
            return self._batch
        async with self._lock:
            now = time.monotonic()
            if self._batch is not None and now - self._last_attempt_monotonic < self.ttl_seconds:
                return self._batch
            self._last_attempt_monotonic = now
            try:
                self._batch = await self.collector.collect_once()
                self._error = None
            except Exception as exc:  # the transport converts expected HTTP failures to a typed error
                code = getattr(exc, "code", "collection_failed")
                self._error = {"code": str(code), "message": str(exc)}
                self._batch = None
            return self._batch

    @staticmethod
    def _manifest_by_symbol(batch: CollectionBatch) -> dict[str, Any]:
        return {item.symbol: item for item in batch.manifest.contracts}

    @staticmethod
    def _assessment_by_symbol(batch: CollectionBatch) -> dict[str, Any]:
        return {item.symbol: item for item in batch.volatility_assessments}

    @classmethod
    def _observations(cls, batch: CollectionBatch) -> tuple[SymbolObservation, ...]:
        manifest = cls._manifest_by_symbol(batch)
        assessments = cls._assessment_by_symbol(batch)
        observations: list[SymbolObservation] = []
        for snapshot in batch.symbols:
            contract = manifest.get(snapshot.symbol)
            assessment = assessments.get(snapshot.symbol)
            if contract is None or contract.onboard_time_ms is None:
                continue
            closed_15m = sorted(
                (row for row in snapshot.candles if row.interval == "15m" and row.is_closed),
                key=lambda row: row.open_time_ms,
            )
            if not closed_15m:
                continue
            decision_ms = closed_15m[-1].open_time_ms
            try:
                returns, vols = rolling_features(
                    {row.open_time_ms: row.close for row in closed_15m}, decision_ms,
                )
            except ValueError:
                continue
            quality_keys = ("candles:15m", "candles:1h", "candles:4h", "candles:1d", "mark_price", "funding", "ticker_24h")
            complete = all(snapshot.quality_for(key).state == "fresh" for key in quality_keys)
            if assessment is not None and assessment.state != "included":
                complete = False
            mark = snapshot.mark_price.mark_price if snapshot.mark_price is not None else closed_15m[-1].close
            if not all((contract.tick_size, contract.quantity_step, contract.min_quantity, contract.min_notional)):
                continue
            observations.append(SymbolObservation(
                symbol=snapshot.symbol,
                as_of_ms=decision_ms,
                listed_at_ms=contract.onboard_time_ms,
                price=mark,
                volume_24h_usdt=snapshot.ticker.quote_volume,
                returns_by_timeframe=returns,
                vol_by_timeframe=vols,
                quantity_step=contract.quantity_step,
                min_quantity=contract.min_quantity,
                min_notional=contract.min_notional,
                tick_size=contract.tick_size,
                tradable=contract.status == "TRADING" and contract.contract_type == "PERPETUAL",
                liquid=snapshot.quality_for("ticker_24h").state == "fresh",
                extreme_volatility=bool(assessment and assessment.state == "excluded"),
                complete=complete,
            ))
        return tuple(observations)

    @staticmethod
    def _universe_payload(batch: CollectionBatch) -> list[dict[str, Any]]:
        manifest = {item.symbol: item for item in batch.manifest.contracts}
        observations = {item.symbol: item for item in PublicMarketProvider._observations(batch)}
        rows: list[dict[str, Any]] = []
        for snapshot in batch.symbols:
            observation = observations.get(snapshot.symbol)
            contract = manifest.get(snapshot.symbol)
            if observation is None or contract is None:
                continue
            rows.append({
                "symbol": observation.symbol,
                "as_of_ms": observation.as_of_ms,
                "listed_at_ms": observation.listed_at_ms,
                "price": observation.price,
                "volume_24h_usdt": observation.volume_24h_usdt,
                "returns_by_timeframe": observation.returns_by_timeframe,
                "vol_by_timeframe": observation.vol_by_timeframe,
                "tick_size": contract.tick_size,
                "quantity_step": contract.quantity_step,
                "min_quantity": contract.min_quantity,
                "min_notional": contract.min_notional,
                "quality": {key: report.state for key, report in snapshot.quality},
            })
        return rows

    @staticmethod
    def _signals_result(
        batch: CollectionBatch,
    ) -> tuple[list[Any], int | None, dict[str, str] | None]:
        """Calculate signals only when every observation shares one decision time.

        A cross-sectional ranking at a mixed set of closed-candle timestamps is
        not a valid point-in-time snapshot.  Returning the newer subset would
        make the dashboard look healthy while silently dropping stale symbols,
        so the provider reports a quality error for the entire signal response.
        """
        observations = PublicMarketProvider._observations(batch)
        if not observations:
            return [], None, {
                "code": "no_usable_observations",
                "message": "no complete closed-candle observations are available",
            }
        decision_times = {item.as_of_ms for item in observations}
        if len(decision_times) != 1:
            return [], None, {
                "code": "mixed_decision_ms",
                "message": "observations do not share one closed-candle decision timestamp",
            }
        decision_ms = next(iter(decision_times))
        signals = calculate_cross_sectional_momentum(
            observations, decision_ms, equity=Decimal("1000"),
        )
        return list(signals), decision_ms, None

    @staticmethod
    def _signals_payload(batch: CollectionBatch) -> list[Any]:
        """Compatibility helper returning no rows when signal quality fails."""
        items, _decision_ms, error = PublicMarketProvider._signals_result(batch)
        return [] if error is not None else items

    def _common(self, *, as_of_ms: int | None = None) -> dict[str, Any]:
        return {
            "source": "binance_usdm_public",
            "read_only": True,
            "as_of_ms": as_of_ms,
        }

    async def __call__(self, name: str) -> Mapping[str, Any]:
        batch = await self._snapshot()
        if name == "health":
            if batch is None:
                return {
                    **self._common(),
                    "status": "unavailable",
                    "connected": False,
                    "provider_configured": True,
                    "market_data": self._error or {"code": "no_snapshot"},
                }
            return {
                **self._common(as_of_ms=batch.exchange_time_ms),
                "status": "ok",
                "connected": True,
                "provider_configured": True,
                "market_data": {
                    "venue": "binance_usdm",
                    "quality": batch.universe_quality,
                    "selected_symbols": len(batch.selected_symbols),
                },
            }
        if name == "universe":
            if batch is None:
                return {**self._common(), "items": [], "status": "unavailable", "error": self._error}
            return {**self._common(as_of_ms=batch.exchange_time_ms), "items": self._universe_payload(batch), "quality": batch.universe_quality}
        if name == "signals":
            if batch is None:
                return {**self._common(), "items": [], "status": "unavailable", "error": self._error}
            items, decision_ms, error = self._signals_result(batch)
            if error is not None:
                return {
                    **self._common(as_of_ms=batch.exchange_time_ms),
                    "items": [],
                    "status": "unavailable",
                    "quality": "invalid",
                    "decision_ms": None,
                    "error": error,
                    "calculation_basis": "policy_reference_equity",
                    "reference_equity": Decimal("1000"),
                }
            return {
                **self._common(as_of_ms=batch.exchange_time_ms),
                "items": items,
                "status": "ok",
                "quality": "fresh",
                "decision_ms": decision_ms,
                "calculation_basis": "policy_reference_equity",
                "reference_equity": Decimal("1000"),
            }
        if name == "portfolio":
            return {
                **self._common(),
                "equity": None,
                "long_notional": None,
                "short_notional": None,
                "gross_notional": None,
                "targets": [],
                "status": "unknown",
                "reason": "account_equity_unknown",
            }
        if name == "risk":
            return {
                **self._common(),
                "mode": "reduce_only",
                "allow_increase": False,
                "reasons": ["account_equity_unknown", "account_reconciliation_unknown"],
                "daily_loss": None,
                "drawdown": None,
                "cancel_opening_orders": True,
                "maintain_protection": True,
            }
        if name == "account":
            return {
                **self._common(),
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "status": "not_configured",
            }
        return {**self._common(), "items": [], "status": "not_configured", "reason": "account_provider_not_configured"}


__all__ = ["PublicMarketProvider"]
