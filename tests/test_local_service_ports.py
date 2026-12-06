"""Local startup owns a concrete TCP listener before publishing its address."""

from contextlib import contextmanager
import errno
import json
import socket
from types import SimpleNamespace

import pytest

import core.runtime.local_service_ports as ports
import core.runtime.manage as manage


def registry_fixture(tmp_path, monkeypatch, ports):
    path = tmp_path / "port-registry.json"
    path.write_text(json.dumps({"projects": {
        "quant": {"path": str(tmp_path), "ports": ports},
        "other": {"path": str(tmp_path / "other"), "ports": [8894]},
    }}))
    monkeypatch.setenv("QUANT_LOCAL_PORT_REGISTRY", str(path))
    return path


def isolated_service(root, monkeypatch):
    entry = manage.services(root)["auth"].script
    entry.parent.mkdir(parents=True)
    entry.touch()
    monkeypatch.setattr(manage, "find_processes", lambda *_args, **_kw: [])
    monkeypatch.setattr(ports, "listeners", lambda _port=None: {})
    return manage.services(root)["auth"]


def test_occupied_primary_skips_other_service_slots_and_uses_registered_fallback(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8888, 8889, 8890, 8891, 8892, 8893, 8899])
    spec = isolated_service(tmp_path, monkeypatch)
    from core.runtime.local_service_ports import select_port

    assert select_port(tmp_path, spec.name, spec.port, "127.0.0.1",
                       busy=lambda _host, port: port in {8890, 8893}) == 8899


def test_exhausted_range_refuses_before_starting_child(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8888, 8889, 8890, 8891, 8892])
    spec = isolated_service(tmp_path, monkeypatch)
    from core.runtime.local_service_ports import select_port

    with pytest.raises(RuntimeError, match="8888.*9000"):
        select_port(tmp_path, spec.name, spec.port, "127.0.0.1", busy=lambda _host, _port: True)


def test_conflicting_registry_fails_closed(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8894])
    from core.runtime.local_service_ports import select_port

    with pytest.raises(RuntimeError):
        select_port(tmp_path, "auth", 8890, "127.0.0.1", busy=lambda _host, _port: False)


def test_same_service_keeps_previous_port_when_it_is_available(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8899])
    from core.runtime.local_service_ports import record_port, select_port

    record_port(tmp_path, "auth", 8899)
    assert select_port(tmp_path, "auth", 8890, "127.0.0.1", busy=lambda _host, _port: False) == 8899


def test_runtime_never_resolves_pending_or_foreign_listener(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8899])

    assert ports.active_port(tmp_path, "auth", 8890) == 8890
    ports.record_port(tmp_path, "auth", 8899)
    assert ports.active_port(tmp_path, "auth", 8890) is None
    monkeypatch.setattr(ports, "process_stamp", lambda _: "expected-stamp")
    ports.record_port(tmp_path, "auth", 8899, 123)
    monkeypatch.setattr(ports, "listeners", lambda *_args, **_kw: {222: {8899: True}})
    assert ports.active_port(tmp_path, "auth", 8890) is None
    monkeypatch.setattr(ports, "listeners", lambda *_args, **_kw: {123: {8899: True}})
    assert ports.active_port(tmp_path, "auth", 8890) == 8899
    monkeypatch.setattr(ports, "process_stamp", lambda _: "reused-pid")
    assert ports.active_port(tmp_path, "auth", 8890) is None


def test_listener_identity_requires_reachable_ipv4_and_no_other_owner(monkeypatch):
    result = SimpleNamespace(returncode=0, stderr="", stdout=(
        "p123\nf4\ntIPv4\nn127.0.0.1:8890\n"
        "f5\ntIPv4\nn*:8893\n"
        "f6\ntIPv4\nn127.0.0.2:8895\n"
        "f7\ntIPv6\nn[::1]:8896\n"
        "p222\nf3\ntIPv6\nn*:8893\n"
    ))
    monkeypatch.setattr(ports.subprocess, "run", lambda *_args, **_kwargs: result)
    bindings = ports.listeners()
    assert ports.port_owned_by(bindings, 8890, 123)
    assert not ports.port_owned_by(bindings, 8893, 123)
    assert not ports.port_owned_by(bindings, 8895, 123)
    assert not ports.port_owned_by(bindings, 8896, 123)
    del bindings[222]
    assert ports.port_owned_by(bindings, 8893, 123)


def test_start_uses_selected_port_and_publishes_only_after_child_listens(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8893, 8901])
    spec = isolated_service(tmp_path, monkeypatch)
    monkeypatch.setattr(ports, "bind_busy", lambda _host, port: port == 8890)
    monkeypatch.setattr(ports, "process_stamp", lambda _pid: "new-child")
    # IPv4 can bind to 8893, but an existing IPv6 owner still makes it ambiguous.
    monkeypatch.setattr(ports, "listeners", lambda port=None: (
        {123: {port: True}} if port is not None else {222: {8893: False}}))

    def spawn(service, root, command, overrides):
        assert service == spec
        assert command[-2:] == ("--port", "8901")
        assert overrides == {"QUANT_MANAGED_PORTS": "1"}
        assert ports.read_ports(root)["auth"] == {"port": 8901, "pid": None, "stamp": None}
        assert ports.active_port(root, "auth", 8890) is None
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(manage, "_spawn_service", spawn)
    assert manage.start_service(spec, tmp_path)
    assert ports.active_port(tmp_path, "auth") == 8901


def test_unconfigured_linux_start_and_status_preserve_fixed_port(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("QUANT_LOCAL_PORT_REGISTRY", raising=False)
    monkeypatch.setattr(ports, "sys", SimpleNamespace(platform="linux"), raising=False)
    monkeypatch.setattr(ports, "registry_path", lambda: tmp_path / "absent-registry.json")
    spec = isolated_service(tmp_path, monkeypatch)
    monkeypatch.setattr(manage, "port_busy", lambda port: False)
    monkeypatch.setattr(manage, "time", SimpleNamespace(sleep=lambda _duration: None))

    def spawn(_spec, _root, command, overrides):
        assert command[-2:] == ("--port", "8890")
        assert "QUANT_MANAGED_PORTS" not in overrides
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(manage, "_spawn_service", spawn)
    assert manage.start_service(spec, tmp_path)
    assert ports.read_ports(tmp_path) == {}
    monkeypatch.setattr(manage, "find_processes", lambda *_args, **_kwargs: [123])
    monkeypatch.setattr(manage, "health", lambda service: f"checked:{service.port}")
    assert manage.status([spec], tmp_path) == 0
    assert "checked:8890" in capsys.readouterr().out


def test_invalid_configured_registry_never_allows_legacy_start(tmp_path, monkeypatch):
    path = registry_fixture(tmp_path, monkeypatch, [8890])
    path.write_text("{broken")
    spec = isolated_service(tmp_path, monkeypatch)
    monkeypatch.setattr(manage, "_spawn_service", lambda *_args: pytest.fail("invalid registry fallback"))
    with pytest.raises(RuntimeError, match="无法确认本地端口登记"):
        manage.start_service(spec, tmp_path)


def test_listener_collision_with_live_child_does_not_spawn_a_second_child(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8901])
    spec = isolated_service(tmp_path, monkeypatch)
    monkeypatch.setattr(ports, "bind_busy", lambda *_args: False)
    monkeypatch.setattr(ports, "listeners", lambda port=None: {222: {port: True}} if port else {})
    clock = iter([0, 1, 16])
    monkeypatch.setattr(manage, "time", SimpleNamespace(
        monotonic=lambda: next(clock), sleep=lambda _duration: None))
    starts = []

    def spawn(*args):
        starts.append(args)
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(manage, "_spawn_service", spawn)
    with pytest.raises(RuntimeError, match="保留进程"):
        manage.start_service(spec, tmp_path)
    assert len(starts) == 1
    assert ports.active_port(tmp_path, "auth", 8890) is None


def test_exited_non_trade_child_retries_only_when_bind_is_occupied(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8901])
    spec = isolated_service(tmp_path, monkeypatch)
    starts = []
    monkeypatch.setattr(ports, "bind_busy", lambda _host, port: port == 8890 and bool(starts))
    monkeypatch.setattr(ports, "listeners", lambda port=None: {123: {port: True}} if port else {})
    monkeypatch.setattr(ports, "process_stamp", lambda _pid: "second-child")

    def spawn(_spec, _root, command, _overrides):
        starts.append(int(command[-1]))
        return SimpleNamespace(pid=123, poll=lambda: 1 if len(starts) == 1 else None)

    monkeypatch.setattr(manage, "_spawn_service", spawn)
    assert manage.start_service(spec, tmp_path)
    assert starts == [8890, 8901]
    assert ports.active_port(tmp_path, "auth") == 8901


def test_freqtrade_uses_child_port_override_without_rewriting_config(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8891, 9000])
    spec = manage.services(tmp_path)["webserver"]
    config = spec.cwd / spec.command[spec.command.index("--config") + 1]
    config.parent.mkdir(parents=True)
    content = '{"api_server":{"listen_ip_address":"127.0.0.1","listen_port":8891}}'
    config.write_text(content)
    monkeypatch.delenv("FREQTRADE__API_SERVER__LISTEN_IP_ADDRESS", raising=False)
    monkeypatch.setattr(manage, "find_processes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(ports, "bind_busy", lambda _host, port: port == 8891)
    monkeypatch.setattr(ports, "listeners", lambda port=None: {456: {port: True}} if port else {})
    monkeypatch.setattr(ports, "process_stamp", lambda _pid: "ready-child")

    def spawn(_spec, _root, command, overrides):
        assert command == spec.command
        assert overrides["FREQTRADE__API_SERVER__LISTEN_PORT"] == "9000"
        return SimpleNamespace(pid=456, poll=lambda: None)

    monkeypatch.setattr(manage, "_spawn_service", spawn)
    assert manage.start_service(spec, tmp_path)
    assert ports.active_port(tmp_path, "webserver") == 9000
    assert config.read_text() == content


def test_supervisor_adopts_verified_listener_without_starting_child(tmp_path, monkeypatch):
    registry_fixture(tmp_path, monkeypatch, [8890, 8901])
    spec = manage.services(tmp_path)["auth"]
    monkeypatch.setattr(manage, "find_processes", lambda *_args, **_kwargs: [123])
    monkeypatch.setattr(ports, "process_stamp", lambda _pid: "adopted-child")
    monkeypatch.setattr(ports, "listeners", lambda _port=None: {123: {8901: True}})
    monkeypatch.setattr(manage, "health", lambda service: f"checked:{service.port}")

    def unexpected_start(*_args):
        pytest.fail("a verified running service was restarted")

    monkeypatch.setattr(manage, "start_service", unexpected_start)
    result, = manage.supervise_once([spec], tmp_path)
    assert result["port"] == 8901
    assert result["health_reason"] == "checked:8901"
    assert ports.active_port(tmp_path, "auth") == 8901


def test_bind_probes_detect_loopback_and_wildcard_without_connecting():
    from core.runtime.local_service_ports import bind_busy

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        assert bind_busy("127.0.0.1", port) is True
        assert bind_busy("0.0.0.0", port) is True


def test_unexpected_bind_error_is_not_an_occupied_port(monkeypatch):
    from core.runtime.local_service_ports import bind_busy

    @contextmanager
    def denied(*_args):
        class Socket:
            def setsockopt(self, *_args):
                pass

            def bind(self, *_args):
                raise OSError(errno.EACCES, "test refusal")
        yield Socket()

    monkeypatch.setattr(socket, "socket", denied)
    with pytest.raises(OSError, match="test refusal"):
        bind_busy("127.0.0.1", 8890)
