import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

import pytest

from apps.config import PaperConfig,RuntimeConfig
from apps.orchestrator import MarketCycle
from packages.domain import SymbolObservation
from packages.execution import OrderIntent
from packages.paper import PaperEngine, SQLitePaperLedger

BASE=7_776_000_000
STEP=900_000
HOUR=3_600_000


class Feed:
    def __init__(self,day=0,*,hours=8):
        self.hours=hours
        self.t=BASE+day*STEP
        self.now=self.t+STEP+10000
        self.age=50
        self.qty="100"
        self.settled=False
        self.missing=False
        self.disconnected=False
    @property
    def symbols(self):
        return [f"COIN{i}USDT" for i in range(20)]
    async def collect(self):
        observations=[]
        for i,symbol in enumerate(self.symbols):
            score = Decimal(20-i if i<10 else i-19)
            frames = ("15m","1h","4h","1d")
            observations.append(SymbolObservation(symbol=symbol,as_of_ms=self.t,listed_at_ms=0,price=10,
                volume_24h_usdt=1000000,returns_by_timeframe=dict.fromkeys(frames,score),
                vol_by_timeframe=dict.fromkeys(frames,Decimal(".1")),quantity_step=".1",
                min_quantity=".1",min_notional=1,tick_size=".1"))
        return MarketCycle(tuple(observations),self.t,True,True,not self.disconnected,"fixture")
    async def get(self,path,params=None):
        if path.endswith("/time"):
            return {"serverTime":self.now}
        if path.endswith("bookTicker"):
            return [dict(symbol=s,time=self.now-self.age,bidPrice="9.99",askPrice="10.01",
                         bidQty=self.qty,askQty=self.qty) for s in self.symbols]
        if path.endswith("fundingInfo"):
            if self.hours == 8:
                return []
            return [dict(symbol=s, fundingIntervalHours=self.hours) for s in self.symbols]
        if path.endswith("premiumIndex"):
            due = BASE + 2 * STEP
            interval = self.hours * HOUR
            next_due = due + ((self.now - due) // interval + 1) * interval
            return [dict(symbol=s,time=self.now-200,markPrice="10",nextFundingTime=next_due) for s in self.symbols]
        if path.endswith("fundingRate"):
            if not self.settled:
                return []
            return [dict(symbol=params["symbol"],fundingRate=".0001",markPrice="10",fundingTime=BASE+2*STEP)]
        raise AssertionError(path)


def run(tmp_path,feed):
    from apps.paper.runtime import paper_cycle
    config=RuntimeConfig(paper=PaperConfig(True,str(tmp_path/"ledger.sqlite3")))
    return asyncio.run(paper_cycle(config,market=feed,transport=feed,clock_ms=lambda:feed.now))


def test_paper_cycle_restart_idempotency_and_settlement(tmp_path):
    first=run(tmp_path,Feed())
    assert first["status"]=="completed" and first["orders_sent"] is False
    assert first["fills"]>0 and Decimal(first["fees"])>0
    assert Decimal(first["equity"])<1000
    assert run(tmp_path,Feed())["status"]=="duplicate"
    later=Feed(1)
    assert "funding" in str(run(tmp_path,later)["reasons"])
    later.settled=True
    assert run(tmp_path,later)["status"]=="completed"
    assert run(tmp_path,Feed())["status"]=="blocked"
    ledger=SQLitePaperLedger(tmp_path/"ledger.sqlite3")
    assert len(ledger.funding(first["run_id"]))==first["fills"]
    ledger.close()


@pytest.mark.parametrize(("attr","value"),[("age",65000),("age",-5000),("qty","0.01"),("disconnected",True)])
def test_bad_market_never_fills(tmp_path,attr,value):
    feed=Feed()
    setattr(feed,attr,value)
    assert run(tmp_path,feed)["status"]=="blocked"
    ledger=SQLitePaperLedger(tmp_path/"ledger.sqlite3")
    assert not ledger.fills("momentum-paper-v1")
    ledger.close()


@pytest.mark.parametrize("endpoint", ["bookTicker", "premiumIndex"])
@pytest.mark.parametrize("invalid", ["missing", None, True, 0, "timestamp", "numeric_string", "fraction"])
def test_missing_or_malformed_exchange_time_blocks_entire_batch(tmp_path, endpoint, invalid):
    class InvalidTimeFeed(Feed):
        async def get(self, path, params=None):
            rows = await super().get(path, params)
            if path.endswith(endpoint):
                row = rows[-1]
                if invalid == "missing":
                    del row["time"]
                elif invalid == "fraction":
                    row["time"] += 0.25
                elif invalid == "numeric_string":
                    row["time"] = str(row["time"])
                else:
                    row["time"] = invalid
            return rows

    result = run(tmp_path, InvalidTimeFeed())
    assert result["status"] == "blocked" and result["orders_sent"] is False
    assert result["reasons"] == ["invalid_quote_time"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        assert not ledger.fills(result["run_id"])


@pytest.mark.parametrize(("age", "status"), [(60_000, "completed"), (60_001, "blocked"), (-1, "blocked")])
def test_usdm_book_ticker_transaction_time_boundary(tmp_path, monkeypatch, age, status):
    monkeypatch.setattr("apps.paper.runtime.time.monotonic_ns", lambda: 0)

    class UsdMFeed(Feed):
        async def get(self, path, params=None):
            if path == "/fapi/v1/ticker/bookTicker":
                return [{"symbol": symbol, "bidPrice": "9.99", "bidQty": "100", "askPrice": "10.01",
                         "askQty": "100", "time": self.now - age} for symbol in self.symbols]
            return await super().get(path, params)

    result = run(tmp_path, UsdMFeed())
    assert result["status"] == status
    if status == "blocked":
        assert result["reasons"] == ["stale_or_future_quote"]


def test_crash_mid_batch_rolls_back_every_fill(tmp_path,monkeypatch):
    submit=PaperEngine.submit
    calls=[]
    def fail(self,order,quote):
        calls.append(order)
        if len(calls)==2:
            raise OSError("simulated disk error")
        return submit(self,order,quote)
    with monkeypatch.context() as patch:
        patch.setattr(PaperEngine,"submit",fail)
        assert run(tmp_path,Feed())["status"]=="blocked"
    assert len(calls)==2
    with sqlite3.connect(tmp_path/"ledger.sqlite3") as db:
        for table in ("paper_orders","paper_runs","paper_fills","paper_snapshots"):
            assert db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]==0
    assert run(tmp_path,Feed())["fills"]>1


def test_corrupt_fill_blocks_recovery(tmp_path):
    assert run(tmp_path,Feed())["fills"]>1
    with sqlite3.connect(tmp_path/"ledger.sqlite3") as db:
        db.execute("DELETE FROM paper_fills WHERE rowid=1")
    feed=Feed(1)
    feed.settled=True
    assert "ledger" in str(run(tmp_path,feed)["reasons"])


def test_disabled_paper_does_not_touch_network_or_disk(tmp_path):
    from apps.paper.runtime import paper_cycle
    config=RuntimeConfig(paper=PaperConfig(False,str(tmp_path/"disabled.sqlite3")))
    assert asyncio.run(paper_cycle(config))["status"]=="disabled"
    assert not list(tmp_path.iterdir())


def test_scheduler_recovers_without_drift_and_skips_missed_intervals():
    from apps.orchestrator.runtime import schedule
    times=iter([100,102,108,2005])
    delays=[]
    calls=[]
    async def action():
        calls.append(1)
        if len(calls)==1:
            raise TimeoutError()
        return {"status":"completed"}
    async def wait(delay):
        delays.append(delay)
        if len(delays)==2:
            raise asyncio.CancelledError
    asyncio.run(schedule(action,900,clock=lambda:next(times),sleep=wait))
    assert len(calls)==2 and 0<delays[0]<=30
    assert len(delays)==2 and 0<delays[1]<=900


def test_cli_runs_explicit_paper_cycle(tmp_path,monkeypatch,capsys):
    import run as cli
    config=tmp_path/"config.toml"
    config.write_text('[paper]\nenabled = true\n')
    async def blocked(config):
        return {"status":"blocked","orders_sent":False,"reasons":["market_disabled"]}
    monkeypatch.setattr("apps.paper.runtime.paper_cycle",blocked)
    assert cli.main(["paper","--once","--config",str(config)])==2
    assert "market_disabled" in capsys.readouterr().out


@pytest.mark.parametrize("mark", ["9.95", "10.05"])
def test_restart_checks_previous_marks_before_revaluing_open_positions(tmp_path, mark):
    class MovingFeed(Feed):
        async def get(self, path, params=None):
            rows = await super().get(path, params)
            if path.endswith("premiumIndex"):
                rows[0]["markPrice"] = mark
            return rows

    first = run(tmp_path, Feed())
    assert first["active_positions"] > 0
    feed = MovingFeed(1)
    feed.settled = True
    result = run(tmp_path, feed)
    assert result["status"] == "completed", result
    assert Decimal(result["equity"]) != Decimal(first["equity"])
    assert result["orders_sent"] is False


class RotatingFeed(Feed):
    async def collect(self):
        market = await super().collect()
        replacement = market.observations[0].model_copy(update={"symbol": "NEWUSDT"})
        return replace(market, observations=(replacement, *market.observations[1:]))

    async def get(self, path, params=None):
        rows = await super().get(path, params)
        if path.endswith(("bookTicker", "premiumIndex")):
            rows.append(dict(rows[0], symbol="NEWUSDT"))
            if path.endswith("premiumIndex"):
                rows[0]["markPrice"] = "10.05"
        return rows


def test_held_symbol_leaving_universe_is_valued_settled_and_closed(tmp_path):
    first = run(tmp_path, Feed())
    feed = RotatingFeed(1)
    feed.settled = True
    result = run(tmp_path, feed)
    assert result["status"] == "completed", result
    assert result["orders_sent"] is False
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        run_id = first["run_id"]
        checkpoint = ledger.checkpoint(run_id)
        assert "COIN0USDT" not in {row["symbol"] for row in checkpoint["observations"]}
        assert "COIN0USDT" not in checkpoint["next_funding"]
        assert "NEWUSDT" in checkpoint["next_funding"]
        assert ledger.latest_marks(run_id)["COIN0USDT"] == (Decimal("10.05"), feed.now)
        assert any(row[0] == "COIN0USDT" for row in ledger.funding(run_id))
        fills = [f for f in ledger.fills(run_id) if f.symbol == "COIN0USDT"]
        assert [f.side for f in fills] == ["BUY", "SELL"]
        assert fills[0].quantity == fills[1].quantity


def test_missing_quote_for_excluded_position_blocks_batch(tmp_path):
    class MissingFeed(RotatingFeed):
        async def get(self, path, params=None):
            rows = await super().get(path, params)
            if path.endswith("bookTicker"):
                return [r for r in rows if r["symbol"] != "COIN0USDT"]
            return rows

    first = run(tmp_path, Feed())
    feed = MissingFeed(1)
    feed.settled = True
    result = run(tmp_path, feed)
    assert result["reasons"] == ["missing_quote"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        assert ledger.checkpoint(first["run_id"])["decision_ms"] == BASE


@pytest.mark.parametrize(("depth", "expected"), [("14.9", "blocked"), ("15", "completed")])
def test_same_side_batch_depth_before_any_paper_fill(tmp_path, monkeypatch, depth, expected):
    first = run(tmp_path, Feed())
    feed = Feed(1)
    feed.settled = True
    feed.qty = depth

    # 当前策略分两轮反手。在撮合边界注入两笔同方向指令，验证合计深度限制。
    def reversal(self, **kwargs):
        return tuple(
            OrderIntent(
                client_order_id=name, symbol="COIN0USDT", side="SELL",
                quantity=Decimal("7.5"), quantity_step=Decimal("0.1"), limit_price=Decimal("10"),
                created_at_ms=feed.now, timeout_at_ms=feed.now + 60_000, reduce_only=reduce,
            )
            for name, reduce in (("close-long", True), ("open-short", False))
        )

    monkeypatch.setattr("apps.paper.runtime.StrategyOrchestrator._order_deltas", reversal)
    result = run(tmp_path, feed)
    assert result["status"] == expected, result
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        run_id = first["run_id"]
        if expected == "blocked":
            assert result["reasons"] == ["insufficient_order_book_depth"]
            assert len(ledger.fills(run_id)) == first["fills"]
            assert not ledger.funding(run_id)
        else:
            assert len(ledger.fills(run_id)) == first["fills"] + 2


@pytest.mark.parametrize("endpoint", ["bookTicker", "premiumIndex"])
@pytest.mark.parametrize(("elapsed_ms", "offset_ms", "rollback_ms"), [
    (5_000, 0, 0), (20_000, 0, 0), (20_000, -30_000, 0), (20_000, 0, 30_000),
])
def test_original_quote_age_at_commit_controls_entire_batch(
    tmp_path, monkeypatch, endpoint, elapsed_ms, offset_ms, rollback_ms,
):
    from apps.paper.runtime import StrategyOrchestrator, paper_cycle

    class DelayedQuoteFeed(RotatingFeed):
        async def get(self, path, params=None):
            rows = await super().get(path, params)
            if path.endswith(endpoint):
                rows[0]["time"] = self.now - 55_000
            return rows

    first = run(tmp_path, Feed())
    feed = DelayedQuoteFeed(1)
    feed.settled = True
    run_once = StrategyOrchestrator.run_once

    wall_ms = feed.now + offset_ms
    ticks_ns = 0

    async def slow_strategy(self):
        nonlocal ticks_ns, wall_ms
        plan = await run_once(self)
        ticks_ns += elapsed_ms * 1_000_000
        wall_ms += elapsed_ms - rollback_ms
        return plan

    monkeypatch.setattr("apps.paper.runtime.time.monotonic_ns", lambda: ticks_ns)
    monkeypatch.setattr(StrategyOrchestrator, "run_once", slow_strategy)
    config = RuntimeConfig(paper=PaperConfig(True, str(tmp_path / "ledger.sqlite3")))
    result = asyncio.run(paper_cycle(config, market=feed, transport=feed, clock_ms=lambda: wall_ms))
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        run_id = first["run_id"]
        if elapsed_ms == 5_000:
            assert result["status"] == "completed", result
            assert len(ledger.fills(run_id)) > first["fills"]
        else:
            assert result["reasons"] == ["quote_expired_before_commit"], result
            assert ledger.checkpoint(run_id)["decision_ms"] == BASE
            assert len(ledger.fills(run_id)) == first["fills"]
            assert not ledger.funding(run_id)


@pytest.mark.parametrize("count, fault", [
    (1000, None), (1001, None), (2000, None), (1001, "gap"), (1001, "repeat"),
])
def test_funding_history_pages_across_settlements(count, fault):
    from apps.paper.runtime import _capture
    from packages.market_data.binance import BinanceUsdMSource
    from packages.paper import PaperValidationError

    interval = 8 * 3_600_000
    due = BASE + 2 * STEP
    expected = [due + i * interval for i in range(count)]
    starts = []

    class FundingFeed(Feed):
        async def get(self, path, params=None):
            if not path.endswith("fundingRate"):
                return await super().get(path, params)
            start = params["startTime"]
            starts.append(start)
            assert len(starts) <= count // 1000 + 1
            assert params["endTime"] == self.now and params["limit"] == 1000
            times = [t for t in expected if t >= start][:1000]
            if len(starts) == 2:
                if fault == "gap":
                    times = [expected[999] + interval + 1001]
                elif fault == "repeat":
                    times = [expected[999]]
            return [dict(symbol=params["symbol"], fundingRate=".0001", markPrice="10",
                         fundingTime=t) for t in times]

    feed = FundingFeed(1 + (count - 1) * interval // STEP)
    previous = {"observed_ms": due - STEP, "next_funding": {"COIN0USDT": due},
                "funding_interval_ms": {"COIN0USDT": interval}}
    capture = _capture(feed, BinanceUsdMSource(feed), {"COIN0USDT"}, previous, lambda: feed.now)
    if fault:
        if fault == "gap":
            with pytest.raises(PaperValidationError, match="funding_history_incomplete"):
                asyncio.run(capture)
        else:
            with pytest.raises(ValueError, match="outside requested time range"):
                asyncio.run(capture)
        assert len(starts) == 2
    else:
        settlements = asyncio.run(capture)[-1]
        assert [q.funding_time_ms for q in settlements] == expected
        assert starts == [previous["observed_ms"] + 1, *(t + 1 for t in expected[999::1000])]


@pytest.mark.parametrize("hours", [1, 4])
@pytest.mark.parametrize("missing", [1, 2, None], ids=["middle", "tail", "complete"])
def test_each_contract_funding_slot_required_before_checkpoint(tmp_path, hours, missing):
    due = BASE + 2 * STEP
    interval = hours * HOUR

    class RecoveryFeed(Feed):
        async def get(self, path, params=None):
            if path.endswith("fundingRate"):
                return [
                    dict(symbol=params["symbol"], fundingRate=".0001", markPrice="10",
                         fundingTime=due + slot * interval + slot)
                    for slot in range(3)
                    if params["symbol"] != "COIN0USDT" or slot != missing
                ]
            return await super().get(path, params)

    first = run(tmp_path, Feed(hours=hours))
    assert first["status"] == "completed", first
    run_id = first["run_id"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        checkpoint = ledger.checkpoint(run_id)
        fills = ledger.fills(run_id)
    result = run(tmp_path, RecoveryFeed(1 + 2 * interval // STEP, hours=hours))
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        if missing is None:
            assert result["status"] == "completed", result
            assert len(ledger.funding(run_id)) == 3 * first["active_positions"]
            assert ledger.checkpoint(run_id)["funding_interval_ms"]["COIN0USDT"] == interval
        else:
            assert result["status"] == "blocked", result
            assert result["reasons"] == ["funding_history_incomplete"]
            assert ledger.checkpoint(run_id) == checkpoint
            assert ledger.fills(run_id) == fills
            assert not ledger.funding(run_id)


def test_interval_change_during_outage_cannot_hide_a_skipped_settlement(tmp_path):
    class ChangedSchedule(Feed):
        async def get(self, path, params=None):
            if path.endswith("fundingRate"):
                return [dict(symbol=params["symbol"], fundingRate=".0001", markPrice="10",
                             fundingTime=BASE + 2 * STEP + slot * 8 * HOUR) for slot in range(2)]
            return await super().get(path, params)

    first = run(tmp_path, Feed(hours=4))
    result = run(tmp_path, ChangedSchedule(1 + 8 * HOUR // STEP))
    assert result["reasons"] == ["funding_schedule_changed"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        assert ledger.checkpoint(first["run_id"])["decision_ms"] == BASE
        assert not ledger.funding(first["run_id"])


@pytest.mark.parametrize("previous_hours,reason", [
    (8, "funding_schedule_changed"), (None, "funding_schedule_unknown"),
])
def test_unchanged_next_due_cannot_prove_no_intervening_funding(previous_hours, reason):
    from apps.paper.runtime import _capture
    from packages.market_data.binance import BinanceUsdMSource
    from packages.paper import PaperValidationError

    # 上次 00:00 预告 08:00，05:00 仍预告 08:00，却无法排除期间已在 04:00 结算。
    start = BASE + 2 * STEP
    feed = Feed(1 + 5 * HOUR // STEP, hours=4)
    previous = {"observed_ms": start, "next_funding": {"COIN0USDT": start + 8 * HOUR}}
    if previous_hours:
        previous["funding_interval_ms"] = {"COIN0USDT": previous_hours * HOUR}
    with pytest.raises(PaperValidationError, match=reason):
        asyncio.run(_capture(feed, BinanceUsdMSource(feed), {"COIN0USDT"}, previous, lambda: feed.now))


@pytest.mark.parametrize("data", [
    {}, [{"symbol": "COIN0USDT", "fundingIntervalHours": True}],
    [{"symbol": "COIN0USDT", "fundingIntervalHours": 4}] * 2,
])
def test_invalid_adjustment_list_cannot_fall_back_to_eight_hours(tmp_path, data):
    class BadSchedule(Feed):
        async def get(self, path, params=None):
            if path.endswith("fundingInfo"):
                return data
            return await super().get(path, params)

    result = run(tmp_path, BadSchedule())
    assert result["reasons"] == ["invalid_funding_schedule"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        assert ledger.checkpoint(result["run_id"]) is None


@pytest.mark.parametrize("event", ["settled", "none", "unavailable"])
def test_check_history_inside_unchanged_funding_window(tmp_path, event):
    from packages.market_data.binance import PublicDataUnavailable

    class InterimFeed(Feed):
        queried = False

        async def get(self, path, params=None):
            if not path.endswith("fundingRate"):
                return await super().get(path, params)
            self.queried = True
            assert params["startTime"] == prior["observed_ms"] + 1
            assert params["endTime"] == self.now
            if event == "unavailable":
                raise PublicDataUnavailable(None, "tls_error", path)
            if event == "settled":
                return [dict(symbol=params["symbol"], fundingRate=".0001", markPrice="10",
                             fundingTime=BASE + 2 * STEP + 4 * HOUR)]
            return []

    first = run(tmp_path, Feed())
    settlement = Feed(1)
    settlement.settled = True
    assert run(tmp_path, settlement)["status"] == "completed"
    run_id = first["run_id"]
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        prior = ledger.checkpoint(run_id)
        funding = ledger.funding(run_id)
        fills = ledger.fills(run_id)
    feed = InterimFeed(1 + 5 * HOUR // STEP)
    result = run(tmp_path, feed)
    assert feed.queried
    with closing(SQLitePaperLedger(tmp_path / "ledger.sqlite3")) as ledger:
        assert ledger.funding(run_id) == funding
        if event == "none":
            assert result["status"] == "completed", result
            assert ledger.checkpoint(run_id)["decision_ms"] == feed.t
        else:
            assert result["status"] == "blocked", result
            assert ledger.checkpoint(run_id) == prior
            assert ledger.fills(run_id) == fills
