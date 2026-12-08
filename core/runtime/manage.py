#!/usr/bin/env python3
"""量化终端运维实现模块

根目录 run.py 是统一运维入口，命令解析和调度由本模块实现。
用法：
  uv run python run.py <子命令>
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import getpass
import ipaddress
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import secrets
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
import uuid

from core.runtime.runtime_config import load_environment
from core.runtime.gate_registry import GateRegistry
import core.runtime.local_service_ports as local_service_ports
import core.runtime.service_supervision as service_supervision
from core.runtime.service_logs import start_sink

ROOT = Path(__file__).resolve().parents[2]
SERVICE_ENTRYPOINTS = Path("core/runtime/entrypoints")
SUPERVISED_SERVICES = ("api", "webserver", "auth", "web", "sync", "market",
                       "market-trx", "market-spot", "market-live", "integrity", "spot-basis")


def run_lifecycle(action: str, selected: list[Service], root: Path = ROOT) -> int:
    return service_supervision.run_lifecycle(
        sys.modules[__name__], action, selected, root, prepare_web=prepare_frontend,
    )


def service_snapshot(root: Path = ROOT, selected: list[Service] | None = None) -> list[dict]:
    return service_supervision.service_snapshot(sys.modules[__name__], root, selected)


def supervise_once(selected: list[Service], root: Path = ROOT) -> list[dict]:
    return service_supervision.supervise_once(sys.modules[__name__], selected, root)


def write_supervisor_log(root: Path, message: str, *, max_bytes: int = 10_485_760,
                         backups: int = 5) -> None:
    service_supervision.write_supervisor_log(root, message, max_bytes=max_bytes, backups=backups)


def positive_interval(value: str) -> float:
    result = float(value)
    if result <= 0 or not math.isfinite(result):
        raise argparse.ArgumentTypeError("interval must be a positive finite number")
    return result


def gate_enabled(root: Path, key: str) -> bool:
    """Read a registered gate without caching child-process state."""
    return GateRegistry(root).is_enabled(key)

# The breadth universe is intentionally duplicated here as an operational
# allowlist.  It must stay aligned with strategy_data.BREADTH_PAIRS; changing
# membership is a research identity change and requires review.
BREADTH_FUTURES_PAIRS = (
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT",
    "SUI/USDT", "AVAX/USDT", "LTC/USDT", "XRP/USDT",
    "LINK/USDT", "TRX/USDT", "AAVE/USDT", "DOGE/USDT",
    "ADA/USDT", "SAND/USDT", "FIL/USDT", "ZEC/USDT",
    "NEAR/USDT", "APT/USDT", "DOT/USDT", "UNI/USDT",
)
BREADTH_SIDECAR_PAIRS = tuple(
    pair for pair in BREADTH_FUTURES_PAIRS
    if pair not in {"BTC/USDT", "ETH/USDT", "TRX/USDT"}
)


@dataclass(frozen=True)
class Service:
    name: str
    label: str
    command: tuple[str, ...]
    cwd: Path
    script: Path | None = None
    mode: str | None = None
    port: int | None = None
    health_path: str = "/"
    stream_spool_dir: Path | None = None
    stream_pairs: tuple[str, ...] | None = None
    stream_status_document: str | None = None
    stream_market: str | None = None
    stream_kline_intervals: tuple[str, ...] | None = None
    enable_env: str | None = None
    legacy_script: Path | None = None


def services(root: Path = ROOT) -> dict[str, Service]:
    """只登记前后端与入库服务，禁止把模型守护加入生命周期操作。"""
    bot = root / "bot"
    entrypoints = root / SERVICE_ENTRYPOINTS
    legacy_python = bot / ".venv/bin/python"
    trading_python = str(legacy_python) if legacy_python.exists() else sys.executable
    python = sys.executable
    integrity_timeframes = tuple(value.strip() for value in
                                 os.getenv("QUANT_INTEGRITY_TIMEFRAMES", "5m,15m,1h,1d").split(",")
                                 if value.strip()) or ("5m",)
    integrity_pairs = tuple(value.strip() for value in os.getenv(
        "QUANT_INTEGRITY_PAIRS", ",".join(BREADTH_FUTURES_PAIRS)).split(",")
        if value.strip()) or BREADTH_FUTURES_PAIRS
    breadth_pairs = ",".join(BREADTH_SIDECAR_PAIRS)
    native_futures_intervals = ("1m", "5m", "15m", "1h", "1d")
    native_futures_interval_arg = ",".join(native_futures_intervals)
    strategy_lab_command = [python, "-u", str(entrypoints / "strategy_lab_service.py")]
    if gate_enabled(root, "strategy.paired_execution_enabled"):
        strategy_lab_command.append("--fnew-paired-execution")
    research_id = os.getenv("QUANT_STRATEGY_LAB_RESEARCH_ID", "").strip()
    account_scope = os.getenv("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", "").strip()
    if research_id and account_scope:
        strategy_lab_command.extend(("--research-id", research_id,
                                      "--account-scope", account_scope))
    spot_basis_dir = root / "database/runtime/spot_basis"
    spot_basis_cmd = [python, "-u", str(root / "tools/backfill_spot_basis_history.py"),
                      "--apply", "--watch", "--output", str(spot_basis_dir),
                      "--status-document-key", "spot_basis_status.json"]
    if spot_basis_dir.is_dir():
        spot_basis_cmd.append("--resume")
    specs = [
        Service("api", "交易 API", (trading_python, "-m", "freqtrade", "trade", "--config",
                "user_data/config_trend_live.json", "--config", "config_api_access_log.json",
                "--strategy", "TrendFollowing"), bot,
                mode="trade", port=8889, health_path="/api/v1/ping"),
        Service("webserver", "回测 API", (trading_python, "-m", "freqtrade", "webserver",
                "--config", "user_data/config_trend_webserver.json"), bot,
                mode="webserver", port=8891, health_path="/api/v1/ping"),
        Service("auth", "认证代理", (python, "-u", str(entrypoints / "auth_service.py"), "--port",
                "8890"), root, entrypoints / "auth_service.py", port=8890, health_path="/auth/health"),
        Service("web", "前端", (python, "-u", str(entrypoints / "serve_web.py"), "--port", "8888"),
                root, entrypoints / "serve_web.py", port=8888),
        Service("sync", "文件同步入库", (python, "-u", str(entrypoints / "data_sync.py"), "--daemon"),
                root, entrypoints / "data_sync.py"),
        Service("market", "逐笔与盘口采集", (python, "-u", str(entrypoints / "market_stream.py"),
                "--kline-intervals", native_futures_interval_arg),
                root, entrypoints / "market_stream.py",
                stream_spool_dir=Path(os.getenv("QUANT_STREAM_SPOOL_DIR",
                                               str(root / "database/runtime/market_spool"))),
                stream_status_document="market_stream_status.json",
                stream_market="futures", stream_kline_intervals=native_futures_intervals),
        Service("market-trx", "TRX 逐笔与盘口采集", (python, "-u", str(entrypoints / "market_stream.py"),
                "--market", "futures", "--pairs", "TRX/USDT", "--kline-intervals",
                native_futures_interval_arg, "--spool-dir",
                str(root / "database/runtime/trx/market_spool"),
                "--status-document-key", "market_stream_trx_status.json"),
                root, entrypoints / "market_stream.py",
                stream_spool_dir=root / "database/runtime/trx/market_spool",
                stream_pairs=("TRXUSDT",), stream_status_document="market_stream_trx_status.json",
                stream_market="futures", stream_kline_intervals=native_futures_intervals),
        Service("market-spot", "现货逐笔、盘口与 K 线采集",
                (python, "-u", str(entrypoints / "market_stream.py"), "--market", "spot",
                 "--pairs", "BTC/USDT,ETH/USDT,TRX/USDT", "--kline-intervals", "1m,5m",
                 "--spool-dir", str(root / "database/runtime/spot/market_spool"),
                 "--status-document-key", "market_stream_spot_status.json"),
                root, entrypoints / "market_stream.py",
                stream_spool_dir=root / "database/runtime/spot/market_spool",
                stream_pairs=("BTCUSDT", "ETHUSDT", "TRXUSDT"),
                stream_status_document="market_stream_spot_status.json", stream_market="spot",
                stream_kline_intervals=("1m", "5m")),
        # Breadth strategies need a continuous lower-timeframe source.  Keep
        # this sidecar opt-in because it increases the number of public
        # streams; higher periods are derived from fresh 5m rows downstream.
        Service("market-breadth", "白名单合约 K 线与市场采集",
                (python, "-u", str(entrypoints / "market_stream.py"), "--market", "futures",
                 "--pairs", breadth_pairs, "--kline-intervals", "1m,5m",
                 "--spool-dir", str(root / "database/runtime/breadth/market_spool"),
                 "--status-document-key", "market_stream_breadth_status.json"),
                root, entrypoints / "market_stream.py",
                stream_spool_dir=root / "database/runtime/breadth/market_spool",
                stream_pairs=tuple(pair.replace("/", "") for pair in BREADTH_SIDECAR_PAIRS),
                stream_status_document="market_stream_breadth_status.json",
                stream_market="futures", stream_kline_intervals=("1m", "5m"),
                enable_env="QUANT_BREADTH_STREAM_ENABLED"),
        Service("market-live", "实时 K 线推送", (python, "-u", str(entrypoints / "market_live.py"),
                "--port", os.getenv("QUANT_LIVE_PORT", "8892")), root,
                entrypoints / "market_live.py", port=int(os.getenv("QUANT_LIVE_PORT", "8892")),
                health_path="/health"),
        Service("strategy-lab", "十策略独立模拟", tuple(strategy_lab_command),
                # The Fnew paired execution policy
                # (atomic-pair-equal-notional-ohlc-v1) is implemented in
                # strategy_simulation.py and covered by the dedicated pair
                # execution suite, so s32/s36 may create their first accounts
                # enabled.  Accounts created while blocked carry a distinct
                # execution identity and can never be upgraded in place.
                root, entrypoints / "strategy_lab_service.py"),
        # s33_basis_momentum_1h trades the perpetual leg but reads a genuine
        # spot market, and it fails closed when spot is stale.  This collector
        # verifies exchange-final spot facts and then sustains only the recent
        # closed 1h tail; it writes its own status document and never touches
        # another collector or any strategy/account state.
        Service("spot-basis", "现货基差前向喂数",
                tuple(spot_basis_cmd),
                root, root / "tools/backfill_spot_basis_history.py"),
        # 用户要求「不能漏数据」：缺口必须由常驻进程主动发现，而不是等人手工跑。
        # 只读审计，不写 K 线；状态文档供运维与前端读取。
        Service("integrity", "K线完整性自检",
                (python, "-u", str(root / "tools/check_candle_integrity.py"),
                 "--watch", "--interval", os.getenv("QUANT_INTEGRITY_INTERVAL", "300"),
                 *(argument for pair in integrity_pairs
                   for argument in ("--pair", f"{pair}:USDT" if ":" not in pair else pair)),
                 *(argument for timeframe in integrity_timeframes
                   for argument in ("--timeframe", timeframe)),
                 "--max-age-bars", os.getenv("QUANT_INTEGRITY_MAX_AGE_BARS", "3"),
                 "--no-formula-check",
                 "--output", str(root / "database/runtime/candle_integrity_report.json"),
                 "--status-document",
                 str(root / "database/runtime/candle_integrity_status.json")),
                root, root / "tools/check_candle_integrity.py"),
    ]
    return {
        spec.name: replace(spec, legacy_script=root / spec.script.name)
        if spec.script is not None and spec.script.parent == entrypoints else spec
        for spec in specs
    }


def process_cwd(pid: int) -> Path | None:
    """先使用 Linux procfs，macOS 则通过 lsof 读取进程实际工作目录。"""
    try:
        return Path(f"/proc/{pid}/cwd").resolve(strict=True)
    except OSError:
        pass
    try:
        result = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                                capture_output=True, text=True, check=False, timeout=5)
        for line in result.stdout.splitlines():
            if line.startswith("n"):
                return Path(line[1:]).resolve()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def matches_process(spec: Service, command: str, cwd: Path | None, *, allow_legacy=True) -> bool:
    """命令和目录同时核验，避免误杀其他项目或相同端口上的服务。"""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens or cwd is None or cwd.resolve() != spec.cwd.resolve():
        return False
    executable = Path(tokens[0]).name.lower()
    if not executable.startswith("python") and executable != "freqtrade":
        return False
    if spec.script:
        # 脚本必须是解释器直接执行的入口，不能只出现在 shell/测试参数中。
        remaining = tokens[1:]
        while remaining and remaining[0] in {"-u", "-B", "-s", "-E"}:
            remaining = remaining[1:]
        if not remaining or remaining[0].startswith("-"):
            return False
        script = Path(remaining[0])
        script = script if script.is_absolute() else cwd / script
        actual_script = script.resolve()
        if actual_script != spec.script.resolve():
            # 仅兼容本工作区的旧根入口，防止重复启动或误管其他检出。
            if not (allow_legacy and spec.legacy_script is not None
                    and actual_script == spec.legacy_script.resolve()):
                return False
        if spec.stream_spool_dir is not None:
            return matches_stream_arguments(spec, remaining[1:], cwd, allow_legacy=allow_legacy)
        if spec.name == "strategy-lab":
            # A strategy-lab process is valid only when its complete managed
            # argument vector matches, including execution-mode switches.
            try:
                command_script_index = spec.command.index(str(spec.script))
                expected_args = list(spec.command[command_script_index + 1:])
            except ValueError:
                return False
            arguments = remaining[1:]
            if "--research-id" not in expected_args or "--account-scope" not in expected_args:
                # Without a configured risk-gate identity there is no valid
                # current strategy-lab process; any matching script is legacy.
                return allow_legacy
            if arguments != expected_args:
                return allow_legacy
        return True
    args = _freqtrade_arguments(tokens, spec.mode)
    return args is not None and _matches_freqtrade_identity(spec, args, cwd, allow_legacy=allow_legacy)


def _freqtrade_arguments(tokens: list[str], mode: str | None) -> list[str] | None:
    """识别直接执行的 Freqtrade 命令及其模式，兼容 Python 模块和旧 console script。"""
    if not tokens:
        return None
    executable = Path(tokens[0]).name.lower()
    entry = tokens[1:]
    if executable.startswith("python") and entry[:2] == ["-m", "freqtrade"]:
        entry = entry[2:]
    elif executable.startswith("python") and entry and Path(entry[0]).name == "freqtrade":
        entry = entry[1:]
    elif executable != "freqtrade":
        return None
    return entry[1:] if entry and entry[0] == mode else None


def _freqtrade_identity(args: list[str], cwd: Path) -> tuple[list[Path], str | None, bool]:
    """从托管参数提取有序配置、策略和模拟盘标记；拒绝额外覆盖。"""
    configs = []
    strategy = None
    dry_run = False
    arguments = iter(args)
    for arg in arguments:
        option, equals, value = arg.partition("=")
        if arg == "--dry-run" and not dry_run:
            dry_run = True
            continue
        if option in {"--config", "-c", "--strategy", "-s"}:
            value = value if equals else next(arguments, "")
        elif arg.startswith(("-c", "-s")) and len(arg) > 2:
            option, value = arg[:2], arg[2:]
        else:
            raise ValueError("unexpected Freqtrade argument")
        if not value or value.startswith("-"):
            raise ValueError("invalid Freqtrade argument")
        if option in {"--config", "-c"}:
            configs.append((cwd / value).resolve())
        elif strategy is None:
            strategy = value
        else:
            raise ValueError("duplicate Freqtrade strategy")
    if not configs:
        raise ValueError("missing Freqtrade configuration")
    return configs, strategy, dry_run


def _matches_freqtrade_identity(spec: Service, args: list[str], cwd: Path, *, allow_legacy: bool) -> bool:
    try:
        mode_index = spec.command.index(spec.mode)
        expected, expected_strategy, pinned = _freqtrade_identity(list(spec.command[mode_index + 1:]), spec.cwd)
        actual, actual_strategy, dry_run = _freqtrade_identity(args, cwd)
        if allow_legacy:
            # 同一工作区的旧命令可能仅指定主配置，或没有显式模拟盘标记。
            # 仅用于定位旧进程，不接受未知配置、调序或其他策略。
            return actual in (expected, expected[:1]) and actual_strategy in (None, expected_strategy)
        if actual != expected or actual_strategy != expected_strategy:
            return False
        if spec.name == "api" and not pinned:
            # 监督器和端口探测拿到原始服务描述，按当前配置推导同一标记。
            pinned = not _service_requests_real_orders(spec)
        return dry_run == pinned
    except (OSError, RuntimeError, ValueError):
        return False


def matches_stream_arguments(spec: Service, arguments: list[str], cwd: Path, *, allow_legacy=True) -> bool:
    """同一采集脚本按 spool 区分实例，侧车还需匹配独立市场、状态与币池。"""
    names = {"--spool-dir", "--pairs", "--market", "--status-document-key", "--kline-intervals"}
    options: dict[str, str] = {}
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        name, separator, value = argument.partition("=")
        if name in names:
            if name in options:
                return False
            if not separator:
                index += 1
                if index >= len(arguments) or arguments[index].startswith("--"):
                    return False
                value = arguments[index]
            if not value:
                return False
            options[name] = value
        index += 1
    spool = options.get("--spool-dir")
    if spool is not None:
        actual = Path(spool)
        actual = actual if actual.is_absolute() else cwd / actual
        expected = spec.stream_spool_dir
        assert expected is not None
        expected = expected if expected.is_absolute() else cwd / expected
        if actual.resolve() != expected.resolve():
            return False
    elif spec.stream_pairs is not None:
        # The legacy primary collector has no CLI spool argument; never claim it
        # as the isolated sidecar merely because both run market_stream.py.
        return False
    document = options.get("--status-document-key")
    if document is not None and document != spec.stream_status_document:
        return False
    if spec.stream_pairs is not None:
        pairs = options.get("--pairs")
        if pairs is None or document != spec.stream_status_document:
            return False
        actual_pairs = {pair.strip().upper().split(":", 1)[0].replace("/", "")
                        for pair in pairs.split(",") if pair.strip()}
        if actual_pairs != set(spec.stream_pairs):
            return False
        if options.get("--market", "futures") != (spec.stream_market or "futures"):
            return False
        if spec.stream_kline_intervals is not None:
            intervals = options.get("--kline-intervals")
            # Both existing primary and TRX processes may predate the
            # explicit interval identity. Accept them once so restart can
            # find and replace them; newly launched commands carry the flag.
            if intervals is None:
                return allow_legacy
            actual_intervals = tuple(dict.fromkeys(
                interval.strip() for interval in intervals.split(",") if interval.strip()
            ))
            if set(actual_intervals) != set(spec.stream_kline_intervals):
                return False
        return True
    if spec.stream_market is not None and options.get("--market", "futures") != spec.stream_market:
        return False
    if spec.stream_kline_intervals is not None:
        intervals = options.get("--kline-intervals")
        if intervals is None:
            return allow_legacy and spec.stream_pairs is None
        actual_intervals = tuple(dict.fromkeys(
            interval.strip() for interval in intervals.split(",") if interval.strip()
        ))
        if set(actual_intervals) != set(spec.stream_kline_intervals):
            return False
    return True


def process_commands() -> dict[int, str]:
    result = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                            text=True, check=True, timeout=10)
    found = {}
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            found[int(parts[0])] = parts[1]
    return found


def find_processes(spec: Service, commands: dict[int, str] | None = None, *, allow_legacy=True) -> list[int]:
    found = []
    for pid, command in (commands if commands is not None else process_commands()).items():
        # 先筛选命令再调用 lsof，避免每次扫描全机所有进程。
        marker = spec.script.name if spec.script else "freqtrade"
        if pid != os.getpid() and marker in command:
            if matches_process(spec, command, process_cwd(pid), allow_legacy=allow_legacy):
                found.append(pid)
    return sorted(found)


def port_busy(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _existing_owned_port(root: Path, pids: list[int]) -> int | None:
    if len(pids) != 1:
        return None
    registered = local_service_ports.registered_ports(root)
    bindings = local_service_ports.listeners()
    pid = pids[0]
    candidates = [port for port in bindings.get(pid, {}) if port in registered
                  and local_service_ports.port_owned_by(bindings, port, pid)]
    if len(candidates) != 1:
        return None
    return candidates[0]


def resolved_service(spec: Service, root: Path, pids: list[int]) -> Service:
    if spec.port is None or not local_service_ports.managed_ports_required():
        return spec
    port = None
    try:
        entry = local_service_ports.read_ports(root).get(spec.name)
        if entry is None:
            port = _existing_owned_port(root, pids)
        elif entry.get("pid") in pids:
            port = local_service_ports.active_port(root, spec.name)
    except (OSError, RuntimeError):
        pass
    return replace(spec, port=port)


def refresh_running_port(spec: Service, root: Path, pids: list[int]) -> Service:
    if spec.port is None or not local_service_ports.managed_ports_required():
        return spec
    try:
        active = local_service_ports.active_port(root, spec.name)
        entry = local_service_ports.read_ports(root).get(spec.name)
        if active is not None and entry and entry.get("pid") in pids:
            return replace(spec, port=active)
        port = _existing_owned_port(root, pids)
        if port is not None:
            local_service_ports.record_port(root, spec.name, port, pids[0])
        return replace(spec, port=port)
    except (OSError, RuntimeError):
        return replace(spec, port=None)


def _adopt_dependencies(spec: Service, root: Path) -> None:
    names = {
        "web": ("auth",), "auth": ("api", "webserver", "web", "market-live"),
        "market-live": ("web",),
    }.get(spec.name, ())
    if not names:
        return
    registered = services(root)
    commands = process_commands()
    for name in names:
        upstream = registered[name]
        pids = find_processes(upstream, commands, allow_legacy=False)
        if pids:
            refresh_running_port(upstream, root, pids)


def health(spec: Service) -> str:
    if spec.port is None:
        return "无 HTTP 端口"
    try:
        with urlopen(f"http://127.0.0.1:{spec.port}{spec.health_path}", timeout=2) as response:
            return f"HTTP {response.status}"
    except HTTPError as exc:
        return f"HTTP {exc.code}"
    except (URLError, TimeoutError, OSError):
        return "未就绪"


def pid_file(root: Path, spec: Service) -> Path:
    return root / "logs" / f"manage-{spec.name}.pid"


def _trade_config_paths(command: tuple[str, ...]) -> list[str]:
    """读取 Freqtrade 支持的配置参数形式，不接受从标准输入取配置。"""
    paths = []
    arguments = iter(command)
    for arg in arguments:
        if arg in {"-c", "--config"}:
            paths.append(next(arguments, ""))
        elif arg.startswith("--config="):
            paths.append(arg.partition("=")[2])
        elif arg.startswith("-c") and not arg.startswith("--"):
            paths.append(arg[2:])
    if not paths or any(not path or path.startswith("-") for path in paths):
        raise ValueError("invalid trade config arguments")
    return paths


def _find_trade_config_conflicts(spec: Service) -> list[int]:
    """同一工作区和主配置已有交易进程时，阻止另启实例，不认领其生命周期。"""
    expected = (spec.cwd / _trade_config_paths(spec.command)[0]).resolve()
    conflicts = []
    for pid, command in process_commands().items():
        if pid == os.getpid() or "freqtrade" not in command:
            continue
        try:
            arguments = _freqtrade_arguments(shlex.split(command), "trade")
            if arguments is None or (spec.cwd / _trade_config_paths(tuple(arguments))[0]).resolve() != expected:
                continue
            cwd = process_cwd(pid)
            if cwd is not None and cwd.resolve() == spec.cwd.resolve():
                conflicts.append(pid)
        except (OSError, RuntimeError, ValueError):
            # 只拦截能够确认配置路径和工作区的进程，避免误管其他实例。
            continue
    return sorted(conflicts)


def _trade_config_mode(paths: list[str], base: Path, *, depth: int, budget: list[int]) -> bool | None:
    """仅解析交易配置中会影响 dry_run 的值，遵循 Freqtrade 2026.9 覆盖顺序。"""
    if depth > 5:
        raise ValueError("trade config nesting limit")
    if not paths:
        # Freqtrade 对空配置列表使用 MINIMAL_CONFIG，其中 dry_run 为 true。
        return True
    mode = None
    for filename in paths:
        budget[0] -= 1
        config = base / filename
        if budget[0] < 0 or filename == "-" or not config.is_file():
            raise ValueError("invalid trade config file")
        with config.open("rb") as reader:
            content = reader.read(2 * 1024 * 1024 + 1)
        if len(content) > 2 * 1024 * 1024:
            raise ValueError("trade config size limit")
        payload = json.loads(content)
        if not isinstance(payload, dict):
            raise ValueError("invalid trade config content")
        if "add_config_files" in payload:
            included = payload["add_config_files"]
            if not isinstance(included, list) or not all(isinstance(name, str) and name for name in included):
                raise ValueError("invalid trade config includes")
            inherited = _trade_config_mode(included, config.resolve().parent, depth=depth + 1, budget=budget)
            if inherited is not None:
                mode = inherited
        # 包含文件是默认值，父文件覆盖它；多个 --config 则由后者覆盖前者。
        if "dry_run" in payload:
            mode = payload["dry_run"]
            if not isinstance(mode, bool):
                raise ValueError("non-boolean trade mode")
    return mode


def _service_requests_real_orders(spec: Service) -> bool:
    """判定最终交易模式；配置不明确时在任何进程操作前拒绝启动。"""
    if spec.name != "api":
        return False
    try:
        mode = _trade_config_mode(_trade_config_paths(spec.command), spec.cwd, depth=0, budget=[64])
        for key, value in sorted(os.environ.items()):
            if not key.startswith("FREQTRADE__"):
                continue
            parts = key.replace("FREQTRADE__", "").lower().split("__")
            if parts[0] != "dry_run":
                continue
            if len(parts) != 1 or value.lower() not in {"t", "true", "f", "false"}:
                raise ValueError("invalid trade mode environment override")
            mode = value.lower() in {"t", "true"}
        if "--dry-run" in spec.command:
            mode = True
        if mode is None:
            raise ValueError("missing explicit trade mode")
    except (OSError, ValueError, RecursionError, RuntimeError):
        # JSON、路径与环境变量内容可能包含凭据，只输出固定诊断。
        raise RuntimeError("无法确认 Freqtrade 的 dry_run 模式，请检查交易配置和覆盖项") from None
    return not mode


def start_service(spec: Service, root: Path = ROOT) -> bool:
    if spec.name == "api":
        requests_live = _service_requests_real_orders(spec)
        if requests_live and not gate_enabled(root, "execution.real_orders"):
            raise RuntimeError("真实下单门禁已关闭，拒绝启动非 dry-run 交易服务")
        if not requests_live and "--dry-run" not in spec.command:
            # Freqtrade 重新加载配置时也保留显式模拟盘参数，防止启动后切换实盘。
            spec = replace(spec, command=(*spec.command, "--dry-run"))
    existing = find_processes(spec, allow_legacy=False)
    if existing:
        resolved = refresh_running_port(spec, root, existing)
        state = "监听未验证" if spec.port is not None and resolved.port is None else health(resolved)
        print(f"{spec.label}：复用 PID {','.join(map(str, existing))}，{state}")
        return True
    legacy = find_processes(spec, allow_legacy=True)
    if legacy:
        raise RuntimeError(f"{spec.label}：发现旧配置进程 PID {','.join(map(str, legacy))}，请先执行 restart 以加载当前服务配置")
    if spec.name == "api":
        conflicts = _find_trade_config_conflicts(spec)
        if conflicts:
            raise RuntimeError(f"{spec.label}：同一主配置已有交易进程 PID {','.join(map(str, conflicts))}，请先核对该进程，避免重复启动")
    if spec.stream_spool_dir is not None and not gate_enabled(root, "market_stream.enabled"):
        print(f"{spec.label}：行情采集门禁已关闭，跳过启动")
        return True
    if spec.enable_env is not None:
        gate_key = {"QUANT_BREADTH_STREAM_ENABLED": "breadth_stream.enabled"}.get(spec.enable_env)
        if gate_key is not None:
            enabled = gate_enabled(root, gate_key)
        else:
            enabled = os.getenv(spec.enable_env, "false").lower() not in {
                "false", "0", "no", "off",
            }
        if not enabled:
            print(f"{spec.label}：对应门禁已关闭，跳过启动")
            return True
    service_gate = {
        "strategy-lab": "strategy_lab.enabled",
        "integrity": "integrity.monitor_enabled",
    }.get(spec.name)
    if service_gate is not None and not gate_enabled(root, service_gate):
        print(f"{spec.label}：对应门禁已关闭，跳过启动")
        return True
    if spec.name == "strategy-lab":
        missing = [name for name, value in (
            ("QUANT_STRATEGY_LAB_RESEARCH_ID", os.getenv("QUANT_STRATEGY_LAB_RESEARCH_ID", "").strip()),
            ("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", os.getenv("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", "").strip()),
        ) if not value]
        if missing:
            raise RuntimeError("strategy-lab 缺少风险闸门身份：" + ", ".join(missing))
    if spec.script and not spec.script.is_file():
        raise RuntimeError(f"缺少入口文件：{spec.script}")
    if spec.name == "web" and not (root / "web/index.html").is_file():
        raise RuntimeError("缺少前端产物，请先执行 uv run python run.py build")
    if spec.mode:
        config = spec.cwd / spec.command[spec.command.index("--config") + 1]
        if not config.is_file():
            raise RuntimeError(f"缺少本地交易配置：{config}，请按运维文档创建")
    if spec.port is not None:
        if local_service_ports.managed_ports_required():
            _adopt_dependencies(spec, root)
            return _start_listener(spec, root)
        if port_busy(spec.port):
            raise RuntimeError(f"端口 {spec.port} 已被其他进程占用；请查看端口所属服务")
    child = _spawn_service(spec, root, spec.command, {})
    time.sleep(0.4)
    if child.poll() is not None:
        pid_file(root, spec).unlink(missing_ok=True)
        raise RuntimeError(f"{spec.label} 启动失败，查看 logs/{spec.name}.log")
    print(f"{spec.label}：已启动 PID {child.pid}")
    return True


def _spawn_service(spec: Service, root: Path, command: tuple[str, ...],
                   overrides: dict[str, str]) -> subprocess.Popen:
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    _sink, output = start_sink(root, logs / f"{spec.name}.log")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(root) + os.pathsep + environment.get("PYTHONPATH", "")
    environment.update(overrides)
    try:
        child = subprocess.Popen(command, cwd=spec.cwd, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT,
                                 start_new_session=True, env=environment)
    finally:
        output.close()
    pid_file(root, spec).write_text(str(child.pid) + "\n", encoding="utf-8")
    return child


def _listener_host(spec: Service) -> str:
    host = "127.0.0.1"
    if spec.mode:
        for index, arg in enumerate(spec.command):
            if arg == "--config":
                try:
                    config = json.loads((spec.cwd / spec.command[index + 1]).read_text(encoding="utf-8"))
                    host = config.get("api_server", {}).get("listen_ip_address", host)
                except (OSError, ValueError, AttributeError) as exc:
                    raise RuntimeError(f"{spec.label}：无法确认启动配置的监听地址") from exc
        host = os.getenv("FREQTRADE__API_SERVER__LISTEN_IP_ADDRESS", host)
    elif spec.name == "market-live":
        host = os.getenv("QUANT_LIVE_BIND", host)
    try:
        address = ipaddress.IPv4Address(host)
    except (ipaddress.AddressValueError, TypeError) as exc:
        raise RuntimeError(f"{spec.label}：托管服务需要 IPv4 本机监听地址") from exc
    if str(address) not in {"127.0.0.1", "0.0.0.0"}:
        raise RuntimeError(f"{spec.label}：托管服务需从 127.0.0.1 访问")
    return str(address)


def _start_listener(spec: Service, root: Path) -> bool:
    assert spec.port is not None
    host = _listener_host(spec)
    attempted: set[int] = set()
    while True:
        occupied = {port for ports in local_service_ports.listeners().values() for port in ports}
        port = local_service_ports.select_port(root, spec.name, spec.port, host, excluded=attempted | occupied)
        attempted.add(port)
        command = spec.command
        overrides = {"QUANT_MANAGED_PORTS": "1"}
        if spec.mode:
            overrides["FREQTRADE__API_SERVER__LISTEN_PORT"] = str(port)
        else:
            index = command.index("--port") + 1
            command = (*command[:index], str(port), *command[index + 1:])
        local_service_ports.record_port(root, spec.name, port)
        child = _spawn_service(spec, root, command, overrides)
        deadline = time.monotonic() + 15.0
        while child.poll() is None and time.monotonic() < deadline:
            bindings = local_service_ports.listeners(port)
            if local_service_ports.port_owned_by(bindings, port, child.pid) and child.poll() is None:
                local_service_ports.record_port(root, spec.name, port, child.pid)
                print(f"{spec.label}：已启动 PID {child.pid}，端口 {port}")
                return True
            time.sleep(0.2)
        if child.poll() is None:
            # A trade worker can survive failed API startup. Preserve it for
            # diagnosis; never start a duplicate worker.
            raise RuntimeError(f"{spec.label}：PID {child.pid} 尚未确认端口 {port}，保留进程，查看日志")
        pid_file(root, spec).unlink(missing_ok=True)
        if spec.mode != "trade" and local_service_ports.bind_busy(host, port):
            continue
        raise RuntimeError(f"{spec.label} 启动失败，查看 logs/{spec.name}.log")


def stop_service(spec: Service, root: Path = ROOT, timeout: float = 10) -> bool:
    pids = find_processes(spec)
    for pid in pids:
        # 发信号前再次核验 PID，防止旧 PID 文件或扫描后的进程退出导致误操作。
        command = process_commands().get(pid, "")
        if not matches_process(spec, command, process_cwd(pid)):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pid not in find_processes(spec):
                break
            time.sleep(0.2)
        else:
            print(f"{spec.label}：PID {pid} 尚未退出，保留进程并报告失败")
            return False
        print(f"{spec.label}：已停止 PID {pid}")
    pid_file(root, spec).unlink(missing_ok=True)
    if not pids:
        print(f"{spec.label}：未运行")
    if spec.port is not None and local_service_ports.managed_ports_required():
        entry = local_service_ports.read_ports(root).get(spec.name)
        if entry is not None:
            local_service_ports.record_port(root, spec.name, entry["port"])
    return True


def status(selected: list[Service], root: Path = ROOT) -> int:
    commands = process_commands()
    web_port = None
    for spec in selected:
        pids = find_processes(spec, commands)
        if pids:
            resolved = resolved_service(spec, root, pids)
            if resolved.port is not None:
                state = f"端口 {resolved.port}，{health(resolved)}"
            else:
                state = "监听未验证" if spec.port is not None else health(resolved)
            print(f"{spec.label}：运行中 PID {','.join(map(str, pids))}，{state}")
            if spec.name == "web":
                web_port = resolved.port
        elif spec.port and port_busy(spec.port):
            print(f"{spec.label}：端口 {spec.port} 有其他服务占用")
        else:
            print(f"{spec.label}：未运行")
    if web_port is None:
        web_port = (local_service_ports.active_port(root, "web") if local_service_ports.managed_ports_required()
                    else local_service_ports.PREFERRED["web"])
    if web_port is not None:
        print(f"前端地址：http://127.0.0.1:{web_port}")
    return 0


def run_command(command: list[str], cwd: Path = ROOT, *, log_label: str | None = None) -> None:
    if log_label is None:
        # 子命令可能接收临时连接串，日志只显示经过脱敏的参数。
        visible = []
        redact_next = False
        sensitive = {"--dsn", "--password", "--token", "--secret"}
        for argument in command:
            if redact_next:
                visible.append("<已隐藏>")
                redact_next = False
            elif argument in sensitive:
                visible.append(argument)
                redact_next = True
            elif "=" in argument and argument.split("=", 1)[0] in sensitive:
                visible.append(argument.split("=", 1)[0] + "=<已隐藏>")
            else:
                visible.append(argument)
        log_label = shlex.join(visible)
    print("执行：" + log_label, flush=True)
    subprocess.run(command, cwd=cwd, check=True)


def write_private_file(path: Path, content: str) -> None:
    """独占创建私有配置，权限在文件出现时即为 0600。"""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(content)
    except Exception:
        path.unlink(missing_ok=True)
        raise


def initialize_configs(root: Path = ROOT) -> int:
    templates = root / "bot/config_examples"
    destination = root / "bot/user_data"
    mapping = {
        "config_trend_live.example.json": "config_trend_live.json",
        "config_trend_webserver.example.json": "config_trend_webserver.json",
        "config_dashboard.example.json": "config_dashboard.private.json",
    }
    if destination.is_symlink() or not destination.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("配置目录必须位于本项目内，不能使用符号链接")
    for name in mapping.values():
        target = destination / name
        if target.exists() or target.is_symlink():
            raise RuntimeError(f"本地配置已存在，拒绝覆盖：{target.name}")
    credentials = {"username": "quant-api", "password": secrets.token_urlsafe(32),
                   "jwt_secret_key": secrets.token_hex(32), "ws_token": secrets.token_urlsafe(32)}
    prepared = {}
    for template, name in mapping.items():
        payload = json.loads((templates / template).read_text(encoding="utf-8"))
        payload.setdefault("api_server", {}).update(credentials)
        payload["dry_run"] = True
        prepared[destination / name] = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    created = []
    try:
        for path, content in prepared.items():
            write_private_file(path, content)
            created.append(path)
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    print("已创建三份模拟盘配置，随机 API 凭据由服务端配置代持")
    return 0


def postgres_binary(name: str) -> str:
    # 显式安装目录优先；Homebrew 仅定位可执行文件，不管理全局服务。
    configured = os.getenv("PG_BIN") or os.getenv("QUANT_PG_BIN")
    if configured:
        candidate = Path(configured) / name
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise RuntimeError(f"PG_BIN 目录中找不到 {name}")
        return str(candidate)
    located = shutil.which(name)
    if located:
        return located
    for directory in ("/opt/homebrew/opt/postgresql@17/bin", "/usr/local/opt/postgresql@17/bin"):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError("找不到 PostgreSQL 17 可执行文件，请安装后设置 PG_BIN")


def postgres_cluster(root: Path = ROOT) -> Path:
    cluster = root / "database/runtime/postgres"
    # pg_ctl 的 -D 只能指向本项目真实目录，拒绝间接指向其他数据库的链接。
    for relative in ("database", "database/runtime", "database/runtime/postgres"):
        if (root / relative).is_symlink():
            raise RuntimeError("本项目 PostgreSQL 目录不能使用符号链接")
    if not cluster.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("PostgreSQL 数据目录不在本项目内")
    return cluster


def postgres_running(root: Path = ROOT) -> bool:
    cluster = postgres_cluster(root)
    if not (cluster / "PG_VERSION").is_file():
        return False
    result = subprocess.run([postgres_binary("pg_ctl"), "-D", str(cluster), "status"],
                            capture_output=True, text=True, check=False, timeout=10)
    if result.returncode not in {0, 3}:
        raise RuntimeError("无法确认本项目 PostgreSQL 状态，请检查数据库目录权限")
    return result.returncode == 0


def postgres_start(root: Path = ROOT) -> int:
    cluster = postgres_cluster(root)
    if not (cluster / "PG_VERSION").is_file():
        raise RuntimeError("数据库尚未初始化，请执行 uv run python run.py db init")
    if postgres_running(root):
        print("本项目 PostgreSQL：已在运行，复用现有实例")
        return 0
    if port_busy(5433):
        raise RuntimeError("5433 端口已有其他服务，拒绝启动或操作该进程")
    run_command([postgres_binary("pg_ctl"), "-D", str(cluster), "-l",
                 str(cluster.parent / "postgres.log"), "-o", "-h 127.0.0.1 -p 5433",
                 "-w", "-t", "30", "start"], root)
    return 0


def postgres_stop(root: Path = ROOT) -> int:
    cluster = postgres_cluster(root)
    if not postgres_running(root):
        print("本项目 PostgreSQL：未运行")
        return 0
    run_command([postgres_binary("pg_ctl"), "-D", str(cluster), "-m", "fast", "-w",
                 "-t", "30", "stop"], root)
    return 0


def uses_local_postgres() -> bool:
    """只在明确配置到本项目 5433 端口时自动管理原生数据库。"""
    from psycopg.conninfo import conninfo_to_dict

    try:
        config = conninfo_to_dict(os.getenv("QUANT_DATABASE_URL", ""))
    except Exception:
        return False
    return (config.get("host") in {"127.0.0.1", "localhost"}
            and config.get("port") == "5433" and not config.get("service")
            and config.get("hostaddr", "127.0.0.1") == "127.0.0.1")


def ensure_local_postgres(root: Path = ROOT) -> None:
    if uses_local_postgres() and (postgres_cluster(root) / "PG_VERSION").is_file():
        postgres_start(root)


def postgres_initialize(root: Path = ROOT) -> int:
    """创建独立原生集群、应用角色与生产/测试库；不覆盖任何已有配置。"""
    import psycopg
    from psycopg import sql

    cluster = postgres_cluster(root)
    environment = root / ".env"
    if environment.exists() or environment.is_symlink():
        raise RuntimeError("私有 .env 已存在，拒绝覆盖；已有数据库请使用 db start")
    if cluster.exists():
        raise RuntimeError("PostgreSQL 数据目录已存在，拒绝初始化")
    if port_busy(5433):
        raise RuntimeError("5433 端口已有其他服务，拒绝初始化本地数据库")
    initdb = postgres_binary("initdb")
    postgres_binary("pg_ctl")
    runtime = cluster.parent
    runtime.mkdir(parents=True, mode=0o700, exist_ok=True)
    socket_dir = cluster / "socket"
    administrator = getpass.getuser()
    password = secrets.token_urlsafe(32)
    created_environment = False
    # 独占创建目录，阻止并发初始化误清理另一个命令的新集群。
    cluster.mkdir(mode=0o700)
    try:
        run_command([initdb, "-D", str(cluster), "--username", administrator,
                     "--auth-local=trust", "--auth-host=scram-sha-256",
                     "--encoding=UTF8", "--locale=C"], root)
        socket_dir.mkdir(mode=0o700)
        configuration = cluster / "postgresql.conf"
        with configuration.open("a", encoding="utf-8") as output:
            socket_path = str(socket_dir).replace("'", "''")
            output.write("\n# 本项目独立数据库，仅监听本机与私有 socket 目录。\n"
                         "listen_addresses = '127.0.0.1'\nport = 5433\n"
                         f"unix_socket_directories = '{socket_path}'\n")
        postgres_start(root)
        with psycopg.connect(host=str(socket_dir), port=5433, user=administrator,
                             dbname="postgres", autocommit=True) as connection:
            # DDL 的名称与密码分别转义，密码不会进入命令行或日志。
            connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier("quant_app"), sql.Literal(password)))
            for name in ("quant_terminal", "quant_test"):
                connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(name), sql.Identifier("quant_app")))
        content = ("# 本机私有数据库凭据，请勿提交或共享。\n"
                   f"QUANT_DATABASE_URL=postgresql://quant_app:{password}@127.0.0.1:5433/quant_terminal\n"
                   f"QUANT_TEST_DATABASE_URL=postgresql://quant_app:{password}@127.0.0.1:5433/quant_test\n"
                   "QUANT_STREAM_ENABLED=true\nQUANT_STREAM_PAIRS=BTC/USDT,ETH/USDT\n"
                   "QUANT_STREAM_MARKET=futures\n")
        write_private_file(environment, content)
        created_environment = True
    except Exception:
        # 只清理本次创建的新集群，保护其他现有目录和 .env。
        if (cluster / "PG_VERSION").exists():
            postgres_stop(root)
        if cluster.exists():
            shutil.rmtree(cluster)
        if created_environment:
            environment.unlink(missing_ok=True)
        raise RuntimeError("本项目数据库初始化失败，已清理本次新建集群") from None
    load_environment(root)
    print("已创建本机 PostgreSQL、quant_terminal 与 quant_test；凭据写入私有 .env")
    return 0


def prepare_frontend(root: Path) -> None:
    """启动前使用已构建产物补齐静态站点，不在启动过程中运行前端构建。"""
    if (root / "web/index.html").is_file():
        return
    for dist in (root / "vben/apps/web-antd/dist", root / "web-dist"):
        if (dist / "index.html").is_file():
            deploy_frontend(root, source=dist)
            return
    raise RuntimeError("缺少前端产物，请先执行 uv run python run.py build")


def deploy_frontend(root: Path = ROOT, api_url: str | None = None, *,
                    source: Path | None = None) -> Path | None:
    """先准备完整新产物，再替换目录；失败时立即还原，旧版本留作回滚。"""
    dist = source if source is not None else root / "vben/apps/web-antd/dist"
    if not (dist / "index.html").is_file():
        raise RuntimeError("前端构建未产生 index.html")
    stage = root / f".web-stage-{uuid.uuid4().hex}"
    live = root / "web"
    backups = root / "logs/web-backups"
    backup = None
    try:
        shutil.copytree(dist, stage)
        configs = list(stage.glob("_app-config*.js"))
        # 新版 Vben 使用固定文件名；旧版归档仍使用带哈希的文件名。
        vben_config = stage / "_app.config.js"
        if vben_config.is_file():
            configs.append(vben_config)
        if not configs:
            raise RuntimeError("前端产物缺少运行时配置 _app.config.js 或 _app-config*.js")
        target_url = api_url or os.getenv("API_URL", "/api")
        for config in configs:
            content = config.read_text(encoding="utf-8")
            replacement = '"VITE_GLOB_API_URL":' + json.dumps(target_url)
            content, replaced = re.subn(r'"VITE_GLOB_API_URL"\s*:\s*"[^"\\]*"',
                                       lambda _match: replacement, content)
            if not replaced:
                raise RuntimeError(f"无法识别运行时 API 配置：{config.name}")
            config.write_text(content, encoding="utf-8")
        if live.exists():
            backups.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = backups / f"{stamp}-{uuid.uuid4().hex[:8]}"
            live.rename(backup)
        try:
            stage.rename(live)
        except OSError:
            if backup is not None:
                backup.rename(live)
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    print(f"前端静态产物已部署到 {live}")
    if backup:
        print(f"旧版本保存在 {backup}")
    return backup


def audit(root: Path = ROOT, skip_frontend: bool = False) -> int:
    # 只检查运维与业务数据层，避免审计命令调用模型研究或训练入口。
    names = ("run.py", "core/runtime/manage.py", "core/runtime/runtime_config.py", "core/runtime/service_log_view.py", "core/runtime/entrypoints/auth_service.py", "core/api/auth_service.py", "core/runtime/entrypoints/serve_web.py",
             "core/runtime/serve_web.py", "tools/shot.py",
             "core/runtime/entrypoints/strategy_lab_service.py", "core/research/strategy_lab_service.py",
             "core/storage/data_store.py", "core/runtime/entrypoints/data_sync.py", "core/storage/data_sync.py", "core/runtime/entrypoints/market_stream.py", "core/market/collection/market_stream.py", "core/runtime/entrypoints/market_live.py", "core/market/market_live.py", "core/market/storage/candle_archive.py")
    for name in names:
        file = root / name
        if not file.is_file():
            raise RuntimeError(f"审计缺少必需源码：{name}")
        ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
    print("后端入口语法检查通过")
    run_command([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], root)
    if not skip_frontend:
        run_command(["pnpm", "typecheck"], root / "vben/apps/web-antd")
    return 0


def database_status() -> int:
    from core.storage.data_store import DataStore

    cluster = postgres_cluster()
    if uses_local_postgres() and (cluster / "PG_VERSION").is_file():
        if not postgres_running():
            print(json.dumps({"managed_cluster": {"path": str(cluster), "port": 5433,
                             "initialized": True, "running": False}}, ensure_ascii=False, indent=2))
            return 0
    store = DataStore()
    try:
        print(json.dumps(store.stats(), ensure_ascii=False, indent=2, default=str))
    except Exception as exc:
        raise RuntimeError("PostgreSQL 状态读取失败，请检查私有 .env 与数据库服务") from exc
    finally:
        store.close()
    return 0


def _migration_backup_evidence(receipt_path: Path | None) -> dict:
    """运维者显式指定本地恢复验收回执；不接受 HTTP 调用者的布尔声明。"""
    if receipt_path is None:
        raise RuntimeError("adopt_requires_verified_backup_receipt")
    try:
        # 限制回执体积，不读取数据库归档或将文件内容写到诊断输出。
        with receipt_path.open("rb") as source:
            raw = source.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        raise RuntimeError("backup_receipt_invalid") from None
    if (not isinstance(value, dict) or value.get("business_validation") != "passed"
            or not isinstance(value.get("reference"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,256}", value["reference"])
            or not isinstance(value.get("archive_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["archive_sha256"])):
        raise RuntimeError("verified_backup_and_restore_receipt_required")
    return {key: value[key] for key in ("reference", "archive_sha256", "business_validation")}


def database_schema_operation(operation: str, *, adopt=False,
                              backup_receipt: Path | None = None) -> int:
    from core.storage.data_store import DataStore

    evidence = _migration_backup_evidence(backup_receipt) if adopt else None
    store = DataStore()
    try:
        receipt = (store.migrate_schema(adopt=adopt, backup_evidence=evidence)
                   if operation == "migrate" else store.check_schema())
        print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    finally:
        store.close()
    return 0


def _log_specs(selected: list[Service], root: Path) -> list[tuple[str, Path]]:
    """返回 [(服务标签, 日志路径)] 供日志查看器使用。"""
    return [(spec.label, root / "logs" / f"{spec.name}.log") for spec in selected]


def _print_log_line(label: str, raw_line: bytes) -> None:
    text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
    # 旧日志的控制字符只作为文本显示，避免改变终端状态。
    text = "".join(c if c.isprintable() or c == "\t" else f"\\u{ord(c):04x}" for c in text)
    print(f"[{label}] {text}", flush=True)


def _run_logs(selected: list[Service], root: Path, *, lines: int, follow: bool) -> None:
    """输出服务日志尾部，可选跟随新行。

    *follow=False*：仅打印历史行后退出。
    *follow=True*：先打印历史行，然后持续跟随新写入内容；
        Ctrl+C 仅停止查看，服务继续在后台运行。
    """
    from core.runtime.service_log_view import historical_tail, follow_logs

    targets = _log_specs(selected, root)

    if not follow:
        for label, path in targets:
            for raw in historical_tail(path, lines):
                _print_log_line(label, raw)
        return

    print("正在跟踪服务日志。按 Ctrl+C 退出查看，后台服务不受影响。", flush=True)
    try:
        for label, raw in follow_logs(targets, tail=lines):
            _print_log_line(label, raw)
    except KeyboardInterrupt:
        pass
    print("已退出日志查看。", file=sys.stderr, flush=True)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="量化终端 Python 运维入口")
    commands = result.add_subparsers(dest="action", required=True)
    # 不指定服务时使用完整的托管服务清单。
    for action in ("start", "stop", "restart", "status"):
        command = commands.add_parser(action)
        command.add_argument("services", nargs="*", choices=tuple(services()))
        if action in {"start", "restart"}:
            command.add_argument(
                "--risk-execution-2x2",
                action="store_true",
                help="仅 strategy-lab：显式启用重点策略 2x2 账户人口",
            )
        if action == "start":
            command.add_argument(
                "--detach",
                action="store_true",
                help="启动后立即返回，不跟随日志输出（供自动化脚本使用）",
            )
    command = commands.add_parser("supervise", help="按持久化期望状态监督服务，尊重人工停止")
    command.add_argument("services", nargs="*", choices=tuple(services(ROOT)))
    command.add_argument("--once", action="store_true")
    command.add_argument("--interval", type=positive_interval, default=60.0)
    commands.add_parser("build", help="类型检查、构建并发布前端")
    commands.add_parser("init-config", help="从公开模板创建随机凭据的本地模拟盘配置")
    command = commands.add_parser("audit", help="后端测试与前端类型检查")
    command.add_argument("--skip-frontend", action="store_true")
    command = commands.add_parser("logs", help="查看服务日志（默认显示最近 20 行；-f 跟随）")
    command.add_argument("services", nargs="*", choices=tuple(services()))
    command.add_argument("--follow", "-f", action="store_true", help="跟随新写入的日志行")
    command.add_argument("--lines", "-n", type=int, default=20, metavar="N",
                         help="每个服务显示最近 N 行（默认 20）")
    command = commands.add_parser("db", help="PostgreSQL 状态、显式迁移与备份恢复")
    command.add_argument("operation", nargs="?", default="status",
                         choices=("init", "start", "stop", "status", "backup", "restore", "migrate", "check"))
    command.add_argument("--output", type=Path, help="全新备份目录")
    command.add_argument("--backup", type=Path, help="已验证的备份目录")
    command.add_argument("--target-dsn-env", help="隔离恢复目标连接的环境变量名")
    command.add_argument("--container", help="复用现有 PostgreSQL 容器客户端")
    command.add_argument("--adopt", action="store_true", help="显式接管已验收的无版本存量结构")
    command.add_argument("--backup-receipt", type=Path, help="本地独立恢复验收回执（仅 migrate --adopt）")
    command = commands.add_parser("storage", help="运行存储清单与预复制（默认预览）")
    command.add_argument("storage_args", nargs=argparse.REMAINDER)
    commands.add_parser("sync", help="单次同步文件到数据库，额外参数原样传给 data_sync.py")
    commands.add_parser("shot", help="前端截图，额外参数原样传给截图工具")
    return result


def main(argv: list[str] | None = None) -> int:
    load_environment(ROOT)
    cli = parser()
    # 无参数等同 start，其余参数仍由现有命令行解析器解释。
    arguments = sys.argv[1:] if argv is None else argv
    args, extras = cli.parse_known_args(arguments or ["start"])
    if extras and args.action not in {"sync", "shot"}:
        cli.error("无法识别参数：" + " ".join(extras))
    try:
        if args.action in {"start", "stop", "restart", "status"}:
            registered = services(ROOT)
            selected = [registered[name] for name in (args.services or registered)]
            if getattr(args, "risk_execution_2x2", False):
                if args.action not in {"start", "restart"}:
                    cli.error("--risk-execution-2x2 只支持 start/restart")
                if any(spec.name != "strategy-lab" for spec in selected):
                    cli.error("--risk-execution-2x2 只能与 strategy-lab 一起使用")
                selected = [Service(**{**spec.__dict__,
                                       "command": spec.command + ("--risk-execution-2x2",)})
                            for spec in selected]
            if (args.action in {"start", "restart"} and not args.services
                    and "strategy-lab" in registered and gate_enabled(ROOT, "strategy_lab.enabled")):
                # 一键启动仅选择已配置的实验室；显式指定时仍由启动校验报告缺失项。
                missing = [name for name in ("QUANT_STRATEGY_LAB_RESEARCH_ID", "QUANT_STRATEGY_LAB_ACCOUNT_SCOPE")
                           if not os.getenv(name, "").strip()]
                if missing:
                    print(f"策略实验室：缺少 {', '.join(missing)}，跳过启动")
                    selected = [spec for spec in selected if spec.name != "strategy-lab"]
            if args.action == "status":
                return status(selected)
            code = run_lifecycle(args.action, selected, ROOT)
            if args.action == "start" and code == 0 and not args.detach:
                _run_logs(selected, ROOT, lines=20, follow=True)
            return code
        if args.action == "supervise":
            registered = services(ROOT)
            selected = [registered[name] for name in (args.services or SUPERVISED_SERVICES)]
            while True:
                records = supervise_once(selected, ROOT)
                if args.once:
                    return int(any(item["last_error"] for item in records))
                time.sleep(args.interval)
        if args.action == "logs":
            if not 0 <= args.lines <= 1000:
                raise RuntimeError("日志行数必须在 0 至 1000 之间")
            registered = services(ROOT)
            selected = [registered[name] for name in (args.services or registered)]
            _run_logs(selected, ROOT, lines=args.lines, follow=args.follow)
            return 0
        if args.action == "build":
            run_command(["pnpm", "typecheck"], ROOT / "vben/apps/web-antd")
            run_command(["pnpm", "build:antd"], ROOT / "vben")
            deploy_frontend()
            return 0
        if args.action == "init-config":
            return initialize_configs()
        if args.action == "audit":
            return audit(skip_frontend=args.skip_frontend)
        if args.action == "db":
            if ((args.adopt or args.backup_receipt is not None) and args.operation != "migrate"
                    or args.backup_receipt is not None and not args.adopt):
                raise RuntimeError("adoption_flags_require_migrate_adopt")
            if args.operation in {"migrate", "check"}:
                return database_schema_operation(args.operation, adopt=args.adopt,
                                                 backup_receipt=args.backup_receipt)
            if args.operation in {"backup", "restore"}:
                from tools.database_backup import backup_database, restore_database

                if args.operation == "backup":
                    dsn = os.getenv("QUANT_DATABASE_URL", "")
                    if not dsn:
                        raise RuntimeError("database_connection_missing")
                    destination = args.output
                    if destination is None:
                        from core.runtime.runtime_config import storage_layout
                        from tools.storage_migration import validate_storage

                        layout = storage_layout(ROOT)
                        if layout.external:
                            validate_storage(layout)
                        destination = layout.path("database/backups") / (
                            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
                            + uuid.uuid4().hex[:8])
                    receipt = {"manifest": str(backup_database(
                        dsn, destination, container=args.container))}
                else:
                    if not args.backup or not args.target_dsn_env \
                            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.target_dsn_env):
                        raise RuntimeError("restore_requires_backup_and_target_dsn_env")
                    target = os.getenv(args.target_dsn_env, "")
                    if not target:
                        raise RuntimeError("restore_target_connection_missing")
                    receipt = restore_database(args.backup, target, container=args.container)
                print(json.dumps(receipt, ensure_ascii=False))
                return 0
            operations = {"init": postgres_initialize, "start": postgres_start,
                          "stop": postgres_stop, "status": database_status}
            return operations[args.operation]()
        if args.action == "storage":
            from tools.storage_migration import main as storage_main
            return storage_main(args.storage_args)
        if args.action == "sync":
            run_command([sys.executable, "-m", "core.storage.data_sync", *extras])
            return 0
        if args.action == "shot":
            # 路由和地址参数可携带凭据，原样传给截图程序，日志只记固定动作。
            run_command([sys.executable, "-m", "tools.shot", *extras], log_label="前端截图")
            return 0
    except subprocess.CalledProcessError as exc:
        print(f"操作失败：子命令退出码 {exc.returncode}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
