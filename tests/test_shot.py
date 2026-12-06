"""Screen capture uses the currently owned web endpoint for auto-login."""

import sys
from types import SimpleNamespace

import pytest

import shot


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
    monkeypatch.setitem(sys.modules, 'local_service_ports', SimpleNamespace(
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
    monkeypatch.setitem(sys.modules, 'local_service_ports', SimpleNamespace(active_port=lambda *_: None))
    monkeypatch.setattr(sys, 'argv', ['shot.py'])

    async def no_browser(*_):
        pytest.fail('unavailable managed frontend must not launch a browser')

    monkeypatch.setattr(shot, 'run', no_browser)
    with pytest.raises(SystemExit) as done:
        shot.main()
    assert done.value.code == 2
    assert 'manage.py status' in capsys.readouterr().err


def test_auto_login_uses_owned_auth_only_for_the_current_frontend(monkeypatch):
    ports = {'web': 8941, 'auth': 8962}
    monkeypatch.setitem(sys.modules, 'local_service_ports', SimpleNamespace(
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
