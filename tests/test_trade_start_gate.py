"""交易启动检查必须使用完整的 Freqtrade 配置优先级。"""

import json

import pytest

from core.runtime import manage


@pytest.fixture
def trade_spec(tmp_path, monkeypatch):
    monkeypatch.delenv('FREQTRADE__DRY_RUN', raising=False)
    spec = manage.services(tmp_path)['api']
    spec.cwd.joinpath('user_data').mkdir(parents=True)
    return spec


def _write(spec, name, data):
    spec.cwd.joinpath(name).write_text(json.dumps(data), encoding='utf-8')


@pytest.mark.parametrize('base, overlay, expected', [(True, False, True), (False, True, False)])
def test_last_config_file_controls_dry_run(trade_spec, base, overlay, expected):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': base})
    _write(trade_spec, 'config_api_access_log.json', {'dry_run': overlay})
    assert manage._service_requests_real_orders(trade_spec) is expected


@pytest.mark.parametrize('value, expected', [('false', True), ('TRUE', False)])
def test_environment_can_override_config(trade_spec, monkeypatch, value, expected):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': expected})
    _write(trade_spec, 'config_api_access_log.json', {})
    monkeypatch.setenv('FREQTRADE__DRY_RUN', value)
    assert manage._service_requests_real_orders(trade_spec) is expected


def test_config_includes_relative_to_the_parent_file(trade_spec):
    _write(trade_spec, 'user_data/config_trend_live.json', {'add_config_files': ['trading.json']})
    _write(trade_spec, 'user_data/trading.json', {'dry_run': True})
    _write(trade_spec, 'config_api_access_log.json', {})
    assert manage._service_requests_real_orders(trade_spec) is False


@pytest.mark.parametrize('invalid', [{}, {'dry_run': 'false'}, {'dry_run': True, 'add_config_files': ['missing']}])
def test_unverifiable_mode_is_rejected(trade_spec, invalid):
    _write(trade_spec, 'user_data/config_trend_live.json', invalid)
    _write(trade_spec, 'config_api_access_log.json', {})
    with pytest.raises(RuntimeError, match='无法确认.*dry_run'):
        manage._service_requests_real_orders(trade_spec)


def test_live_override_cannot_reach_process_start(trade_spec, monkeypatch):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': True})
    _write(trade_spec, 'config_api_access_log.json', {'dry_run': False})
    monkeypatch.setattr(manage, 'gate_enabled', lambda *_: False)

    def must_not_probe(*args, **kwargs):
        pytest.fail('拒绝真实下单前不应查找、复用或拉起交易进程')

    monkeypatch.setattr(manage, 'find_processes', must_not_probe)
    with pytest.raises(RuntimeError, match='真实下单门禁已关闭'):
        manage.start_service(trade_spec)


def test_start_pins_verified_paper_mode_in_the_child_command(trade_spec, monkeypatch):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': True})
    _write(trade_spec, 'config_api_access_log.json', {})
    monkeypatch.setattr(manage, 'find_processes', lambda *a, **kw: [])
    monkeypatch.setattr(manage, '_adopt_dependencies', lambda *_: None)
    monkeypatch.setattr(manage.local_service_ports, 'managed_ports_required', lambda: True)
    commands = []

    def capture(service, root):
        commands.append(service.command)
        return True

    monkeypatch.setattr(manage, '_start_listener', capture)
    assert manage.start_service(trade_spec, trade_spec.cwd.parent)
    assert commands == [(*trade_spec.command, '--dry-run')]
