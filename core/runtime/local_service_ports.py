"""Allocate only registered local service ports and publish verified listeners."""

from __future__ import annotations

from collections.abc import Callable, Collection
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

from core.runtime.service_state import atomic_json

PORT_RANGE = range(8888, 9001)
PREFERRED = {"web": 8888, "api": 8889, "auth": 8890, "webserver": 8891, "market-live": 8892}
SCHEMA = "quant-service-ports-v1"


def registry_path() -> Path:
    configured = os.environ.get("QUANT_LOCAL_PORT_REGISTRY")
    if configured is not None and not configured.strip():
        raise ValueError("empty port registry path")
    return Path(configured).expanduser() if configured is not None else (
        Path.home() / "Library/Application Support/LocalPortManager/registry.json"
    )


def managed_ports_required() -> bool:
    """Keep fixed-port deployments working outside configured local workspaces."""
    if sys.platform == "darwin" or "QUANT_LOCAL_PORT_REGISTRY" in os.environ:
        return True
    try:
        registry_path().lstat()
    except FileNotFoundError:
        return False
    except (OSError, RuntimeError, ValueError):
        # Failure to read a configured registry must never enable fallback.
        return True
    return True


def registered_ports(root: Path) -> set[int]:
    """Read the shared manager's atomic snapshot; never alter its registrations."""
    try:
        projects = json.loads(registry_path().read_text(encoding="utf-8"))["projects"]
        if not isinstance(projects, dict):
            raise ValueError("projects must be an object")
        canonical = root.resolve()
        claims: dict[int, int] = {}
        owned: set[int] = set()
        for item in projects.values():
            ports = item["ports"]
            if not isinstance(ports, list) or any(type(port) is not int for port in ports):
                raise ValueError("invalid registered ports")
            if len(ports) != len(set(ports)):
                raise ValueError("duplicate registered ports")
            path = item.get("path")
            for port in ports:
                if port in PORT_RANGE:
                    claims[port] = claims.get(port, 0) + 1
                    if path and Path(path).resolve() == canonical:
                        owned.add(port)
        if any(claims[port] != 1 for port in owned):
            raise ValueError("conflicting registration")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeError("无法确认本地端口登记（8888–9000）") from exc
    if not owned:
        raise RuntimeError("量化工作目录在 8888–9000 中没有已登记的端口")
    return owned


def _path(root: Path) -> Path:
    return root / "database/runtime/service_ports.json"


def read_ports(root: Path) -> dict:
    try:
        state = json.loads(_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise RuntimeError("service_ports_invalid") from exc
    if not isinstance(state, dict) or state.get("schema") != SCHEMA or not isinstance(state.get("services"), dict):
        raise RuntimeError("service_ports_invalid")
    services = state["services"]
    for name, entry in services.items():
        if (name not in PREFERRED or not isinstance(entry, dict)
                or type(entry.get("port")) is not int or entry["port"] not in PORT_RANGE):
            raise RuntimeError("service_ports_invalid")
        pid = entry.get("pid")
        if pid is not None and (type(pid) is not int or pid <= 0 or not isinstance(entry.get("stamp"), str)):
            raise RuntimeError("service_ports_invalid")
    return services


def process_stamp(pid: int) -> str | None:
    """Reject a published PID that has exited or been reused."""
    try:
        proc = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return proc.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError, ValueError):
        pass
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                text=True, check=False, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def record_port(root: Path, name: str, port: int, pid: int | None = None) -> None:
    """Caller owns the service lifecycle lock; pending entries suppress legacy defaults."""
    entries = read_ports(root)
    if name not in PREFERRED or type(port) is not int or port not in PORT_RANGE:
        raise RuntimeError("service_ports_invalid")
    stamp = process_stamp(pid) if pid is not None else None
    if pid is not None and not stamp:
        raise RuntimeError("无法确认本地服务进程身份")
    entries[name] = {"port": port, "pid": pid, "stamp": stamp}
    atomic_json(_path(root), {"schema": SCHEMA, "services": entries})


def listeners(port: int | None = None) -> dict[int, dict[int, bool]]:
    """Map listening PIDs to ports and whether each accepts IPv4 localhost."""
    selection = str(port) if port is not None else "8888-9000"
    try:
        result = subprocess.run(["lsof", "-nP", f"-iTCP:{selection}", "-sTCP:LISTEN", "-Fptn"],
                                capture_output=True, text=True, check=False, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("无法确认本地 TCP 监听归属") from exc
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise RuntimeError("无法确认本地 TCP 监听归属")
    found: dict[int, dict[int, bool]] = {}
    pid = None
    address_type = ""
    for field in result.stdout.splitlines():
        if field.startswith("p"):
            pid = int(field[1:]) if field[1:].isdigit() else None
            address_type = ""
        elif field.startswith("f"):
            address_type = ""
        elif field.startswith("t"):
            address_type = field[1:]
        elif field.startswith("n") and pid is not None:
            address, _, number = field[1:].rpartition(":")
            if number.isdigit() and int(number) in PORT_RANGE:
                bound = found.setdefault(pid, {})
                value = int(number)
                loopback = address_type == "IPv4" and address in {"127.0.0.1", "0.0.0.0", "*"}
                bound[value] = bound.get(value, False) or loopback
    return found


def port_owned_by(bindings: dict[int, dict[int, bool]], port: int, pid: int) -> bool:
    return bindings.get(pid, {}).get(port, False) and all(
        owner == pid or port not in bound for owner, bound in bindings.items()
    )


def active_port(root: Path, name: str, default: int | None = None) -> int | None:
    """Resolve a verified listener; the caller can set no default for managed mode."""
    try:
        entry = read_ports(root).get(name)
        if entry is None:
            return default
        pid, port = entry.get("pid"), entry["port"]
        if not pid or process_stamp(pid) != entry["stamp"] or port not in registered_ports(root):
            return None
        if port_owned_by(listeners(port), port, pid):
            return port
    except RuntimeError:
        pass
    return None


def bind_busy(host: str, port: int) -> bool:
    """Check the same IPv4 listen address; only an address conflict means busy."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            return True
    return False


def select_port(root: Path, name: str, preferred: int, host: str, *,
                busy: Callable[[str, int], bool] | None = None, excluded: Collection[int] = ()) -> int:
    """Try the recent assignment, the preferred port, then ascending free slots."""
    if preferred not in PORT_RANGE:
        raise RuntimeError(f"{name} 的端口首选值必须在 8888–9000")
    busy = busy if busy is not None else bind_busy
    registered = registered_ports(root)
    reserved = {value for other, value in PREFERRED.items() if other != name}
    entries = read_ports(root)
    # Prefer a service's prior assignment, but never steer into another pending
    # or configured assignment. Different services may start in any order.
    reserved.update(entry["port"] for other, entry in entries.items() if other != name)
    taken = reserved.union(excluded)
    previous = entries.get(name, {}).get("port")
    candidates = dict.fromkeys((previous, preferred, *sorted(registered)))
    for port in candidates:
        if port in registered and port not in taken and not busy(host, port):
            return port
    raise RuntimeError(f"{name}：8888–9000 内已登记端口均被其他进程占用或保留")
