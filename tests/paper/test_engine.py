from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from packages.paper import (
    MarketQuote,
    PaperDemoCoordinator,
    PaperEngine,
    PaperFill,
    PaperOrder,
    PaperSnapshot,
    PaperValidationError,
    SQLitePaperLedger,
)


def quote(
    *,
    symbol: str = "BTCUSDT",
    at: int = 1_000,
    bid: str = "100",
    ask: str = "101",
    mark: str = "100.5",
    funding_rate: str = "0",
    funding_time_ms: int | None = None,
) -> MarketQuote:
    return MarketQuote(
        symbol=symbol,
        bid=Decimal(bid),
        ask=Decimal(ask),
        mark_price=Decimal(mark),
        as_of_ms=at,
        source="binance_usdm_public",
        funding_rate=Decimal(funding_rate),
        funding_time_ms=funding_time_ms,
    )


def order(
    *,
    order_id: str = "o-1",
    symbol: str = "BTCUSDT",
    side: str = "BUY",
    price: str = "101",
    quantity: str = "1",
    reduce_only: bool = False,
    created_at_ms: int = 1,
) -> PaperOrder:
    return PaperOrder(
        order_id=order_id,
        symbol=symbol,
        side=side,
        quantity=Decimal(quantity),
        limit_price=Decimal(price),
        reduce_only=reduce_only,
        created_at_ms=created_at_ms,
    )


def test_synthetic_quote_is_rejected() -> None:
    with pytest.raises(PaperValidationError, match="synthetic"):
        quote_source = "synthetic_fixture"
        MarketQuote("BTCUSDT", Decimal("100"), Decimal("101"), Decimal("100.5"), 1, quote_source)


def test_fill_rejects_negative_fee_invalid_side_and_synthetic_source() -> None:
    kwargs = dict(
        fill_id="f-1",
        order_id="o-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        expected_price=Decimal("100"),
        actual_price=Decimal("100"),
        fee=Decimal("0"),
        funding_fee=Decimal("0"),
        occurred_at_ms=1,
        source="binance_usdm_public",
    )
    with pytest.raises(PaperValidationError, match="fee cannot be negative"):
        PaperFill(**{**kwargs, "fee": Decimal("-0.01")})
    with pytest.raises(PaperValidationError, match="side must be BUY or SELL"):
        PaperFill(**{**kwargs, "side": "HOLD"})
    with pytest.raises(PaperValidationError, match="synthetic"):
        PaperFill(**{**kwargs, "source": "synthetic_fixture"})


def test_limit_fill_records_exact_costs_and_snapshot(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-1", started_at_ms=1, fee_rate=Decimal("0.001"))

    fill = engine.submit(order(), quote())

    assert fill is not None
    assert fill.actual_price == Decimal("101")
    assert fill.fee == Decimal("0.101")
    assert ledger.fills("run-1")[0] == fill
    snapshot = engine.account({"BTCUSDT": quote()})
    assert snapshot.equity == Decimal("999.399")
    assert snapshot.positions[0].quantity == Decimal("1")
    ledger.close()


def test_unfilled_limit_is_persisted_without_creating_a_position(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-2", started_at_ms=1)

    assert engine.submit(order(price="99"), quote()) is None
    assert ledger.fills("run-2") == ()
    assert engine.positions == ()
    ledger.close()


def test_restart_rebuilds_fills_and_observation_window(tmp_path) -> None:
    path = tmp_path / "paper.sqlite3"
    ledger = SQLitePaperLedger(path)
    first = PaperEngine(ledger, run_id="run-3", started_at_ms=0)
    first.submit(order(), quote(at=10_000))
    first.settle_funding(quote(at=20_000, mark="100", funding_rate="0.0001", funding_time_ms=19_000))
    ledger.close()

    reopened = SQLitePaperLedger(path)
    second = PaperEngine(reopened, run_id="run-3", started_at_ms=0)
    assert second.positions[0].quantity == Decimal("1")
    assert second.observation_status(30 * 24 * 60 * 60 * 1000).ready
    assert len(reopened.observation_times("run-3")) >= 1
    reopened.close()


def test_funding_requires_observed_settlement_and_is_recorded_once(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-4", started_at_ms=0)
    engine.submit(order(), quote())
    ordinary_15m_quote = quote(at=10_000, mark="100", funding_rate="0.001")
    assert engine.settle_funding(ordinary_15m_quote) == Decimal("0")
    assert engine.settle_funding(quote(at=20_000, mark="100", funding_rate="0.001")) == Decimal("0")
    funding_quote = quote(
        at=30_000,
        mark="100",
        funding_rate="0.001",
        funding_time_ms=25_000,
    )
    first = engine.settle_funding(funding_quote)
    second = engine.settle_funding(quote(
        at=40_000,
        mark="100",
        funding_rate="0.001",
        funding_time_ms=25_000,
    ))
    assert first == Decimal("-0.1")
    assert second == Decimal("0")
    assert len(ledger.funding("run-4")) == 1
    ledger.close()


def test_conflicting_funding_payload_is_rejected(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    PaperEngine(ledger, run_id="run-funding-conflict", started_at_ms=0)
    ledger.append_funding("run-funding-conflict", "BTCUSDT", Decimal("-0.1"), Decimal("100"), Decimal("0.001"), 25_000)
    with pytest.raises(PaperValidationError, match="funding_id already exists with different content"):
        ledger.append_funding("run-funding-conflict", "BTCUSDT", Decimal("-0.2"), Decimal("100"), Decimal("0.001"), 25_000)
    assert ledger.funding("run-funding-conflict") == (("BTCUSDT", Decimal("-0.1"), Decimal("100"), Decimal("0.001"), 25_000),)
    ledger.close()


def test_reduce_only_caps_quantity_and_never_reverses_a_position(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-reduce", started_at_ms=0)
    engine.submit(order(side="SELL", price="100"), quote())

    fill = engine.submit(
        order(order_id="reduce-short", side="BUY", quantity="2", reduce_only=True),
        quote(at=2_000),
    )

    assert fill is not None
    assert fill.quantity == Decimal("1")
    assert engine.positions == ()
    assert ledger.fills("run-reduce")[-1].quantity == Decimal("1")
    ledger.close()


def test_reduce_only_rejects_an_order_that_would_add_or_reverse_exposure(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-reduce-reject", started_at_ms=0)

    assert engine.submit(order(reduce_only=True), quote()) is None
    assert engine.positions == ()
    assert ledger.fills("run-reduce-reject") == ()
    ledger.close()


def test_snapshot_keeps_marks_for_every_position_and_restores_them(tmp_path) -> None:
    path = tmp_path / "paper.sqlite3"
    ledger = SQLitePaperLedger(path)
    engine = PaperEngine(ledger, run_id="run-marks", started_at_ms=0)
    engine.submit(order(), quote())
    engine.submit(
        order(order_id="eth-open", symbol="ETHUSDT", price="201"),
        quote(symbol="ETHUSDT", at=2_000, bid="200", ask="201", mark="200.5"),
    )

    snapshot = engine.account({"ETHUSDT": quote(symbol="ETHUSDT", at=3_000, bid="200", ask="201", mark="200.5")})
    assert snapshot.unrealized_pnl == Decimal("-1.0")
    assert snapshot.equity == Decimal("998.8792")
    ledger.close()

    reopened = SQLitePaperLedger(path)
    restored = PaperEngine(reopened, run_id="run-marks", started_at_ms=0)
    assert restored.account().unrealized_pnl == Decimal("-1.0")
    reopened.close()


def test_same_timestamp_fills_and_funding_keep_latest_snapshot_after_restart(tmp_path) -> None:
    path = tmp_path / "paper.sqlite3"
    ledger = SQLitePaperLedger(path)
    engine = PaperEngine(ledger, run_id="batch", started_at_ms=0)
    btc = quote()
    eth = quote(symbol="ETHUSDT", bid="200", ask="201", mark="200.5")
    assert engine.submit(order(order_id="z"), btc)
    assert engine.submit(order(order_id="a", symbol=eth.symbol, price="201"), eth)
    assert engine.account().equity == Decimal("998.8792")
    ledger.close()

    ledger = SQLitePaperLedger(path)
    engine = PaperEngine(ledger, run_id="batch", started_at_ms=0)
    assert engine.account().equity == Decimal("998.8792")
    assert engine.submit(order(order_id="close", side="SELL", price="100", reduce_only=True), btc)
    assert [fill.order_id for fill in ledger.fills("batch")] == ["z", "a", "close"]
    assert engine.account().realized_pnl == Decimal("-1")
    ledger.close()

    ledger = SQLitePaperLedger(path)
    engine = PaperEngine(ledger, run_id="batch", started_at_ms=0)
    assert engine.account().realized_pnl == Decimal("-1")
    settlement = replace(eth, as_of_ms=2_000, funding_time_ms=2_000, funding_rate=Decimal("0.001"))
    assert engine.settle_funding(settlement) == Decimal("-0.2005")
    assert engine.submit(order(order_id="reopen"), quote(at=2_000))
    snapshot = engine.account()
    ledger.append_snapshot(snapshot)
    with pytest.raises(PaperValidationError, match="different content"):
        ledger.append_snapshot(replace(snapshot, equity=snapshot.equity + 1))
    with pytest.raises(PaperValidationError, match="different content"):
        engine.snapshot({"BTCUSDT": quote(at=2_000, mark="99")})
    assert engine.account() == snapshot
    assert ledger.observation_times("batch") == (1_000, 2_000)
    ledger.close()

    ledger = SQLitePaperLedger(path)
    restored = PaperEngine(ledger, run_id="batch", started_at_ms=0)
    assert restored.account() == snapshot
    assert len(ledger.fills("batch")) == 4
    ledger.close()


def test_snapshot_insert_is_idempotent_but_conflicting_rewrite_fails(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-snapshot", started_at_ms=0)
    snapshot = engine.account()

    ledger.append_snapshot(snapshot)
    with pytest.raises(PaperValidationError, match="different content"):
        ledger.append_snapshot(PaperSnapshot(
            run_id=snapshot.run_id,
            as_of_ms=snapshot.as_of_ms,
            cash=snapshot.cash + Decimal("1"),
            equity=snapshot.equity + Decimal("1"),
            unrealized_pnl=snapshot.unrealized_pnl,
            realized_pnl=snapshot.realized_pnl,
            fees=snapshot.fees,
            funding=snapshot.funding,
            positions=snapshot.positions,
            mark_prices=snapshot.mark_prices,
        ))
    ledger.close()


def test_out_of_order_quotes_are_rejected_for_orders_and_snapshots(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-ordering", started_at_ms=0)
    engine.submit(order(), quote(at=2_000))

    with pytest.raises(PaperValidationError, match="older than the latest mark|cannot move backwards"):
        engine.submit(order(order_id="old-order"), quote(at=1_000))
    with pytest.raises(PaperValidationError, match="older than the latest mark|cannot move backwards"):
        engine.snapshot({"BTCUSDT": quote(at=1_500)})
    ledger.close()


def test_out_of_order_funding_quote_is_rejected_after_newer_observation(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run-funding-ordering", started_at_ms=0)
    engine.submit(order(), quote(at=2_000))

    with pytest.raises(PaperValidationError, match="older than the latest mark|cannot move backwards"):
        engine.settle_funding(
            quote(at=1_000, funding_rate="0.001", funding_time_ms=500)
        )


def test_quote_before_order_creation_is_rejected(tmp_path) -> None:
    ledger = SQLitePaperLedger(tmp_path / "paper.sqlite3")
    engine = PaperEngine(ledger, run_id="run", started_at_ms=0)
    with pytest.raises(PaperValidationError, match="precede order creation"):
        engine.submit(order(created_at_ms=2_000), quote(at=1_000))
    ledger.close()


def test_parallel_coordinator_requires_explicit_enable(tmp_path) -> None:
    first = PaperEngine(SQLitePaperLedger(tmp_path / "paper.sqlite3"), run_id="paper", started_at_ms=0)
    second = PaperEngine(SQLitePaperLedger(tmp_path / "demo.sqlite3"), run_id="demo", started_at_ms=0, mode="demo")
    coordinator = PaperDemoCoordinator(first, second)
    with pytest.raises(PaperValidationError, match="disabled"):
        coordinator.submit(order(), quote())


def test_parallel_coordinator_keeps_per_leg_evidence(tmp_path) -> None:
    first = PaperEngine(SQLitePaperLedger(tmp_path / "paper.sqlite3"), run_id="paper", started_at_ms=0)
    second = PaperEngine(SQLitePaperLedger(tmp_path / "demo.sqlite3"), run_id="demo", started_at_ms=0, mode="demo")
    result = PaperDemoCoordinator(first, second, enabled=True).submit(order(), quote())
    assert result.comparable
    assert result.paper_fill is not None
    assert result.demo_fill is not None
