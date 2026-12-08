"""Screen capture uses the currently owned web endpoint for auto-login."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import shot


@pytest.mark.parametrize(
    'owned_port, override, expected',
    [
        (8941, None, ('http://127.0.0.1:8941', True)),
        (8941, 'http://127.0.0.1:8941/', ('http://127.0.0.1:8941', True)),
        (8941, 'http://127.0.0.1:8888', ('http://127.0.0.1:8888', False)),
        (None, 'https://preview.example.test', ('https://preview.example.test', False)),
    ],
)
def test_screenshot_cli_only_auto_logs_into_current_managed_frontend(monkeypatch, owned_port, override, expected):
    monkeypatch.delenv('FE', raising=False)
    monkeypatch.setitem(sys.modules, 'core.runtime.local_service_ports', SimpleNamespace(
        active_port=lambda root, name, default=None: owned_port if name == 'web' else default,
    ))
    monkeypatch.setattr(sys, 'argv', ['shot.py', *(['--fe', override] if override else [])])
    captured = []

    async def capture_args(_pages, args):
        captured.append((args.fe, getattr(args, 'auto_login', False)))
        return 0

    monkeypatch.setattr(shot, 'run', capture_args)
    with pytest.raises(SystemExit) as done:
        shot.main()
    assert done.value.code == 0
    assert captured == [expected]


def test_screenshot_without_an_owned_frontend_does_not_open_an_assumed_port(monkeypatch, capsys):
    monkeypatch.delenv('FE', raising=False)
    monkeypatch.setitem(sys.modules, 'core.runtime.local_service_ports', SimpleNamespace(active_port=lambda *_: None))
    monkeypatch.setattr(sys, 'argv', ['shot.py'])

    async def no_browser(*_):
        pytest.fail('unavailable managed frontend must not launch a browser')

    monkeypatch.setattr(shot, 'run', no_browser)
    with pytest.raises(SystemExit) as done:
        shot.main()
    assert done.value.code == 2
    assert 'run.py status' in capsys.readouterr().err


def test_auto_login_uses_owned_auth_only_for_the_current_frontend(monkeypatch):
    ports = {'web': 8941, 'auth': 8962}
    monkeypatch.setitem(sys.modules, 'core.runtime.local_service_ports', SimpleNamespace(
        active_port=lambda root, name, default=None: ports.get(name, default),
    ))
    contacted = []

    class SyntheticTransport:
        def open(self, req, *, timeout):
            from contextlib import closing
            from io import BytesIO

            contacted.append((req.full_url, req.get_method()))
            return closing(BytesIO(b'{"access_token":"synthetic-token"}'))

    monkeypatch.setattr(shot.urllib.request, 'build_opener', lambda *_: SyntheticTransport())
    monkeypatch.setattr(shot.urllib.request, 'urlopen', SyntheticTransport().open)
    assert shot.fetch_token() is None  # legacy callers navigate to the old frontend
    assert shot.fetch_token('https://preview.example.test') is None
    assert shot.fetch_token('http://127.0.0.1:8941') == 'synthetic-token'
    ports['auth'] = None
    assert shot.fetch_token('http://127.0.0.1:8941') is None
    assert contacted == [('http://127.0.0.1:8962/auth/auto-login', 'POST')]


@pytest.fixture
def screenshot_cli(monkeypatch, tmp_path):
    origin = 'http://127.0.0.1:8941'
    monkeypatch.delenv('FE', raising=False)
    monkeypatch.setattr(shot, 'service_origin', lambda name: origin if name == 'web' else None)
    monkeypatch.setattr(shot, 'find_chrome', lambda: '/synthetic/chrome')
    monkeypatch.setattr(shot, 'free_port', lambda: 0)
    monkeypatch.setattr(shot, 'wait_debugger', lambda _port: True)
    monkeypatch.setattr(shot, 'page_ws_url', lambda _port: 'synthetic-debugger')
    browser_launches = []
    navigations = []
    logins = []
    filenames = []

    def launch(command, **_options):
        browser_launches.append(command[0])
        return SimpleNamespace(send_signal=lambda _sig: None, wait=lambda *, timeout: 0)

    async def capture(_ws, url, path, _w, _h, _wait, *, token, token_origin):
        navigations.append((url, token, token_origin))
        filenames.append(Path(path).name)
        return 1024

    def fetch_token(frontend):
        logins.append(frontend)
        return 'synthetic-token'

    monkeypatch.setattr(shot.subprocess, 'Popen', launch)
    monkeypatch.setattr(shot, 'capture', capture)
    monkeypatch.setattr(shot, 'fetch_token', fetch_token)

    def invoke(*pages):
        monkeypatch.setattr(sys, 'argv', ['shot.py', *pages, '--out', str(tmp_path)])
        with pytest.raises(SystemExit) as done:
            shot.main()
        return done.value.code

    return SimpleNamespace(
        invoke=invoke, browser_launches=browser_launches, navigations=navigations, logins=logins,
        filenames=filenames,
    )


def test_default_screenshot_is_login_without_authentication(screenshot_cli):
    assert screenshot_cli.invoke() == 0
    origin = 'http://127.0.0.1:8941'
    assert screenshot_cli.navigations == [(origin + '/#/login', None, None)]
    assert screenshot_cli.logins == []


@pytest.mark.parametrize('target', ['login', '/login?variant=mobile'])
def test_public_screenshot_does_not_request_an_auth_token(screenshot_cli, target):
    assert screenshot_cli.invoke(target) == 0
    assert screenshot_cli.logins == []


def test_retired_screenshot_key_fails_before_launch_even_with_valid_pages(screenshot_cli, capsys):
    assert screenshot_cli.invoke('market', 'orderflow-stats') == 2
    message = capsys.readouterr().err
    assert 'orderflow-stats' in message and '已退役' in message
    assert screenshot_cli.browser_launches == []
    assert screenshot_cli.logins == []


def test_screenshot_accepts_an_explicit_hash_route_with_query(screenshot_cli):
    assert screenshot_cli.invoke('/market?tab=settings') == 0
    assert screenshot_cli.navigations == [(
        'http://127.0.0.1:8941/#/market?tab=settings', 'synthetic-token', 'http://127.0.0.1:8941',
    )]


def test_protected_preset_never_forwards_managed_token_to_another_origin(screenshot_cli):
    assert screenshot_cli.invoke('market', '--fe', 'https://preview.example.test') == 2
    assert screenshot_cli.logins == []
    assert screenshot_cli.browser_launches == []


def test_explicit_route_values_reach_browser_without_leaking_to_output(screenshot_cli, capsys):
    route = '/login?record=synthetic-record-identifier&token=synthetic-query-marker#synthetic-fragment'
    second = route.replace('synthetic-query-marker', 'synthetic-second-marker')
    assert screenshot_cli.invoke('login', route, second) == 0
    assert [url for url, _, _ in screenshot_cli.navigations][1:] == [
        'http://127.0.0.1:8941/#' + route, 'http://127.0.0.1:8941/#' + second,
    ]
    preset, first_name, second_name = screenshot_cli.filenames
    assert preset == 'login.png'
    assert first_name != second_name
    output = capsys.readouterr().out
    for marker in ('synthetic-record-identifier', 'synthetic-query-marker',
                   'synthetic-second-marker', 'synthetic-fragment'):
        assert marker not in output
        assert marker not in first_name
        assert marker not in second_name


def test_screenshot_error_only_reports_type_and_next_step(screenshot_cli, monkeypatch, capsys):
    async def fail_capture(*_args, **_kwargs):
        raise OSError('synthetic-capture-details')

    monkeypatch.setattr(shot, 'capture', fail_capture)
    assert screenshot_cli.invoke('login') == 1
    output = capsys.readouterr().out
    assert '截图失败' in output and '请检查' in output and 'OSError' in output
    assert 'synthetic-capture-details' not in output


@pytest.mark.parametrize('route', ['/quant/demo-preview', '/market/orderflow-stats', '/profile', '//other.test/market'])
def test_targets_removed_from_spa_are_rejected_before_launch(screenshot_cli, route):
    assert screenshot_cli.invoke(route) == 2
    assert screenshot_cli.browser_launches == []


def test_market_capture_fails_before_chrome_without_a_local_session(screenshot_cli, monkeypatch):
    monkeypatch.setattr(shot, 'fetch_token', lambda _: None)
    assert screenshot_cli.invoke('market') == 1
    assert screenshot_cli.browser_launches == []
