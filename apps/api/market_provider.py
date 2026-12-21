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
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Any

from apps.collector.service import PublicMarketCollector
from packages.market_data.binance import PublicDataUnavailable
from packages.market_data.models import CollectionBatch
from packages.signals import calculate_cross_sectional_momentum
from packages.signals.features import rolling_features
from packages.domain import SymbolObservation


@dataclass(frozen=True, slots=True)
class _CachedBatch:
    batch: CollectionBatch
    completed_at: float
    initial_age_ms: int


class PublicMarketProvider:
    """Cache a real public market snapshot for API reads.

    Collection is deliberately lazy. Constructing the API app never opens a
    network connection, and a failed public endpoint is represented as an
    unavailable snapshot instead of being replaced with fabricated values.
    """

    def __init__(self, collector: PublicMarketCollector | None = None, *, ttl_seconds: float = 45.0):
        if not isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.collector = collector or PublicMarketCollector()
        self.ttl_seconds = ttl_seconds
        self._cache: _CachedBatch | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._retry_at = 0.0
        self._error: dict[str, Any] | None = None

    def _market_status(self) -> dict[str, Any]:
        """Read one coherent view without yielding, starting I/O or waiting for a refresh."""
        cache = self._cache
        data: dict[str, Any] = {
            "venue": "binance_usdm",
            "refreshing": self._refresh_task is not None and not self._refresh_task.done(),
            "age_ms": None,
            "cache_age_ms": None,
        }
        if cache is None:
            return {**data, "quality": "missing", **(self._error or {"code": "no_snapshot"})}

        # The exchange cutoff predates collection. Also enforce a monotonic
        # expiry so a wall-clock adjustment cannot keep a batch alive forever.
        batch = cache.batch
        wall_age_ms = time.time_ns() // 1_000_000 - batch.exchange_time_ms
        cache_age_ms = int((time.monotonic() - cache.completed_at) * 1000)
        age_ms = max(wall_age_ms, cache.initial_age_ms + cache_age_ms)
        data.update(
            age_ms=age_ms,
            cache_age_ms=cache_age_ms,
            selected_symbols=len(batch.selected_symbols),
            quality=batch.universe_quality,
        )
        if cache.initial_age_ms < 0 or wall_age_ms < 0 or batch.exchange_time_ms < 0:
            data.update(quality="invalid", code="invalid_snapshot_time")
        elif age_ms >= self.ttl_seconds * 1000 or self._error:
            data.update(quality="stale", code="stale_snapshot")
        if self._error:
            data.update(self._error)
        return data

    async def _refresh(self) -> None:
        details = {}
        try:
            # A hung collector must not keep all future readers waiting forever.
            async with asyncio.timeout(self.ttl_seconds):
                batch = await self.collector.collect_once()
            initial_age_ms = time.time_ns() // 1_000_000 - batch.exchange_time_ms
        except PublicDataUnavailable as exc:
            details = exc.diagnostic()
            code = exc.code
        except TimeoutError:
            code = "collection_timeout"
        except Exception:
            # Keep the last observation for diagnostics only. Do not extend its TTL.
            code = "collection_failed"
        else:
            self._cache = _CachedBatch(batch, time.monotonic(), initial_age_ms)
            self._error = None
            code = self._market_status().get("code")
            if code is None:
                return
        self._error = {**details, "code": code, "message": "Public market snapshot unavailable"}
        self._retry_at = time.monotonic() + self.ttl_seconds

    async def _snapshot(self) -> CollectionBatch | None:
        if self._cache and "code" not in self._market_status():
            return self._cache.batch
        if self._error and time.monotonic() < self._retry_at:
            return None
        # No await between checking and publishing the shared task. A disconnected
        # dashboard client must not cancel collection for other readers.
        task = self._refresh_task
        if task is None or task.done():
            task = self._refresh_task = asyncio.create_task(self._refresh())
        await asyncio.shield(task)
        if self._cache and "code" not in self._market_status():
            return self._cache.batch
        return None

    async def aclose(self) -> None:
        """Drain any orphaned refresh, including the collector's source cleanup."""
        task = self._refresh_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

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
        if name == "health":
            data = self._market_status()
            connected = "code" not in data
            return {
                **self._common(as_of_ms=self._cache.batch.exchange_time_ms if self._cache else None),
                "status": "ok" if connected else "unavailable",
                "connected": connected,
                "provider_configured": True,
                "market_data": data,
            }
        if name in {"universe", "signals"}:
            batch = await self._snapshot()
            if batch is None:
                return {
                    **self._common(), "items": [], "status": "unavailable",
                    "error": self._error or {"code": "stale_snapshot"},
                }
            if name == "universe":
                return {
                    **self._common(as_of_ms=batch.exchange_time_ms),
                    "items": self._universe_payload(batch),
                    "quality": batch.universe_quality,
                }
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
