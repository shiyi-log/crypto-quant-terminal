"""行情采集回归测试：使用固定消息和内存存储，不连接交易所、不启动交易。"""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.market.collection.market_stream import (CollectorAlreadyRunning, CollectorInstanceLock, FileSpool, MarketCollector,
                           StreamConfig, _disk_capacity, normalize_message, normalize_pair, parse_config)


def trade(trade_id=42):
    return {"stream": "btcusdt@aggTrade", "data": {
        "e": "aggTrade", "E": 1700000000020, "s": "BTCUSDT", "a": trade_id,
        "p": "61234.12345678", "q": "0.00100000", "T": 1700000000000,
        "m": True, "f": 100, "l": 103,
    }}


def book():
    return {"stream": "btcusdt@depth20@100ms", "data": {
        "e": "depthUpdate", "s": "BTCUSDT", "E": 1700000000020,
        "T": 1700000000000, "U": 10, "u": 15, "pu": 9,
        "b": [["61000", "2"]], "a": [["61001", "3"]],
    }}


class MemoryStore:
    def __init__(self):
        self.ticks, self.books, self.documents = {}, {}, {}
        self.fail = False
        self.fail_book_once = False
        self.tick_batch_sizes = []

    def upsert_ticks(self, exchange, market, pair, rows):
        if self.fail:
            raise ConnectionError("测试数据库不可用")
        self.tick_batch_sizes.append(len(rows))
        for row in rows:
            self.ticks[(exchange, market, pair, row["trade_id"])] = row

    def insert_orderbooks(self, exchange, market, pair, rows):
        if self.fail or self.fail_book_once:
            self.fail_book_once = False
            raise ConnectionError("测试盘口事务失败")
        for row in rows:
            self.books[(exchange, market, pair, row["timestamp"], row["last_update_id"])] = row

    def put_document(self, key, payload):
        if self.fail:
            raise ConnectionError("测试数据库不可用")
        self.documents[key] = payload


class NormalizationTests(unittest.TestCase):
    def test_pair_formats_and_validation(self):
        self.assertEqual(normalize_pair("btcusdt"), "BTC/USDT:USDT")
        self.assertEqual(normalize_pair("BTC/USDT:USDT"), "BTC/USDT:USDT")
        self.assertEqual(normalize_pair("BTCUSDT", "spot"), "BTC/USDT")
        for value in ("BTCUSDT/../../", "ETHBTC", "", "BTC/USDT:BTC"):
            with self.assertRaises(ValueError):
                normalize_pair(value)

    def test_spot_rejects_settlement_suffix(self):
        with self.assertRaises(ValueError):
            normalize_pair("BTC/USDT:USDT", "spot")

    def test_current_official_partitioned_endpoints(self):
        connections = dict(StreamConfig().connections())
        self.assertIn("fstream.binance.com/market/stream?", connections["trades"])
        self.assertIn("@aggTrade", connections["trades"])
        self.assertIn("fstream.binance.com/public/stream?", connections["orderbooks"])
        self.assertIn("@depth20@100ms", connections["orderbooks"])
        spot = StreamConfig(pairs=("BTC/USDT",), market="spot").connections()
        self.assertIn("@trade/", spot[0][1])

    def test_explicit_raw_trade_and_multiple_kline_intervals_are_subscribed(self):
        config = StreamConfig(trade_stream="trade", kline_intervals=("1m", "5m"))
        connections = dict(config.connections())
        self.assertIn("btcusdt@trade", connections["trades"])
        self.assertIn("btcusdt@kline_1m", connections["trades"])
        self.assertIn("btcusdt@kline_5m", connections["trades"])
        self.assertEqual(config.effective_trade_stream, "trade")

    def test_aggregate_trade_preserves_precision_and_raw_ids(self):
        event = normalize_message(trade(), StreamConfig(), 1700000000100)
        self.assertEqual(event["market"], "futures")
        self.assertEqual(event["pair"], "BTC/USDT:USDT")
        self.assertEqual(event["row"]["price"], "61234.12345678")
        self.assertEqual(event["row"]["trade_id"], "42")
        self.assertTrue(event["row"]["extras"]["aggregated"])
        self.assertEqual(event["row"]["extras"]["raw"]["f"], 100)

    def test_spot_raw_trade_uses_t_not_a(self):
        message = trade()
        message["data"].update(e="trade", t=99)
        message["stream"] = "btcusdt@trade"
        config = StreamConfig(pairs=("BTC/USDT",), market="spot")
        event = normalize_message(message, config, 1700000000100)
        self.assertEqual(event["row"]["trade_id"], "99")
        self.assertFalse(event["row"]["extras"]["aggregated"])

    def test_spot_raw_trade_keeps_numeric_id_with_explicit_trade_setting(self):
        message = trade()
        message["data"].update(e="trade", t=99)
        message["stream"] = "btcusdt@trade"
        config = StreamConfig(pairs=("BTC/USDT",), market="spot", trade_stream="trade")
        event = normalize_message(message, config, 1700000000100)
        self.assertEqual(event["row"]["trade_id"], "99")

    def test_explicit_raw_trade_namespaces_id_and_preserves_original(self):
        message = trade()
        message["data"].update(e="trade", t=99)
        message["stream"] = "btcusdt@trade"
        event = normalize_message(message, StreamConfig(trade_stream="trade"), 1700000000100)
        self.assertEqual(event["row"]["trade_id"], "trade:99")
        self.assertEqual(event["row"]["extras"]["original_trade_id"], 99)
        self.assertEqual(event["row"]["extras"]["stream_kind"], "trade")
        self.assertFalse(event["row"]["extras"]["aggregated"])

    def test_futures_book_is_partial_snapshot(self):
        event = normalize_message(book(), StreamConfig(), 1700000000100)
        self.assertEqual(event["row"]["last_update_id"], "15")
        self.assertEqual(event["row"]["timestamp"], 1700000000000)
        self.assertEqual(event["row"]["extras"]["book_type"], "partial_snapshot")
        self.assertEqual(event["row"]["bids"], [["61000", "2"]])

    def test_spot_book_uses_receive_time_explicitly(self):
        payload = {"lastUpdateId": 333, "bids": [["10", "2"]] * 25, "asks": [["11", "3"]]}
        message = {"stream": "btcusdt@depth20@100ms", "data": payload}
        config = StreamConfig(pairs=("BTC/USDT",), market="spot")
        event = normalize_message(message, config, 1700000000100)
        self.assertEqual(event["row"]["timestamp"], 1700000000100)
        self.assertEqual(event["row"]["extras"]["timestamp_source"], "received")
        self.assertEqual(len(event["row"]["bids"]), 20)

    def test_invalid_market_data_is_rejected(self):
        for price in ("NaN", "Infinity", "-1", "bad"):
            message = trade()
            message["data"]["p"] = price
            with self.assertRaises(ValueError):
                normalize_message(message, StreamConfig(), 100)
        for timestamp in (-1, "1.5", True):
            message = trade()
            message["data"]["T"] = timestamp
            with self.assertRaises(ValueError):
                normalize_message(message, StreamConfig(), 100)
        message = book()
        del message["data"]["u"]
        with self.assertRaises(ValueError):
            normalize_message(message, StreamConfig(), 100)

    def test_cli_and_environment(self):
        with patch.dict("os.environ", {"QUANT_STREAM_ENABLED": "false", "QUANT_STREAM_PAIRS": "SOL/USDT,ETHUSDT",
                                        "QUANT_STREAM_DISK_WARNING_PCT": "20",
                                        "QUANT_STREAM_DISK_CRITICAL_PCT": "7",
                                        "QUANT_STREAM_DISK_WARNING_BYTES": "1000",
                                        "QUANT_STREAM_DISK_CRITICAL_BYTES": "100"}):
            config = parse_config([])
            self.assertFalse(config.enabled)
            self.assertEqual(config.pairs, ("SOL/USDT:USDT", "ETH/USDT:USDT"))
            self.assertEqual((config.disk_warning_pct, config.disk_critical_pct), (20, 7))
            self.assertEqual((config.disk_warning_bytes, config.disk_critical_bytes), (1000, 100))
            self.assertEqual(parse_config(["--pairs", "BTCUSDT", "--market", "spot"]).pairs, ("BTC/USDT",))

    def test_disk_threshold_validation(self):
        with self.assertRaises(ValueError):
            StreamConfig(disk_warning_pct=5, disk_critical_pct=5)
        with self.assertRaises(ValueError):
            StreamConfig(disk_warning_bytes=100, disk_critical_bytes=101)

    def test_disk_capacity_classifies_percent_and_byte_thresholds(self):
        config = StreamConfig(disk_warning_pct=20, disk_critical_pct=10,
                              disk_warning_bytes=300, disk_critical_bytes=200)
        usage = type("Usage", (), {"total": 1_000, "used": 850, "free": 150})()
        with patch("core.market.collection.market_stream.shutil.disk_usage", return_value=usage):
            result = _disk_capacity(Path("/tmp"), config)
        self.assertEqual(result["disk_alert_level"], "critical")
        self.assertEqual(result["disk_free_pct"], 15.0)
        self.assertIn("剩余 150 bytes", result["disk_alert_reason"])

    def test_disk_capacity_reports_unknown_when_check_fails(self):
        with patch("core.market.collection.market_stream.shutil.disk_usage", side_effect=OSError("不可用")):
            result = _disk_capacity(Path("/tmp"), StreamConfig())
        self.assertEqual(result["disk_alert_level"], "unknown")
        self.assertIsNone(result["disk_free_bytes"])


class SpoolTests(unittest.TestCase):
    def test_atomic_batch_can_be_reloaded_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = FileSpool(Path(directory))
            events = [normalize_message(trade(), StreamConfig(), 100)]
            path = spool.persist(events)
            restarted = FileSpool(Path(directory))
            self.assertEqual(restarted.load(restarted.pending()[0]), events)
            restarted.acknowledge(path)
            self.assertEqual(restarted.pending(), [])

    def test_orphan_temporary_file_is_never_silently_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = FileSpool(Path(directory))
            path = Path(directory) / "interrupted.tmp"
            path.write_text('{"version":1,"events":', encoding="utf-8")
            self.assertEqual(spool.pending(), [path])
            with self.assertRaises(json.JSONDecodeError):
                spool.load(path)
            self.assertTrue(path.exists())


class InstanceLockTests(unittest.TestCase):
    def test_other_process_is_rejected_then_lock_released(self):
        script = """
from pathlib import Path
import sys
from core.market.collection.market_stream import CollectorAlreadyRunning, CollectorInstanceLock
try:
    with CollectorInstanceLock(Path(sys.argv[1])):
        print('独占锁已获取')
except CollectorAlreadyRunning as exc:
    print(str(exc))
    raise SystemExit(2)
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".market_stream.lock"
            with CollectorInstanceLock(path):
                blocked = subprocess.run([sys.executable, "-c", script, str(path)],
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertIn("第二实例退出", blocked.stdout)
            allowed = subprocess.run([sys.executable, "-c", script, str(path)],
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertTrue(path.exists())

    def test_abrupt_process_exit_releases_operating_system_lock(self):
        script = """
from pathlib import Path
import os
import sys
from core.market.collection.market_stream import CollectorInstanceLock
with CollectorInstanceLock(Path(sys.argv[1])):
    os._exit(0)
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".market_stream.lock"
            finished = subprocess.run([sys.executable, "-c", script, str(path)], timeout=10)
            self.assertEqual(finished.returncode, 0)
            with CollectorInstanceLock(path):
                self.assertTrue(path.exists())


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = MemoryStore()
        self.config = StreamConfig(spool_dir=Path(self.temporary.name) / "spool", flush_interval=0.01,
                                   shutdown_timeout=0.03, status_interval=0.01)
        self.collector = MarketCollector(self.config, self.store)

    async def asyncTearDown(self):
        self.temporary.cleanup()

    async def test_connection_recovery_clears_only_recovered_error(self):
        status = self.collector.status
        status["connection_errors"] = {"trades": "成交断开", "orderbooks": "盘口断开"}
        self.collector.record_error("盘口断开")
        self.collector.connection_recovered("orderbooks")
        self.assertEqual(status["last_error"], "成交断开")
        self.assertEqual(status["state"], "reconnecting")
        self.collector.connection_recovered("trades")
        self.assertIsNone(status["last_error"])
        self.assertIsNone(status["last_error_at"])
        self.assertEqual(status["state"], "running")

    async def test_connection_recovery_preserves_other_errors(self):
        status = self.collector.status
        status["connection_errors"]["orderbooks"] = "盘口断开"
        status["state"] = "storage_error"
        self.collector.record_error("暂存层故障")
        self.collector.connection_recovered("orderbooks")
        self.assertEqual(status["last_error"], "暂存层故障")
        self.assertEqual(status["state"], "storage_error")

    async def test_database_failure_preserves_batch_and_replays_on_recovery(self):
        events = [normalize_message(trade(), self.config, 100)]
        await self.collector.persist_batch(events)
        self.store.fail = True
        self.assertFalse(await self.collector.flush_spool())
        self.assertEqual(len(self.collector.spool.pending()), 1)
        self.assertEqual(self.collector.status["database_failures"], 1)
        self.assertIn("写入失败，批次保留并退避重试", self.collector.status["last_error"])
        self.assertIsNotNone(self.collector.status["last_error_at"])
        self.store.fail = False
        self.collector._retry_at = 0
        self.assertTrue(await self.collector.flush_spool())
        self.assertEqual(len(self.store.ticks), 1)
        self.assertEqual(self.collector.spool.pending(), [])
        self.assertIsNone(self.collector.status["database_error"])
        self.assertIsNone(self.collector.status["last_error"])
        self.assertIsNone(self.collector.status["last_error_at"])

    async def test_deterministic_write_failure_is_dead_lettered_after_threshold(self):
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        with patch.object(self.collector, "_write", side_effect=ValueError("契约字段错误")):
            for _ in range(4):
                self.collector._retry_at = 0
                self.assertFalse(await self.collector.flush_spool())
                self.assertTrue(self.collector.spool.pending())
            self.collector._retry_at = 0
            self.assertTrue(await self.collector.flush_spool())
        self.assertEqual(self.collector.spool.pending(), [])
        dead_letters = self.collector.spool.dead_letters()
        self.assertEqual(len(dead_letters), 1)
        self.assertEqual(dead_letters[0]["reason"], "deterministic_write_failure")
        self.assertEqual(dead_letters[0]["attempts"], 5)
        self.assertEqual(self.collector.status["dead_letter_batches"], 1)
        self.assertTrue(self.collector.status["data_gap_possible"])

    async def test_transient_write_failures_retry_then_dead_letter_at_threshold(self):
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        with patch.object(self.collector, "_write", side_effect=ConnectionError("数据库暂不可用")):
            for attempt in range(4):
                self.collector._retry_at = 0
                self.assertFalse(await self.collector.flush_spool())
                self.assertTrue(self.collector.spool.pending())
            self.collector._retry_at = 0
            self.assertFalse(await self.collector.flush_spool())
            self.assertTrue(self.collector.stop.is_set())
            self.assertTrue(self.collector.spool.pending())
        self.assertEqual(self.collector.spool.dead_letters(), [])

    async def test_database_recovery_preserves_later_unrelated_error(self):
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        self.store.fail = True
        self.assertFalse(await self.collector.flush_spool())
        with patch("core.market.collection.market_stream.time.time", return_value=200):
            self.collector.record_error("非法行情消息已拒绝：时间戳无效")
        error_at = self.collector.status["last_error_at"]

        self.store.fail = False
        self.collector._retry_at = 0
        self.assertTrue(await self.collector.flush_spool())

        self.assertIsNone(self.collector.status["database_error"])
        self.assertEqual(self.collector.status["last_error"], "非法行情消息已拒绝：时间戳无效")
        self.assertEqual(self.collector.status["last_error_at"], error_at)
        self.assertEqual(len(self.store.ticks), 1)
        self.assertEqual(self.collector.spool.pending(), [])

    async def test_database_recovery_restores_active_connection_error(self):
        self.collector.status["connection_errors"] = {
            "trades": "成交断开", "orderbooks": "盘口断开",
        }
        self.collector.record_error("盘口断开")
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        self.store.fail = True
        self.assertFalse(await self.collector.flush_spool())

        self.store.fail = False
        self.collector._retry_at = 0
        self.assertTrue(await self.collector.flush_spool())

        self.assertIsNone(self.collector.status["database_error"])
        self.assertEqual(self.collector.status["last_error"], "盘口断开")
        self.assertIsNotNone(self.collector.status["last_error_at"])
        self.assertEqual(self.collector.status["connection_errors"], {
            "trades": "成交断开", "orderbooks": "盘口断开",
        })

    async def test_partial_database_commit_is_idempotent_on_replay(self):
        events = [normalize_message(trade(), self.config, 100), normalize_message(book(), self.config, 100)]
        await self.collector.persist_batch(events)
        self.store.fail_book_once = True
        self.assertFalse(await self.collector.flush_spool())
        self.assertEqual(len(self.store.ticks), 1)
        self.collector._retry_at = 0
        self.assertTrue(await self.collector.flush_spool())
        self.assertEqual((len(self.store.ticks), len(self.store.books)), (1, 1))

    async def test_replay_keeps_original_market_when_cli_changes(self):
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        restarted = MarketCollector(replace(self.config, market="spot", pairs=("BTC/USDT",)), self.store)
        await restarted.flush_spool()
        self.assertIn(("binance", "futures", "BTC/USDT:USDT", "42"), self.store.ticks)

    async def test_queue_overflow_persists_without_dropping(self):
        collector = MarketCollector(replace(self.config, queue_size=1), self.store)
        await collector.receive(trade(1))
        await collector.receive(trade(2))
        self.assertEqual(collector.queue.qsize(), 1)
        self.assertEqual(len(collector.spool.pending()), 1)
        self.assertEqual(collector.status["overflow_spooled"], 1)
        self.assertEqual(collector.status["dropped"], 0)

    async def test_queue_overflow_disk_error_is_visible_and_stops_collection(self):
        collector = MarketCollector(replace(self.config, queue_size=1), self.store)
        await collector.receive(trade(1))
        with patch.object(collector.spool, "persist", side_effect=OSError("磁盘已满")):
            with self.assertRaises(OSError):
                await collector.receive(trade(2))
        self.assertTrue(collector.stop.is_set())
        self.assertEqual(collector.status["state"], "storage_error")
        self.assertEqual(collector.status["dropped"], 1)

    async def test_invalid_message_drop_is_explicit(self):
        message = trade()
        message["data"]["p"] = "NaN"
        await self.collector.receive(message)
        self.assertEqual(self.collector.status["invalid_messages"], 1)
        self.assertEqual(self.collector.status["dropped"], 1)

    async def test_shutdown_flushes_batched_memory_queue(self):
        for trade_id in range(5):
            await self.collector.receive(trade(trade_id))
        self.collector.stop.set()
        await self.collector.writer()
        self.assertEqual(len(self.store.ticks), 5)
        self.assertEqual(self.store.tick_batch_sizes, [5])
        self.assertEqual(self.collector.spool.pending(), [])

    async def test_shutdown_with_unavailable_database_keeps_recoverable_spool(self):
        self.store.fail = True
        await self.collector.receive(trade())
        self.collector.stop.set()
        await self.collector.writer()
        self.assertEqual(len(self.collector.spool.pending()), 1)
        self.assertEqual(self.collector.queue.qsize(), 0)
        self.assertEqual(self.collector.status["dropped"], 0)

    async def test_writer_acknowledges_queue_items_when_persistence_fails(self):
        await self.collector.receive(trade())
        self.collector.stop.set()
        with patch.object(self.collector, "persist_batch", side_effect=[OSError("磁盘已满"), ValueError("重试失败")]):
            with self.assertRaisesRegex(OSError, "磁盘已满"):
                await self.collector.writer()
        await asyncio.wait_for(self.collector.queue.join(), timeout=1)
        self.assertEqual(self.collector.queue.qsize(), 0)
        self.assertEqual(self.collector.status["dropped"], 1)

    async def test_writer_final_retry_preserves_batch_and_drained_queue(self):
        collector = MarketCollector(replace(self.config, batch_size=1), self.store)
        await collector.receive(trade(1))
        await collector.receive(trade(2))
        collector.stop.set()
        persist = collector.spool.persist
        calls = 0

        def fail_first(events):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("磁盘暂时不可用")
            return persist(events)

        with patch.object(collector.spool, "persist", side_effect=fail_first):
            with self.assertRaisesRegex(OSError, "磁盘暂时不可用"):
                await collector.writer()
        await asyncio.wait_for(collector.queue.join(), timeout=1)
        events = collector.spool.load(collector.spool.pending()[0])
        self.assertEqual([event["row"]["trade_id"] for event in events], ["1", "2"])
        self.assertEqual(collector.status["dropped"], 0)
        self.assertTrue(collector.stop.is_set())
        self.assertEqual(collector.status["state"], "storage_error")

    async def test_status_remains_readable_without_database(self):
        self.store.fail = True
        await self.collector.receive(trade())
        usage = type("Usage", (), {"total": 1_000, "used": 700, "free": 300})()
        with patch("core.market.collection.market_stream.shutil.disk_usage", return_value=usage):
            await self.collector.publish_status()
        payload = json.loads((self.config.spool_dir.parent / "market_stream_status.json").read_text())
        self.assertEqual(payload["queue_length"], 1)
        self.assertEqual(payload["trade_type"], "aggregated")
        self.assertEqual(payload["book_type"], "partial_snapshot")
        self.assertEqual(payload["disk_free_bytes"], 300)
        self.assertEqual(payload["disk_alert_level"], "ok")

    async def test_corrupt_tmp_is_preserved_and_next_batch_is_replayed(self):
        damaged = self.config.spool_dir / "0000-interrupted.tmp"
        original = b'{"version":1,"events":['
        damaged.write_bytes(original)
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        self.assertTrue(await self.collector.flush_spool())
        quarantined = self.collector.spool.corrupt_files()
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_bytes(), original)
        self.assertFalse(damaged.exists())
        self.assertTrue(await self.collector.flush_spool())
        self.assertEqual(len(self.store.ticks), 1)
        self.assertFalse(self.collector.stop.is_set())
        snapshot = self.store.documents["market_stream_status.json"]
        self.assertEqual(snapshot["corrupt_batches"], 1)
        self.assertTrue(snapshot["data_gap_possible"])
        self.assertIn(".corrupt", snapshot["storage_warning"])
        sidecar = json.loads((self.config.spool_dir.parent / "market_stream_status.json").read_text())
        self.assertEqual(sidecar["corrupt_files"], [quarantined[0].name])

    async def test_complete_orphan_tmp_can_be_replayed(self):
        await self.collector.persist_batch([normalize_message(trade(), self.config, 100)])
        path = self.collector.spool.pending()[0]
        path.rename(path.with_suffix(".tmp"))
        self.assertTrue(await self.collector.flush_spool())
        self.assertEqual(len(self.store.ticks), 1)
        self.assertEqual(self.collector.spool.pending(), [])
        self.assertEqual(self.collector.spool.corrupt_files(), [])

    async def test_corrupt_warning_survives_collector_restart(self):
        damaged = self.config.spool_dir / "0000-invalid.json"
        damaged.write_text("[]", encoding="utf-8")
        await self.collector.flush_spool()
        restarted = MarketCollector(self.config, self.store)
        await restarted.publish_status()
        snapshot = self.store.documents["market_stream_status.json"]
        self.assertEqual(snapshot["corrupt_batches"], 1)
        self.assertTrue(snapshot["storage_warning"])

    async def test_second_collector_exits_before_network_or_status_work(self):
        with CollectorInstanceLock(self.config.spool_dir.parent / ".market_stream.lock"):
            with self.assertRaises(CollectorAlreadyRunning):
                await self.collector.run()
        self.assertEqual(self.store.documents, {})
        self.assertFalse((self.config.spool_dir.parent / "market_stream_status.json").exists())


if __name__ == "__main__":
    unittest.main()
