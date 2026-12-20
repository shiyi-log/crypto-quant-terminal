import asyncio
import sqlite3
from decimal import Decimal

import pytest

from apps.config import PaperConfig,RuntimeConfig
from apps.orchestrator import MarketCycle
from packages.domain import SymbolObservation
from packages.paper import PaperEngine, SQLitePaperLedger

BASE=7_776_000_000
STEP=900_000


class Feed:
    def __init__(self,day=0):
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
        if path.endswith("premiumIndex"):
            return [dict(symbol=s,time=self.now-200,markPrice="10",nextFundingTime=self.t+2*STEP) for s in self.symbols]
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
