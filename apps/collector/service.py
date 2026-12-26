"""One-shot read-only market collection with explicit quality budgets."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from decimal import Decimal
from math import ceil

from packages.market_data.binance import BinanceUsdMSource, PublicDataUnavailable
from packages.market_data.models import (
    CollectionBatch,
    ContractManifest,
    FundingRate,
    INTERVAL_MS,
    Interval,
    MarkPrice,
    QualityReport,
    SUPPORTED_INTERVALS,
    SymbolMarketSnapshot,
    Ticker24h,
    VolatilityAssessment,
)
from packages.market_data.quality import assess_candles, assess_observation

DAY_MS = 24 * 60 * 60_000
DEFAULT_MIN_LISTING_AGE_MS = 90 * DAY_MS
DEFAULT_FUNDING_FRESHNESS_MS = 9 * 60 * 60_000
DEFAULT_MARK_FRESHNESS_MS = 60_000
VOLATILITY_WINDOW_BARS = 96
VOLATILITY_HISTORY_BARS = 30 * 96


def select_universe(
    manifest: ContractManifest,
    tickers: tuple[Ticker24h, ...],
    *,
    as_of_ms: int,
    limit: int = 50,
    min_listing_age_ms: int = DEFAULT_MIN_LISTING_AGE_MS,
) -> tuple[str, ...]:
    """Select liquid, currently trading USDT perpetuals with known listing age."""
    if limit <= 0 or min_listing_age_ms < 0:
        raise ValueError("limit must be positive and listing age nonnegative")
    ticker_by_symbol = {ticker.symbol: ticker for ticker in tickers}
    eligible: list[tuple[str, Decimal]] = []
    for contract in manifest.contracts:
        ticker = ticker_by_symbol.get(contract.symbol)
        if ticker is None:
            continue
        if (
            contract.status != "TRADING"
            or contract.contract_type != "PERPETUAL"
            or contract.quote_asset != "USDT"
        ):
            continue
        # Unknown onboard time cannot safely pass the new-listing exclusion.
        if contract.onboard_time_ms is None or contract.onboard_time_ms > as_of_ms:
            continue
        if as_of_ms - contract.onboard_time_ms < min_listing_age_ms:
            continue
        if ticker.quote_volume < 0:
            continue
        eligible.append((contract.symbol, ticker.quote_volume))
    eligible.sort(key=lambda item: (-item[1], item[0]))
    return tuple(symbol for symbol, _ in eligible[:limit])


class PublicMarketCollector:
    """Collect real public observations. It never creates fallback or demo records."""

    def __init__(
        self,
        source: BinanceUsdMSource | None = None,
        *,
        max_symbols: int = 50,
        candle_limit: int = 200,
        concurrency: int = 4,
        min_listing_age_ms: int = DEFAULT_MIN_LISTING_AGE_MS,
        candle_freshness_ms: Mapping[Interval, int] | None = None,
        mark_freshness_ms: int = DEFAULT_MARK_FRESHNESS_MS,
        funding_freshness_ms: int = DEFAULT_FUNDING_FRESHNESS_MS,
        clock_ms=time.time_ns,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ):
        if max_symbols <= 0 or concurrency <= 0 or not 1 <= candle_limit <= 1500:
            raise ValueError("invalid collector limits")
        if mark_freshness_ms < 0 or funding_freshness_ms < 0:
            raise ValueError("freshness budgets must be nonnegative")
        self._owns_source = source is None
        self.source = source or BinanceUsdMSource(clock_ms=clock_ms)
        self.max_symbols = max_symbols
        self.candle_limit = candle_limit
        self.concurrency = concurrency
        self.min_listing_age_ms = min_listing_age_ms
        self.candle_freshness_ms = dict(candle_freshness_ms or {
            interval: INTERVAL_MS[interval] * 2 for interval in SUPPORTED_INTERVALS
        })
        self.mark_freshness_ms = mark_freshness_ms
        self.funding_freshness_ms = funding_freshness_ms
        self.clock_ms = clock_ms
        self.monotonic_ns = monotonic_ns

    def _now_ms(self) -> int:
        return self.clock_ms() // 1_000_000

    @staticmethod
    def _failure_report(exc: Exception, interval_ms: int | None = None) -> QualityReport:
        if isinstance(exc, PublicDataUnavailable):
            if exc.stops_batch:
                raise exc
            reason = exc.code
        else:
            reason = "collection_failed"
        return QualityReport("unknown", None, None, interval_ms, reasons=(reason,))

    async def collect_once(self) -> CollectionBatch:
        """Fetch one consistent public snapshot, explicitly called by a caller."""
        try:
            exchange_time_ms = await self.source.server_time()
            anchor_ns = self.monotonic_ns()

            # All candles use the same exchange cutoff. Live observations arrive
            # later, so assess each against elapsed time on this batch's clock.
            def exchange_now_ms() -> int:
                return exchange_time_ms + (self.monotonic_ns() - anchor_ns) // 1_000_000

            manifest = await self.source.contract_manifest(exchange_time_ms)
            tickers = await self.source.ticker_24h()
            ticker_received_ms = exchange_now_ms()
            ticker_by_symbol = {ticker.symbol: ticker for ticker in tickers}
            symbols = select_universe(
                manifest,
                tickers,
                as_of_ms=exchange_time_ms,
                limit=self.max_symbols,
                min_listing_age_ms=self.min_listing_age_ms,
            )
            semaphore = asyncio.Semaphore(self.concurrency)

            async def collect_batch(names, fetch):
                stopped = None
                tasks = []

                async def bounded(symbol):
                    nonlocal stopped
                    async with semaphore:
                        if stopped is not None:
                            return None
                        try:
                            return await fetch(symbol)
                        except PublicDataUnavailable as exc:
                            # 立即取消同批任务，避免在途合约继续翻页。退出任务组后再关闭连接。
                            if stopped is None:
                                stopped = exc
                                for task in tasks:
                                    if task is not asyncio.current_task():
                                        task.cancel()

                async with asyncio.TaskGroup() as group:
                    for symbol in names:
                        tasks.append(group.create_task(bounded(symbol)))
                if stopped is not None:
                    raise stopped
                return [task.result() for task in tasks]

            async def collect_history(symbol: str):
                try:
                    return await self._collect_volatility_history(symbol, exchange_time_ms)
                except PublicDataUnavailable as exc:
                    # 立即交给 collect_batch 取消在途和排队请求。可恢复错误仅影响当前合约。
                    if exc.stops_batch:
                        raise
                    return (), self._failure_report(exc, INTERVAL_MS["15m"])
                except Exception as exc:
                    return (), self._failure_report(exc, INTERVAL_MS["15m"])

            histories = dict(zip(
                symbols, await collect_batch(symbols, collect_history), strict=True,
            ))
            # Decimal volatility calculations can occupy the API loop for seconds.
            # Only the pure calculation moves off-loop, never the HTTP session.
            assessments = await asyncio.to_thread(self._assess_universe, symbols, histories)
            selected = tuple(
                item.symbol for item in assessments if item.state == "included"
            )

            async def collect_selected(symbol: str) -> SymbolMarketSnapshot:
                return await self._collect_symbol(
                    symbol, ticker_by_symbol[symbol], exchange_time_ms,
                    histories[symbol][0], ticker_received_ms, exchange_now_ms,
                )

            snapshots = await collect_batch(selected, collect_selected)
            universe_quality = (
                "fresh" if assessments and all(item.state != "unknown" for item in assessments)
                else "incomplete" if assessments else "missing"
            )
            return CollectionBatch(
                source="binance_usdm",
                collected_at_ms=self._now_ms(),
                exchange_time_ms=exchange_time_ms,
                manifest=manifest,
                selected_symbols=selected,
                symbols=tuple(snapshots),
                volatility_assessments=assessments,
                universe_quality=universe_quality,
            )
        finally:
            if self._owns_source:
                await self.source.aclose()

    async def _collect_volatility_history(self, symbol: str, now_ms: int):
        """Fetch enough closed 15m bars for a point-in-time 30-day baseline."""
        latest = await self.source.candles(
            symbol, "15m", limit=1500, mark_price=False, now_ms=now_ms,
        )
        candles = list(latest)
        if sum(candle.is_closed for candle in candles) < VOLATILITY_HISTORY_BARS and candles:
            oldest_open_ms = min(candle.open_time_ms for candle in candles)
            older = await self.source.candles(
                symbol, "15m", limit=1500, now_ms=now_ms,
                mark_price=False, end_time_ms=oldest_open_ms - 1,
            )
            candles.extend(older)
        closed = sorted(
            (candle for candle in candles if candle.is_closed),
            key=lambda candle: candle.open_time_ms,
        )[-VOLATILITY_HISTORY_BARS:]
        quality = assess_candles(
            closed, now_ms=now_ms, max_age_ms=INTERVAL_MS["15m"] * 2,
        )
        if len(closed) < VOLATILITY_HISTORY_BARS and quality.state != "missing":
            quality = QualityReport(
                "incomplete", quality.as_of_ms, quality.age_ms, INTERVAL_MS["15m"],
                len(closed), quality.missing_intervals, False,
                ("insufficient_30d_closed_candles",),
            )
        return tuple(closed), quality

    @staticmethod
    def _rolling_realized_volatility(candles) -> tuple[Decimal, ...]:
        closes = [candle.close for candle in candles]
        returns = [(current / previous).ln() for previous, current in zip(closes, closes[1:])]
        window = VOLATILITY_WINDOW_BARS
        if len(returns) < window:
            return ()
        running_sum = sum(returns[:window], Decimal("0"))
        running_squares = sum((value * value for value in returns[:window]), Decimal("0"))
        result = []
        for start in range(len(returns) - window + 1):
            mean = running_sum / window
            variance = running_squares / window - mean * mean
            result.append(max(variance, Decimal("0")).sqrt())
            if start + window < len(returns):
                outgoing = returns[start]
                incoming = returns[start + window]
                running_sum += incoming - outgoing
                running_squares += incoming * incoming - outgoing * outgoing
        return tuple(result)

    @classmethod
    def _assess_universe(cls, symbols: tuple[str, ...], histories) -> tuple[VolatilityAssessment, ...]:
        usable: dict[str, tuple[Decimal, Decimal, int]] = {}
        initial: dict[str, tuple[str, int, tuple[str, ...]]] = {}
        for symbol in symbols:
            candles, quality = histories[symbol]
            if quality.state != "fresh":
                initial[symbol] = (quality.state, len(candles), quality.reasons)
                continue
            rolling_vols = cls._rolling_realized_volatility(candles)
            if not rolling_vols:
                initial[symbol] = ("incomplete", len(candles), ("insufficient_96_bar_window",))
                continue
            current = rolling_vols[-1]
            ordered = sorted(rolling_vols)
            middle = len(ordered) // 2
            median = (
                ordered[middle] if len(ordered) % 2
                else (ordered[middle - 1] + ordered[middle]) / 2
            )
            usable[symbol] = (current, median, len(candles))

        if usable:
            cross_section = sorted(value[0] for value in usable.values())
            p95 = cross_section[max(0, ceil(0.95 * len(cross_section)) - 1)]
        else:
            p95 = None

        assessments = []
        for symbol in symbols:
            if symbol not in usable:
                state, count, reasons = initial[symbol]
                assessments.append(VolatilityAssessment(
                    symbol, "unknown", None, None, p95, count, state, reasons,
                ))
                continue
            current, median, count = usable[symbol]
            reasons = []
            if p95 is not None and current > p95:
                reasons.append("current_volatility_above_cross_sectional_p95")
            if current > 3 * median:
                reasons.append("current_volatility_above_3x_30d_median")
            assessments.append(VolatilityAssessment(
                symbol, "excluded" if reasons else "included", current, median, p95,
                count, "fresh", tuple(reasons),
            ))
        return tuple(assessments)

    async def _collect_symbol(
        self, symbol: str, ticker: Ticker24h, now_ms: int, volatility_history,
        ticker_received_ms: int, exchange_now_ms: Callable[[], int],
    ) -> SymbolMarketSnapshot:
        candles = list(volatility_history)
        mark_candles = []
        funding: tuple[FundingRate, ...] = ()
        mark_price: MarkPrice | None = None
        quality: list[tuple[str, QualityReport]] = []
        errors: list[str] = []

        for interval in SUPPORTED_INTERVALS:
            for is_mark, destination, key_prefix in (
                (False, candles, "candles"), (True, mark_candles, "mark_candles")
            ):
                key = f"{key_prefix}:{interval}"
                if not is_mark and interval == "15m":
                    quality.append((key, assess_candles(
                        volatility_history,
                        now_ms=now_ms,
                        max_age_ms=self.candle_freshness_ms.get(interval),
                    )))
                    continue
                try:
                    series = await self.source.candles(
                        symbol, interval, limit=self.candle_limit, mark_price=is_mark,
                        now_ms=now_ms,
                    )
                    destination.extend(series)
                    quality.append((key, assess_candles(
                        series,
                        now_ms=now_ms,
                        max_age_ms=self.candle_freshness_ms.get(interval),
                    )))
                except Exception as exc:
                    quality.append((key, self._failure_report(exc, INTERVAL_MS[interval])))
                    errors.append(key)

        try:
            mark_price = await self.source.mark_price(symbol)
            quality.append(("mark_price", assess_observation(
                mark_price.event_time_ms, now_ms=exchange_now_ms(), max_age_ms=self.mark_freshness_ms
            )))
        except Exception as exc:
            quality.append(("mark_price", self._failure_report(exc)))
            errors.append("mark_price")

        try:
            funding = await self.source.funding_rates(symbol, limit=1)
            funding_time = max((row.funding_time_ms for row in funding), default=None)
            quality.append(("funding", assess_observation(
                funding_time, now_ms=exchange_now_ms(), max_age_ms=self.funding_freshness_ms
            )))
            if not funding:
                quality[-1] = ("funding", QualityReport(
                    "missing", None, None, reasons=("no_funding_observations",)
                ))
        except Exception as exc:
            quality.append(("funding", self._failure_report(exc)))
            errors.append("funding")

        quality.append(("ticker_24h", assess_observation(
            ticker.event_time_ms, now_ms=ticker_received_ms,
            max_age_ms=2 * INTERVAL_MS["15m"],
        )))
        return SymbolMarketSnapshot(
            symbol=symbol,
            ticker=ticker,
            candles=tuple(candles),
            mark_candles=tuple(mark_candles),
            mark_price=mark_price,
            funding=funding,
            quality=tuple(quality),
            errors=tuple(errors),
        )
