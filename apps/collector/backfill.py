"""Backfill closed USD-M observations into an isolated local research archive."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path

import aiohttp

from apps.collector.service import DAY_MS, DEFAULT_MIN_LISTING_AGE_MS, select_universe
from packages.market_data.archive import MarketArchive
from packages.market_data.binance import (
    AiohttpPublicTransport,
    BinanceUsdMSource,
    PublicDataUnavailable,
)
from packages.market_data.models import INTERVAL_MS, SUPPORTED_INTERVALS, Interval
from packages.market_data.quality import assess_candles


class BackfillTransport(AiohttpPublicTransport):
    """One sequential public request at a time. Stop on throttling without burst retries."""

    def __init__(self, *, base_url: str, timeout_seconds: int):
        super().__init__(base_url=base_url, timeout_seconds=timeout_seconds, retries=0)

    async def get(self, path, params=None):
        await asyncio.sleep(0.4)
        return await super().get(path, params)


def _save(path: Path, payload: dict) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(f.name, path)


async def _plan(source, now, limit, min_age, days):
    manifest = await source.contract_manifest(now)
    tickers = await source.ticker_24h()
    symbols = select_universe(
        manifest,
        tickers,
        as_of_ms=now,
        limit=limit,
        min_listing_age_ms=min_age,
    )
    contracts = {row.symbol: row for row in manifest.contracts}
    by_symbol = {row.symbol: row for row in tickers}
    candidates = {}
    for symbol in symbols:
        ticker = by_symbol[symbol]
        if ticker.event_time_ms is None or abs(ticker.event_time_ms - now) > 1_800_000:
            raise ValueError(f"stale or missing 24h ticker for {symbol}")
        candidates[symbol] = {
            "onboard_ms": contracts[symbol].onboard_time_ms,
            "quote_volume_24h": str(ticker.quote_volume),
            "ticker_ms": ticker.event_time_ms,
        }
    if len(candidates) != limit:
        raise ValueError("insufficient eligible contracts for the requested universe")
    return {
        "source": "binance_usdm",
        "exchange_time_ms": now,
        "days": days,
        "minimum_listing_age_ms": min_age,
        "candidates": candidates,
    }


def _missing_pages(rows, start, end, step):
    present = {row.open_time_ms for row in rows}
    cursor = start
    while cursor < end:
        if cursor in present:
            cursor += step
            continue
        first = cursor
        # Keep the request weight at or below five and each daily page within 200 days.
        bound = min(end, first + min(1000 * step, 200 * DAY_MS))
        while cursor < bound and cursor not in present:
            cursor += step
        yield first, cursor


async def _candles(source, store, symbol, interval: Interval, kind, start, end, now, report):
    step = INTERVAL_MS[interval]
    rows = store.load_candles(symbol, interval, kind, start, end)

    async def fetch_page(left, right):
        page = await source.candles(
            symbol,
            interval,
            limit=(right - left) // step,
            mark_price=kind == "mark",
            now_ms=now,
            start_time_ms=left,
            end_time_ms=right - 1,
        )
        previous = left - 1
        for row in page:
            if not previous < row.open_time_ms < right or row.close_time_ms >= right:
                raise ValueError("out-of-order, duplicate or out-of-window candle")
            previous = row.open_time_ms
        report["inserted_candles"] += store.insert_candles(page)
        return page

    for left, right in _missing_pages(rows, start, end, step):
        page = await fetch_page(left, right)
        # 只补查一次缺口，避免稀疏响应触发大量请求。剩余缺口由整窗复核报告。
        gap = next(_missing_pages(page, left, right, step), None)
        if gap is not None:
            await fetch_page(*gap)


def _check_series(store, symbol, interval, kind, start, end, now, report):
    step = INTERVAL_MS[interval]
    rows = store.load_candles(symbol, interval, kind, start, end)
    quality = assess_candles(rows, now_ms=now, max_age_ms=step)
    gaps = list(_missing_pages(rows, start, end, step))
    if gaps or quality.state != "fresh":
        report["issues"].append(
            {
                "symbol": symbol,
                "series": f"{kind}:{interval}",
                "quality": quality.state,
                "missing_ranges_ms": [list(pair) for pair in gaps],
            }
        )
    return len(rows)


async def _funding(source, store, symbol, start, end, report):
    # Settlement schedules change. Re-read the exchange window on resume and compare event keys.
    times = []
    cursor = start
    while cursor < end:
        page = await source.funding_rates(
            symbol,
            limit=1000,
            start_time_ms=cursor,
            end_time_ms=end - 1,
        )
        if not page and times:
            # 满页后若窗口仍覆盖下一个可能的整点结算，空续页无法证明尾部完整。
            hour = 3_600_000
            next_hour = (times[-1] // hour + 1) * hour
            if next_hour < end:
                raise ValueError("empty funding continuation before window end")
        for row in page:
            if not cursor <= row.funding_time_ms < end:
                raise ValueError("out-of-order, duplicate or out-of-window funding event")
            times.append(row.funding_time_ms)
            cursor = times[-1] + 1
        report["inserted_funding"] += store.insert_funding(page)
        if len(page) < 1000:
            break
    stored = store.load_funding(symbol, start, end)
    if times != [row.funding_time_ms for row in stored]:
        raise ValueError("funding timestamps do not reconcile to the public source")
    # Allow millisecond settlement delays. This is a gap warning, not a fixed funding schedule.
    bounds = [start, *times, end]
    if not times or any(b - a > 8 * 3_600_000 + 60_000 for a, b in zip(bounds, bounds[1:])):
        report["issues"].append({"symbol": symbol, "series": "funding", "error": "funding_gap"})
    else:
        report["funding_verified_symbols"].append(symbol)


async def backfill_market(
    source: BinanceUsdMSource,
    *,
    directory: Path,
    days: int = 30,
    limit: int = 50,
    min_age: int = DEFAULT_MIN_LISTING_AGE_MS,
    apply: bool = False,
    resume: bool = False,
) -> dict:
    """Pin one candidate universe and exchange cutoff even if the process is restarted."""
    plan_file = directory / "universe.json"
    report_file = directory / "report.json"
    server_time = await source.server_time()
    if resume:
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        if plan["source"] != "binance_usdm":
            raise ValueError("invalid archive source")
        days = plan["days"]
    else:
        plan = await _plan(source, server_time, limit, min_age, days)
    now = plan["exchange_time_ms"]
    symbols = list(plan["candidates"])
    if not symbols or type(days) is not int or days <= 0 or not 0 < now <= server_time:
        raise ValueError("invalid days, universe or exchange cutoff")
    windows = {}
    for interval in SUPPORTED_INTERVALS:
        step = INTERVAL_MS[interval]
        end = now - now % step
        windows[interval] = [end - days * DAY_MS, end]
    if any(item["onboard_ms"] > windows["1d"][0] for item in plan["candidates"].values()):
        raise ValueError("window begins before a selected contract was listed")
    expected = len(symbols) * 2 * sum(
        days * DAY_MS // INTERVAL_MS[interval] for interval in SUPPORTED_INTERVALS
    )
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    if resume and report_file.exists():
        previous = json.loads(report_file.read_text(encoding="utf-8"))
        if (
            previous["symbols"] != symbols
            or previous["exchange_time_ms"] != now
            or previous["days"] != days
            or previous.get("plan_sha256") != digest
        ):
            raise ValueError("saved plan does not match the previous report")
    report = {
        "plan_sha256": digest,
        "source": plan["source"],
        "exchange_time_ms": now,
        "days": days,
        "symbols": symbols,
        "windows_ms": windows,
        "expected_candles": expected,
        "status": "preview",
    }
    if not apply:
        return report

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".backfill.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not resume and (plan_file.exists() or report_file.exists()):
            raise ValueError("archive already has a plan, use --resume or a new --directory")
        with MarketArchive(directory / "market.sqlite3") as store:
            if not resume:
                _save(plan_file, plan)
            return await _fill(source, store, report, report_file)


async def _fill(source, store, report, report_file):
    windows = report["windows_ms"]
    now = report["exchange_time_ms"]
    report.update(
        status="incomplete",
        inserted_candles=0,
        inserted_funding=0,
        candles=0,
        funding_events=0,
        missing_candles=report["expected_candles"],
        issues=[],
        coverage={},
        funding_verified_symbols=[],
    )
    _save(report_file, report)
    halted = False
    series_windows = [(kind, tf) for tf in windows for kind in ("trade", "mark")]
    series_windows.append(("funding", "15m"))
    for symbol in report["symbols"]:
        coverage = report["coverage"][symbol] = {}
        # A batch stop still permits counting local data for every remaining series.
        for kind, interval in series_windows:
            funding = kind == "funding"
            series = "funding" if funding else f"{kind}:{interval}"
            start, end = windows[interval]
            if not halted:
                try:
                    if funding:
                        await _funding(source, store, symbol, start, end, report)
                    else:
                        await _candles(
                            source, store, symbol, interval, kind, start, end, now, report
                        )
                except (
                    ValueError,
                    PublicDataUnavailable,
                    aiohttp.ClientError,
                    TimeoutError,
                ) as exc:
                    report["issues"].append(
                        {
                            "symbol": symbol,
                            "series": series,
                            "error": str(exc) or type(exc).__name__,
                        }
                    )
                    halted = isinstance(exc, PublicDataUnavailable) and exc.stops_batch
            try:
                if funding:
                    count = len(store.load_funding(symbol, start, end))
                    report["funding_events"] += count
                else:
                    count = _check_series(store, symbol, interval, kind, start, end, now, report)
                    report["candles"] += count
                    report["missing_candles"] -= count
            except ValueError as exc:
                count = 0
                report["issues"].append(
                    {"symbol": symbol, "series": series, "error": f"invalid archive: {exc}"}
                )
            coverage[series] = count
        _save(report_file, report)
    if (
        not report["issues"]
        and report["missing_candles"] == 0
        and report["funding_verified_symbols"] == report["symbols"]
    ):
        report["status"] = "complete"
    _save(report_file, report)
    return report
