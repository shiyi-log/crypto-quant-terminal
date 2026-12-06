"""Managed proxy contracts without real credentials, listeners or databases."""

import asyncio
from email.message import Message
from http.client import HTTPConnection, HTTPResponse
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from core.market.market_live import MarketLiveService
from core.runtime import serve_web


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def managed(monkeypatch, tmp_path):
    endpoints = {}
    resolver = ModuleType("core.runtime.local_service_ports")
    resolver.active_port = lambda root, name, default=None: endpoints.get(name, default)
    monkeypatch.setitem(sys.modules, "core.runtime.local_service_ports", resolver)
    monkeypatch.setenv("QUANT_MANAGED_PORTS", "1")
    monkeypatch.setenv("QUANT_AUTH_DIR", str(tmp_path / "auth"))
    monkeypatch.delenv("QUANT_LIVE_WS_URL", raising=False)
    monkeypatch.setattr("core.runtime.runtime_config.load_environment", lambda: None)
    spec = importlib.util.spec_from_file_location("managed_ports_auth_test", ROOT / "core" / "api" / "auth_service.py")
    auth = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(auth)
    monkeypatch.setattr(auth, "verify_token", lambda value: "synthetic-user" if value else None)
    monkeypatch.setattr(auth, "ft_credentials", lambda: ("synthetic-user", "synthetic-password"))
    monkeypatch.setattr(auth, "_load_json", lambda *_: {"api_server": {"ws_token": "demo-ws-token"}})
    return auth, endpoints


def auth_request(auth, path, *, method="GET", origin=None):
    handler = object.__new__(auth.Handler)
    handler.path, handler.command = path, method
    handler.headers = Message()
    handler.headers["Authorization"] = "Bearer test-only-session"
    if origin:
        handler.headers["Origin"] = origin
    handler.client_address = ("127.0.0.1", 1234)
    handler._send = lambda status, payload=None, **other: (status, payload or other.get("raw"))
    handler._read_body = lambda: b""
    return handler


def test_static_proxy_resolves_changed_auth_port_and_stops_on_missing_mapping(managed, monkeypatch):
    _, endpoints = managed
    endpoints["auth"] = 8970
    handler = object.__new__(serve_web.Handler)
    handler.path = "/auth/me?sample=1"
    handler.headers = {"Authorization": "Bearer test-only-session"}
    handler.wfile = Mock()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.send_error = Mock()
    response = Mock(status=200)
    response.getheaders.return_value = []
    response.read.return_value = b'{"username":"test"}'
    connection = Mock(spec=HTTPConnection)
    connection.getresponse.return_value = response
    connect = Mock(return_value=connection)
    monkeypatch.setattr(serve_web.http.client, "HTTPConnection", connect)

    assert handler._proxy("GET") is True
    connect.assert_called_once_with("127.0.0.1", 8970, timeout=30)
    connection.request.assert_called_once_with("GET", "/auth/me?sample=1", body=None, headers={
        "Authorization": "Bearer test-only-session", "Host": "127.0.0.1:8970",
    })
    connect.reset_mock()
    del endpoints["auth"]
    assert handler._proxy("GET") is True
    assert handler.send_error.call_args.args[0] == 503
    connect.assert_not_called()


def static_request(directory, method, path, body=b""):
    handler = object.__new__(serve_web.Handler)
    handler.directory = str(directory)
    handler.client_address = ("127.0.0.1", 1234)
    headers = (
        f"{method} {path} HTTP/1.1\r\n"
        "Host: 127.0.0.1:8999\r\n"
        "Authorization: Bearer test-only-session\r\n"
    )
    if body:
        headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    handler.rfile = BytesIO(headers.encode() + b"\r\n" + body)
    handler.wfile = BytesIO()
    handler.handle_one_request()
    handler.wfile.seek(0)
    response = HTTPResponse(Mock(makefile=Mock(return_value=handler.wfile)), method=method)
    response.begin()
    return response


@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", "/run_progress.json?t=1234", b""),
    ("PATCH", "/api/web/v1/backtest/history/test%20run?show=1", b'{"notes":"updated"}'),
])
def test_static_same_origin_proxy_uses_current_auth(managed, monkeypatch, tmp_path, method, path, body):
    _, endpoints = managed
    endpoints["auth"] = 8970
    reply = Mock(status=200)
    reply.getheaders.return_value = [("Cache-Control", "no-store")]
    reply.read.return_value = b'{"ok":true}'
    connection = Mock(spec=HTTPConnection)
    connection.getresponse.return_value = reply
    connect = Mock(return_value=connection)
    monkeypatch.setattr(serve_web.http.client, "HTTPConnection", connect)

    response = static_request(tmp_path, method, path, body)
    assert response.status == 200
    assert response.read() == b'{"ok":true}'
    assert response.headers.get_all("Cache-Control") == ["no-store"]
    headers = {"Host": "127.0.0.1:8970", "Authorization": "Bearer test-only-session"}
    if body:
        headers["Content-Type"] = "application/json"
    connect.assert_called_once_with("127.0.0.1", 8970, timeout=30)
    connection.request.assert_called_once_with(method, path, body=body or None, headers=headers)

    connect.reset_mock()
    del endpoints["auth"]
    response = static_request(tmp_path, method, path, body)
    assert response.status == 503
    assert response.headers.get_all("Cache-Control") == ["no-store"]
    connect.assert_not_called()


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/run_progress.json/extra?t=1234"),
    ("HEAD", "/run_progress.json"),
    ("POST", "/run_progress.json"),
])
def test_static_same_origin_proxy_leaves_other_progress_requests_local(
    managed, monkeypatch, tmp_path, method, path,
):
    _, endpoints = managed
    endpoints["auth"] = 8970
    connect = Mock()
    monkeypatch.setattr(serve_web.http.client, "HTTPConnection", connect)

    assert static_request(tmp_path, method, path).status == 404
    connect.assert_not_called()


def test_static_proxy_does_not_retry_if_auth_moves_during_connect(managed, monkeypatch):
    _, endpoints = managed
    endpoints["auth"] = 8970
    handler = object.__new__(serve_web.Handler)
    handler.path = "/auth/me"
    handler.headers = {"Authorization": "Bearer test-only-session"}
    handler.send_error = Mock()
    connection = Mock(spec=HTTPConnection)
    connection.request.side_effect = ConnectionRefusedError
    connect = Mock(return_value=connection)
    monkeypatch.setattr(serve_web.http.client, "HTTPConnection", connect)

    assert handler._proxy("GET") is True
    connect.assert_called_once_with("127.0.0.1", 8970, timeout=30)
    assert handler.send_error.call_args.args[0] == 502
    connection.close.assert_called_once()


def test_proxy_reauthenticates_after_port_change_and_never_crosses_service_caches(managed, monkeypatch):
    auth, endpoints = managed
    endpoints.update(api=8972, webserver=8973)
    requests = []

    def respond(req, timeout):
        requests.append((req.full_url, req.headers["Authorization"], timeout))
        # Each spy represents an independent synthetic Freqtrade instance.
        token = {
            "127.0.0.1:8972": "old-api-token", "127.0.0.1:8973": "web-token",
            "127.0.0.1:8975": "new-api-token",
        }.get(req.host, "unexpected-legacy-host")
        response = Mock(status=200, headers={})
        response.read.return_value = json.dumps({"access_token": token}).encode()
        response.__enter__ = lambda _: response
        response.__exit__ = lambda *_: None
        return response

    monkeypatch.setattr(auth._managed_opener, "open", respond)
    assert auth_request(auth, "/api/v1/ping").do_GET()[0] == 200
    assert auth_request(auth, "/api/web/v1/ping").do_GET()[0] == 200
    endpoints["api"] = 8975
    assert auth_request(auth, "/api/v1/ping").do_GET()[0] == 200
    assert [(url, credential.split()[0] if timeout == 10 else credential) for url, credential, timeout in requests] == [
        ("http://127.0.0.1:8972/api/v1/token/login", "Basic"),
        ("http://127.0.0.1:8972/api/v1/ping", "Bearer old-api-token"),
        ("http://127.0.0.1:8973/api/v1/token/login", "Basic"),
        ("http://127.0.0.1:8973/api/v1/ping", "Bearer web-token"),
        ("http://127.0.0.1:8975/api/v1/token/login", "Basic"),
        ("http://127.0.0.1:8975/api/v1/ping", "Bearer new-api-token"),
    ]
    requests.clear()
    del endpoints["api"]
    assert auth_request(auth, "/api/v1/ping").do_GET()[0] == 503
    assert requests == []


def test_moved_trade_api_still_enforces_real_orders_gate(managed, monkeypatch):
    auth, endpoints = managed
    endpoints["api"] = 8972
    gates = Mock()
    gates.is_enabled.return_value = False
    monkeypatch.setattr(auth, "get_gate_registry", lambda: gates)
    upstream = Mock()
    monkeypatch.setattr(auth._managed_opener, "open", upstream)
    assert auth_request(auth, "/api/v1/forceexit", method="POST").do_POST()[0] == 403
    upstream.assert_not_called()


def test_current_web_socket_ads_and_cors_follow_only_verified_ports(managed):
    auth, endpoints = managed
    endpoints.update(api=8972, web=8999)
    assert auth_request(auth, "/api/ws-token").do_GET() == (200, {
        "available": True, "ws_url": "ws://127.0.0.1:8972/api/v1/message/ws?token=demo-ws-token",
    })
    endpoints["market-live"] = 8971
    assert auth_request(auth, "/api/locals/market-stream-info").do_GET() == (
        200, {"url": "ws://127.0.0.1:8971/ws/market"},
    )
    del endpoints["api"], endpoints["market-live"]
    assert auth_request(auth, "/api/ws-token").do_GET() == (200, {"available": False, "ws_url": ""})
    assert auth_request(auth, "/api/locals/market-stream-info").do_GET()[0] == 503

    def cors(origin):
        handler = auth_request(auth, "/auth/me", origin=origin)
        headers = {}
        handler.send_header = headers.__setitem__
        handler._cors()
        return headers.get("Access-Control-Allow-Origin")

    assert cors("http://127.0.0.1:8999") == "http://127.0.0.1:8999"
    assert cors("http://127.0.0.1:8888") is None
    assert cors("http://127.0.0.1:9000") is None
    endpoints["web"] = 9000
    assert cors("http://127.0.0.1:8999") is None
    assert cors("http://localhost:9000") == "http://localhost:9000"


def test_market_handshake_rereads_web_origin_after_move(managed):
    auth, endpoints = managed

    async def check():
        service = MarketLiveService(verifier=auth.verify_token, allowed_origins=auth.browser_origins)

        def request(port):
            # 400 means the request reached query validation after the Origin
            # check. This requires neither a WebSocket upgrade nor a token.
            return make_mocked_request("GET", "/ws/market?unsupported=1", headers={
                "Origin": f"http://127.0.0.1:{port}",
            })

        endpoints["web"] = 8999
        with pytest.raises(web.HTTPBadRequest):
            await service.websocket(request(8999))

        endpoints["web"] = 9000
        with pytest.raises(web.HTTPForbidden):
            await service.websocket(request(8999))
        with pytest.raises(web.HTTPBadRequest):
            await service.websocket(request(9000))

    asyncio.run(check())
