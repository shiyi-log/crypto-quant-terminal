"""Automatic local paper rebalancing. There is no authenticated transport or order endpoint."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

import aiohttp

from apps.collector.service import PublicMarketCollector, DEFAULT_MIN_LISTING_AGE_MS
from apps.config import RuntimeConfig, StrategyConfig, RiskConfig
from apps.orchestrator.service import CollectorMarketSource, StrategyOrchestrator, OrchestratorMode
from packages.domain import Account, Position, RiskInputs, SymbolObservation
from packages.market_data.binance import AiohttpPublicTransport, BinanceUsdMSource, PublicDataUnavailable
from packages.paper import MarketQuote, PaperEngine, PaperOrder, SQLitePaperLedger, PaperValidationError

RUN_ID="momentum-paper-v1"
DAY=86_400_000
INTERVAL=900_000
MAX_AGE=60_000
HOUR_MS = 3_600_000


def outcome(status, *reasons, **details):
    return {"mode":"paper", "run_id":RUN_ID, "orders_sent":False, "status":status,
            "reasons":list(reasons), **details}


def _market_rows(data, symbols):
    result={}
    for row in data:
        symbol=row["symbol"]
        if symbol in symbols:
            if symbol in result:
                raise PaperValidationError("duplicate_quote")
            result[symbol]=row
    if result.keys()!=symbols:
        raise PaperValidationError("missing_quote")
    return result


def _quote_time(row):
    # USD-M /fapi/v1/ticker/bookTicker 的 time 是交易所交易时间。缺失时不能以接收时间代替。
    timestamp = row.get("time")
    if type(timestamp) is not int or timestamp <= 0:
        raise PaperValidationError("invalid_quote_time")
    return timestamp


def _funding_intervals(data, symbols):
    # fundingInfo 只列出有过调整的合约。只有成功读取调整清单后才可用默认周期。
    if not isinstance(data, list):
        raise PaperValidationError("invalid_funding_schedule")
    adjusted = {}
    for item in data:
        if not isinstance(item, dict):
            raise PaperValidationError("invalid_funding_schedule")
        symbol, hours = item.get("symbol"), item.get("fundingIntervalHours")
        if (not isinstance(symbol, str) or not symbol or symbol in adjusted
                or type(hours) is not int or not 1 <= hours <= 8):
            raise PaperValidationError("invalid_funding_schedule")
        adjusted[symbol] = hours * HOUR_MS
    return {symbol: adjusted.get(symbol, 8 * HOUR_MS) for symbol in symbols}


async def _funding_history(source, symbol, observed_ms, due, ts, interval, next_due):
    limit = 1000
    expected = due
    rows = []
    cursor = observed_ms + 1
    while True:
        page = await source.funding_rates(symbol, start_time_ms=cursor, end_time_ms=ts, limit=limit)
        if len(page) > limit:
            raise PaperValidationError("funding_history_incomplete")
        for row in page:
            at = row.funding_time_ms
            # 始终按上轮预告的时间定位每个结算点，实际入账时刻的微小偏差不能累积。
            if at < cursor or expected > ts or abs(at - expected) > 1000:
                raise PaperValidationError("funding_history_incomplete")
            if row.mark_price is None or at >= ts:
                raise PaperValidationError("funding_mark_missing")
            rows.append(row)
            expected += interval
            # 起止时间均包含边界。满页时从最后一次结算的下一毫秒继续。
            cursor = at + 1
        if len(page) < limit:
            break
    if not rows or expected != next_due:
        raise PaperValidationError("funding_history_incomplete")
    return rows


async def _capture(transport, source, symbols, previous, clock_ms):
    books, marks, info = await asyncio.gather(
        transport.get("/fapi/v1/ticker/bookTicker"), transport.get("/fapi/v1/premiumIndex"),
        transport.get("/fapi/v1/fundingInfo"))
    intervals = _funding_intervals(info, symbols)
    books=_market_rows(books,symbols)
    marks=_market_rows(marks,symbols)
    # 从请求前开始计时，将服务器时间响应的传输延迟也计入报价年龄上界。
    requested_ns = time.monotonic_ns()
    ts=await source.server_time()
    quotes={}
    for symbol in symbols:
        book,mark=books[symbol],marks[symbol]
        if any(not 0<=ts-_quote_time(row)<=MAX_AGE for row in (book,mark)):
            raise PaperValidationError("stale_or_future_quote")
        next_due = int(mark["nextFundingTime"])
        if next_due <= ts:
            raise PaperValidationError("pending_funding_update")
        if next_due - ts > intervals[symbol]:
            raise PaperValidationError("funding_schedule_changed")
        quotes[symbol]=MarketQuote(symbol,book["bidPrice"],book["askPrice"],mark["markPrice"],
                                   ts,"binance_usdm_public")
    settlements=[]
    if previous:
        if ts<=previous["observed_ms"]:
            raise PaperValidationError("clock_regression")
        for symbol,due in previous["next_funding"].items():
            if symbol not in quotes:
                raise PaperValidationError("held_symbol_missing")
            interval = intervals[symbol]
            next_due = int(marks[symbol]["nextFundingTime"])
            observed = previous["observed_ms"]
            prior_interval = previous.get("funding_interval_ms", {}).get(symbol)
            # 当前调整清单无法说明停机期间何时改变了周期。即使两次预告相同，
            # 周期缩短也可能在原到期时间之前产生额外结算。
            if prior_interval is None:
                # 旧检查点仅允许短间隔升级，并核对原预告是否与当前周期相容。
                if ts - observed >= HOUR_MS or due - observed > interval:
                    raise PaperValidationError("funding_schedule_unknown")
            elif prior_interval != interval:
                raise PaperValidationError("funding_schedule_changed")
            if due > ts:
                if due != next_due:
                    raise PaperValidationError("funding_schedule_changed")
                # 两次预告相同也可能在停机时临时缩短过周期，先确认期间没有结算。
                if await source.funding_rates(symbol, start_time_ms=observed + 1,
                                              end_time_ms=ts, limit=1):
                    raise PaperValidationError("funding_schedule_changed")
                continue
            rows = await _funding_history(source, symbol, observed, due, ts, interval, next_due)
            for row in rows:
                # 资金费按实际结算时刻入账，不能覆盖稍后采集的实时估值。
                settlements.append(replace(quotes[symbol],mark_price=row.mark_price,
                    funding_rate=row.rate,funding_time_ms=row.funding_time_ms,as_of_ms=row.funding_time_ms))
    if abs(clock_ms()-ts)>MAX_AGE:
        raise PaperValidationError("quote_clock_mismatch")
    return ts,quotes,books,marks,intervals,requested_ns,sorted(settlements,key=lambda q:q.as_of_ms)


class _FrozenMarket:
    def __init__(self,cycle):
        self.cycle=cycle

    async def collect(self):
        return self.cycle


async def _apply(config,ledger,market,prior,capture,clock_ms):
    ts,quotes,books,marks,intervals,requested_ns,settlements=capture
    initial=config.risk.reference_equity_usdt
    started=prior["started_at_ms"] if prior else ts
    engine=PaperEngine(ledger,run_id=RUN_ID,started_at_ms=started,initial_equity=initial)
    if prior:
        if set(prior["next_funding"])!={pos.symbol for pos in engine.positions}:
            raise PaperValidationError("ledger_positions_mismatch")
        # 恢复时使用账本中校验过的上轮标记价。本轮价格只用于后续估值。
        if engine.account().equity != Decimal(prior["equity"]):
            raise PaperValidationError("ledger_balance_mismatch")
    for settlement in settlements:
        engine.settle_funding(settlement)
    current=engine.snapshot(quotes)
    peak=max(current.equity,Decimal(prior["peak"]) if prior else initial)
    day_start=initial
    if prior:
        day_start=Decimal(prior["day_start"] if ts//DAY==prior["observed_ms"]//DAY else prior["equity"])
    account=Account(positions=tuple(Position(symbol=p.symbol,side="long" if p.quantity>0 else "short",
                    quantity=abs(p.quantity),entry_price=p.average_price) for p in current.positions),
                    equity=current.equity,day_start_equity=day_start,peak_equity=peak,
                    currency="USDT",margin_mode="isolated",as_of_ms=ts)
    # Local orders are immediate and atomic. No venue order or resting protection exists.
    checks=RiskInputs(data_fresh=True,data_complete=True,ledger_reconciled=True,orders_reconciled=True,
        balances_reconciled=True,positions_reconciled=True,protection_known=True,market_connected=True,
        exchange_connected=True)
    strategy=StrategyOrchestrator(_FrozenMarket(market),account_source=lambda:account,checks_source=lambda:checks)
    plan=await strategy.run_once()
    if plan.portfolio is None:
        raise PaperValidationError("strategy_plan_missing")
    # Share the strategy's step-size and reversal handling while keeping all fills local.
    strategy.mode=OrchestratorMode.PAPER
    # 退池持仓仅补足平仓需要的合约规格和当前标记价，不参加信号计算。
    candidates = {o.symbol for o in market.observations}
    excluded = {p.symbol for p in account.positions} - candidates
    execution_market = market
    if excluded:
        exits = tuple(
            SymbolObservation.model_validate({
                **row, "price": quotes[row["symbol"]].mark_price, "tradable": False,
            })
            for row in prior["observations"] if row["symbol"] in excluded
        )
        if len(exits) != len(excluded) or {o.symbol for o in exits} != excluded:
            raise PaperValidationError("held_contract_missing")
        execution_market = replace(market, observations=market.observations + exits)
    intents = strategy._order_deltas(
        portfolio=plan.portfolio, positions=account.positions, market=execution_market, created_at_ms=ts,
    )
    intents = [
        i for i in intents if i.reduce_only
        or (i.symbol in candidates and plan.status == "completed" and plan.risk_mode == "normal")
    ]
    required = {}
    for intent in intents:
        key = (intent.symbol, intent.side)
        required[key] = required.get(key, Decimal(0)) + intent.quantity
        qty=Decimal(books[intent.symbol]["askQty" if intent.side=="BUY" else "bidQty"])
        if not qty.is_finite() or qty < required[key]:
            raise PaperValidationError("insufficient_order_book_depth")
    for intent in sorted(intents,key=lambda i:not i.reduce_only):
        order=PaperOrder(order_id=intent.client_order_id,symbol=intent.symbol,side=intent.side,
            quantity=intent.quantity,order_type="MARKET",created_at_ms=ts,reduce_only=intent.reduce_only,
            strategy_id=intent.strategy_id)
        if engine.submit(order,quotes[intent.symbol]) is None:
            raise PaperValidationError("paper_fill_rejected")
    after=engine.snapshot(quotes)
    summary=outcome("completed" if not plan.reasons else "reduce_only", *plan.reasons,
        decision_ms=market.as_of_ms,observed_ms=ts,started_at_ms=started,day_start=str(day_start),
        peak=str(max(peak,after.equity)),equity=str(after.equity),fees=str(after.fees),funding=str(after.funding),
        fills=len(intents),active_positions=len(after.positions),risk_mode=plan.risk_mode)
    ledger.save_cycle(RUN_ID,{**summary,
        "next_funding":{p.symbol:int(marks[p.symbol]["nextFundingTime"]) for p in after.positions},
        "funding_interval_ms":{p.symbol:intervals[p.symbol] for p in after.positions},
        "quotes":{s:{"book":books[s],"mark":marks[s]} for s in quotes},
        "observations":[o.model_dump(mode="json") for o in market.observations],
        "fee_rate":str(engine.fee_rate),"slippage_bps":str(engine.slippage_bps)})
    # 检查点仍在整批事务内，原始盘口或标记价在计算与写入期间过期时一起回滚。
    commit_ms = clock_ms()
    # 本机时间偏慢或回拨不能延长报价有效期。经过时间向上取整，保留原本机时钟检查。
    elapsed_ms = (time.monotonic_ns() - requested_ns + 999_999) // 1_000_000
    exchange_ms = ts + elapsed_ms
    if abs(commit_ms - ts) > MAX_AGE or abs(commit_ms - exchange_ms) > MAX_AGE or any(
        max(commit_ms, exchange_ms) - _quote_time(row) > MAX_AGE
        for rows in (books, marks) for row in rows.values()
    ):
        raise PaperValidationError("quote_expired_before_commit")
    return summary


async def _step(config,market,transport,clock_ms):
    source=BinanceUsdMSource(transport)
    if market is None:
        age=config.strategy.minimum_listing_age_days
        market=CollectorMarketSource(PublicMarketCollector(source,max_symbols=config.strategy.universe_size,
                    min_listing_age_ms=age*DAY if age else DEFAULT_MIN_LISTING_AGE_MS))
    data=await market.collect()
    if not (data.connected and data.complete and data.fresh and data.observations):
        return outcome("blocked",data.reason or "market_unavailable")
    symbols={o.symbol for o in data.observations}
    if len(symbols)!=len(data.observations) or any(not o.complete or o.as_of_ms!=data.as_of_ms for o in data.observations):
        return outcome("blocked","invalid_market_observations")
    with closing(SQLitePaperLedger(config.paper.ledger_path)) as ledger:
        with ledger.transaction():
            previous=ledger.checkpoint(RUN_ID)
        if previous and data.as_of_ms<=previous["decision_ms"]:
            if data.as_of_ms==previous["decision_ms"]:
                return outcome("duplicate",decision_ms=data.as_of_ms)
            return outcome("blocked","out_of_order_decision")
        # 交易池会轮换，仍须采集所有未平仓合约的盘口和资金费。
        if previous:
            symbols.update(previous["next_funding"])
        capture=await _capture(transport,source,symbols,previous,clock_ms)
        if not INTERVAL<=capture[0]-data.as_of_ms<2*INTERVAL:
            return outcome("blocked","not_latest_closed_candle")
        with ledger.transaction():
            if ledger.checkpoint(RUN_ID)!=previous:
                return outcome("blocked","concurrent_cycle")
            return await _apply(config,ledger,data,previous,capture,clock_ms)


async def paper_cycle(config:RuntimeConfig,*,market=None,transport=None,clock_ms=lambda:time.time_ns()//1_000_000):
    if not config.paper.enabled:
        return outcome("disabled")
    if not config.market_data.enabled:
        return outcome("blocked","market_data_disabled")
    # The shared strategy has frozen risk and signal parameters. Do not silently ignore overrides.
    if (replace(config.risk,reference_equity_usdt=RiskConfig().reference_equity_usdt)!=RiskConfig() or
        replace(config.strategy,universe_size=50,minimum_listing_age_days=None)!=StrategyConfig()):
        return outcome("blocked","unsupported_paper_policy")
    try:
        if transport is not None:
            return await _step(config,market,transport,clock_ms)
        async with AiohttpPublicTransport(config.market_data.http_base_url,
                config.market_data.request_timeout_seconds) as client:
            return await _step(config,market,client,clock_ms)
    except PublicDataUnavailable as exc:
        return outcome("blocked",exc.code)
    except PaperValidationError as exc:
        return outcome("blocked",str(exc))
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError, sqlite3.Error, aiohttp.ClientError) as exc:
        return outcome("blocked",type(exc).__name__)
