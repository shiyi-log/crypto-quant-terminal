import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from decimal import Decimal
from threading import Barrier, Event

import pytest

from apps.execution import ExecutionService, SQLiteWorkflowStore, service
from packages.execution import DispatchResult, OrderIntent, OrderStatus


class RecordingPort:
    def __init__(self):
        self.commands = []

    def dispatch(self, command):
        self.commands.append(command)
        return DispatchResult("submitted", "fake", type(command).__name__)


def intent():
    return OrderIntent("concurrent", "BTCUSDT", "BUY", Decimal("1"), Decimal("0.01"), Decimal("100"), 1, 2)


@pytest.mark.parametrize(("durable", "stagger"), [(True, True), (True, False), (False, False)])
def test_concurrent_start_has_one_winner(tmp_path, monkeypatch, durable, stagger):
    path = tmp_path / "orders.sqlite3"
    barrier = Barrier(2, timeout=5)
    first_done = Event()
    begin = service.begin_limit
    port = RecordingPort()

    def synchronized_begin(*args, **kwargs):
        transition = begin(*args, **kwargs)
        # 两个工作线程均已生成相同的初始意图，再同时尝试登记。
        if barrier.wait() == 1 and stagger:
            # 后写方的查询已完成，直到先写方提交后才尝试落库。
            assert first_done.wait(5)
        return transition

    def start(worker):
        try:
            return worker.start(intent()).transition.workflow.status
        except ValueError as exc:
            assert str(exc) == "duplicate client_order_id: concurrent"
            return "duplicate"
        finally:
            first_done.set()

    monkeypatch.setattr(service, "begin_limit", synchronized_begin)
    with ExitStack() as stack:
        if durable:
            stores = [stack.enter_context(closing(SQLiteWorkflowStore(path))) for _ in range(2)]
            workers = [ExecutionService(port=port, execution_enabled=True, allow_increase=True, store=store)
                       for store in stores]
        else:
            workers = [ExecutionService(port=port)] * 2
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(start, workers))
        winner = OrderStatus.LIMIT_SUBMITTING if durable else OrderStatus.BLOCKED
        assert len(port.commands) == int(durable)
        assert outcomes.count(winner) == outcomes.count("duplicate") == 1
        if durable:
            assert sorted(len(worker.workflows) for worker in workers) == [0, 1]
            assert stores[0].load_all() == stores[1].load_all()
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT client_order_id, version FROM execution_workflow_events").fetchall() == [
                    ("concurrent", 1)
                ]


def test_initial_event_failure_rolls_back_and_permits_retry(tmp_path):
    path = tmp_path / "orders.sqlite3"
    port = RecordingPort()
    with closing(SQLiteWorkflowStore(path)) as store, closing(sqlite3.connect(path)) as db:
        worker = ExecutionService(port=port, execution_enabled=True, allow_increase=True, store=store)
        db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON execution_workflow_events
                      BEGIN SELECT RAISE(ABORT, 'event unavailable'); END;""")
        with pytest.raises(sqlite3.IntegrityError, match="event unavailable"):
            worker.start(intent())
        assert not port.commands and not store.load_all() and not worker.workflows
        db.execute("DROP TRIGGER fail_event")
        worker.start(intent())
        assert len(port.commands) == 1
