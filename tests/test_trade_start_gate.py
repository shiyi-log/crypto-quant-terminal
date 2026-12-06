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


def _trade_command(*configurations, dry_run=False, strategy='TrendFollowing'):
    from shlex import join

    arguments = ['python', '-m', 'freqtrade', 'trade']
    for config in configurations:
        arguments.extend(('--config', str(config)))
    arguments.extend(('--strategy', strategy))
    if dry_run:
        arguments.append('--dry-run')
    return join(arguments)


@pytest.mark.parametrize('dry_run', [True, False])
def test_strict_trade_identity_uses_effective_mode_without_a_pinned_spec(trade_spec, dry_run):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': dry_run})
    _write(trade_spec, 'config_api_access_log.json', {})
    configs = ('user_data/config_trend_live.json', 'config_api_access_log.json')
    current = _trade_command(*configs, dry_run=dry_run)
    legacy = _trade_command(*configs, dry_run=not dry_run)
    assert manage.matches_process(trade_spec, current, trade_spec.cwd, allow_legacy=False)
    assert not manage.matches_process(trade_spec, legacy, trade_spec.cwd, allow_legacy=False)
    assert manage.matches_process(trade_spec, legacy, trade_spec.cwd, allow_legacy=True)


@pytest.mark.parametrize('changed', ['missing', 'reversed', 'outside', 'extra', 'strategy'])
def test_pinned_paper_identity_requires_ordered_configs_and_expected_strategy(trade_spec, changed):
    from dataclasses import replace

    pinned = replace(trade_spec, command=(*trade_spec.command, '--dry-run'))
    configs = ['user_data/config_trend_live.json', 'config_api_access_log.json']
    strategy = 'TrendFollowing'
    if changed == 'missing':
        configs.pop()
    elif changed == 'reversed':
        configs.reverse()
    elif changed == 'outside':
        configs[1] = trade_spec.cwd.parent / 'other/config_api_access_log.json'
    elif changed == 'extra':
        configs.append('anything_else.json')
    else:
        strategy = 'DifferentStrategy'
    command = _trade_command(*configs, dry_run=True, strategy=strategy)
    assert not manage.matches_process(pinned, command, trade_spec.cwd, allow_legacy=False)
    assert manage.matches_process(pinned, command, trade_spec.cwd, allow_legacy=True) is (changed == 'missing')


def test_strict_trade_identity_refuses_current_reuse_when_mode_is_unknown(trade_spec):
    configs = ('user_data/config_trend_live.json', 'config_api_access_log.json')
    command = _trade_command(*configs, dry_run=True)
    assert not manage.matches_process(trade_spec, command, trade_spec.cwd, allow_legacy=False)
    assert manage.matches_process(trade_spec, command, trade_spec.cwd, allow_legacy=True)
    assert not manage.matches_process(trade_spec, command, trade_spec.cwd.parent, allow_legacy=True)


@pytest.mark.parametrize('existing', ['same_trade', 'other_workspace', 'other_trade', 'webserver'])
def test_spawn_rejects_same_checkout_trade_with_same_primary_config_and_other_overlay(
        trade_spec, monkeypatch, existing):
    _write(trade_spec, 'user_data/config_trend_live.json', {'dry_run': True})
    _write(trade_spec, 'config_api_access_log.json', {})
    primary = ('user_data/other_trader.json' if existing == 'other_trade'
               else 'user_data/config_trend_live.json')
    command = _trade_command(primary, 'config_other_port.json', dry_run=True)
    if existing == 'webserver':
        command = command.replace('freqtrade trade', 'freqtrade webserver')
    pid = 73
    cwd = trade_spec.cwd.parent / 'other/bot' if existing == 'other_workspace' else trade_spec.cwd
    monkeypatch.setattr(manage, 'process_commands', lambda: {pid: command})
    monkeypatch.setattr(manage, 'process_cwd', lambda _pid: cwd)
    monkeypatch.setattr(manage.local_service_ports, 'managed_ports_required', lambda: True)
    monkeypatch.setattr(manage, '_adopt_dependencies', lambda *_: None)
    started = []
    monkeypatch.setattr(manage, '_start_listener', lambda *args: started.append(args) or True)

    # 冲突只阻止启动，其他命令不介入该进程。
    assert manage.find_processes(trade_spec) == []
    if existing == 'same_trade':
        with pytest.raises(RuntimeError, match='同一主配置.*73'):
            manage.start_service(trade_spec, trade_spec.cwd.parent)
        assert not started
    else:
        assert manage.start_service(trade_spec, trade_spec.cwd.parent)
        assert len(started) == 1
