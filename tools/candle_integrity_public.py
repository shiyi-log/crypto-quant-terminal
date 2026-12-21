"""Bounded audits of closed USD-M candles from the project's public REST adapter."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from apps.collector.service import DAY_MS, DEFAULT_MIN_LISTING_AGE_MS, select_universe
from apps.config import RuntimeConfig, StrategyConfig, load_config
from packages.market_data.binance import (
    AiohttpPublicTransport,
    BinanceUsdMSource,
    PublicDataUnavailable,
)
from packages.market_data.models import INTERVAL_MS, SUPPORTED_INTERVALS, Interval

PROJECT_ROOT = Path(__file__).resolve().parents[1]


async def read_public_snapshot(
    *, window_bars: int, source: BinanceUsdMSource | None = None
) -> dict:
    """Use one exchange cutoff for the entire cycle, with no account or database access."""
    if type(window_bars) is not int or not 1 <= window_bars <= 200:
        raise ValueError("public window must be between 1 and 200 bars")
    # A manual invocation may have an unrelated config.toml in its working directory.
    explicit = os.environ.get("QUANT_CONFIG_FILE")
    path = PROJECT_ROOT / "config.toml"
    config = load_config(explicit or path) if explicit or path.exists() else RuntimeConfig()
    market = config.market_data
    if not market.enabled or market.venue != "binance_usdm":
        raise ValueError("Binance USD-M public market data is disabled")
    async with asyncio.timeout(240):
        if source is not None:
            return await _collect(source, config.strategy, window_bars)
        async with AiohttpPublicTransport(
            base_url=market.http_base_url,
            timeout_seconds=market.request_timeout_seconds,
            retries=1,
        ) as transport:
            return await _collect(BinanceUsdMSource(transport), config.strategy, window_bars)


async def _collect(source: BinanceUsdMSource, strategy: StrategyConfig, bars: int) -> dict:
    now = await source.server_time()
    manifest = await source.contract_manifest(now)
    if abs(manifest.fetched_at_ms - now) > 60_000:
        raise ValueError("exchange time differs from local time by over one minute")
    tickers = await source.ticker_24h()
    min_age = strategy.minimum_listing_age_days
    symbols = select_universe(
        manifest,
        tickers,
        as_of_ms=now,
        limit=strategy.universe_size,
        min_listing_age_ms=DEFAULT_MIN_LISTING_AGE_MS if min_age is None else min_age * DAY_MS,
    )
    if len(set(symbols)) != strategy.universe_size:
        raise ValueError("incomplete public contract universe")

    semaphore = asyncio.Semaphore(4)
    throttle = None
    source_error = None

    async def series(symbol: str, interval: Interval, mark: bool) -> dict:
        nonlocal throttle, source_error
        step = INTERVAL_MS[interval]
        end = now - now % step
        start = end - bars * step
        dataset = {
            "exchange": "binance",
            "market": "futures",
            "pair": symbol.removesuffix("USDT") + "/USDT:USDT",
            "timeframe": interval,
            "candle_type": "mark" if mark else "futures",
            "policy": {"mode": "active", "source": "native"},
            "check_window": {"start_ms": start, "end_ms": end, "bars": bars, "scope": "recent"},
        }
        async with semaphore:
            if throttle:
                return dict(dataset, rows=[], read_error=throttle)
            try:
                candles = await source.candles(
                    symbol,
                    interval,
                    mark_price=mark,
                    limit=bars,
                    now_ms=now,
                    start_time_ms=start,
                    end_time_ms=end - 1,
                )
                rows = []
                for candle in candles:
                    if not candle.is_closed:
                        continue
                    ts = candle.open_time_ms
                    if not start <= ts < end or candle.close_time_ms != ts + step - 1:
                        raise ValueError("invalid closed candle bounds")
                    extras: dict[str, object] = {"closed": True}
                    if not mark:
                        extras.update(
                            num_trades=candle.trade_count,
                            quote_volume=str(candle.quote_volume),
                        )
                    rows.append({"timestamp": ts, "extras": extras})
                return dict(dataset, rows=rows)
            except PublicDataUnavailable as exc:
                if source_error is None or (exc.stops_batch and throttle is None):
                    source_error = exc.diagnostic()
                if exc.stops_batch:
                    throttle = exc.code
                return dict(dataset, rows=[], read_error=exc.code)
            except Exception as exc:
                return dict(dataset, rows=[], read_error=type(exc).__name__)

    datasets = await asyncio.gather(
        *(
            series(symbol, interval, mark)
            for symbol in symbols
            for interval in SUPPORTED_INTERVALS
            for mark in (False, True)
        )
    )
    snapshot = {"snapshot_scope": "binance_usdm_public", "exchange_time_ms": now, "datasets": datasets}
    if source_error is not None:
        snapshot["source_error"] = source_error
    return snapshot
