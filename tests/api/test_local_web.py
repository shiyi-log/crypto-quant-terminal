"""本机网页、私有只读认证和静态路由回退。"""

import subprocess
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

from apps.api.main import create_app


def test_private_responses_never_cached_and_duplicate_auth_rejected():
    client = TestClient(
        create_app(
            lambda _: {"read_only": True}, private_read_required=True, private_read_token="fixture"
        )
    )
    auth = ("authorization", "Bearer fixture")
    for path in ("/reconciliation", "/api/v1/account"):
        assert client.get(path, headers=[auth]).headers.get("cache-control") == "no-store"
        assert client.get(path, headers=[auth, auth]).status_code == 401


def test_auth_source_explicit_env_overrides_keychain_and_fails_closed(monkeypatch):
    from apps import local_read

    reader = Mock(return_value="local-fixture")
    monkeypatch.setattr(local_read, "_keychain_token", reader)
    monkeypatch.setenv("QUANT_API_READ_TOKEN", "test-token")
    assert local_read.read_token() == "test-token"
    monkeypatch.setenv("QUANT_API_READ_TOKEN", "")
    assert local_read.read_token() is None
    reader.assert_not_called()
    monkeypatch.delenv("QUANT_API_READ_TOKEN")
    assert local_read.read_token() == "local-fixture"
    reader.side_effect = subprocess.TimeoutExpired("security", 5)
    assert local_read.read_token() is None


@pytest.fixture
def web(tmp_path):
    import serve_web

    (tmp_path / "index.html").write_text("<html>terminal</html>")
    (tmp_path / "asset.js").write_text("window.ready=true")
    sent = []

    async def upstream(method, path, headers, body):
        sent.append((method, path, headers))
        return Response(
            "{}",
            status_code=404 if path.endswith("unknown") else 200,
            media_type="application/json",
        )

    client = TestClient(
        serve_web.create_web(tmp_path, port=8888, token="fixture", forward=upstream),
        base_url="http://127.0.0.1:8888",
        client=("127.0.0.1", 50000),
    )
    return client, sent


def test_web_history_preserves_api_and_asset_errors(web):
    client, sent = web
    for path in ("/", "/quant/health", "/quant/health/?a=1", "/quant/reconciliation"):
        page = client.get(path)
        assert page.status_code == 200 and page.text == "<html>terminal</html>"
        assert "no-store" in page.headers["cache-control"]
        assert "script-src 'self'" in page.headers["content-security-policy"]
        assert not client.head(path).content
    assert client.get("/asset.js").text == "window.ready=true"
    for path in ("/quant/bogus", "/quant/no.js", "/js/missing.js", "/api/v1/unknown"):
        assert client.get(path).status_code == 404
    assert all("Authorization" not in request[2] for request in sent)


def test_web_injects_only_for_local_same_origin_private_get(web):
    client, sent = web
    for path in ("account", "portfolio", "risk", "orders", "fills", "fees", "reconciliation"):
        res = client.get(f"/api/v1/{path}", headers={"sec-fetch-site": "same-origin"})
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        assert sent[-1][2]["Authorization"] == "Bearer fixture"
        assert "fixture" not in res.text + str(res.headers)
    sent.clear()
    client.get("/api/v1/health")
    client.post("/api/v1/settings/demo/test", json={}, headers={"origin": "http://127.0.0.1:8888"})
    assert len(sent) == 2 and all("Authorization" not in request[2] for request in sent)


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://example.org"},
        {"referer": "http://127.0.0.1:8888.evil/"},
        {"host": "foreign.test:8888"},
        {"sec-fetch-site": "cross-site"},
        {"authorization": "Bearer other"},
        {"origin": "http://localhost:9001"},
    ],
)
def test_web_rejects_foreign_or_supplied_authorization(web, headers):
    client, sent = web
    reply = client.get("/api/v1/account", headers={"sec-fetch-site": "same-origin", **headers})
    assert reply.status_code == 403
    assert sent == []


def test_web_rejects_ambiguous_requests(web):
    client, sent = web
    assert client.get("/api/v1/account").status_code == 403
    for method, path in (
        ("GET", "account?token=other"),
        ("GET", "%61ccount"),
        ("HEAD", "account"),
        ("POST", "account"),
        ("DELETE", "account"),
    ):
        assert (
            client.request(
                method, f"/api/v1/{path}", headers={"sec-fetch-site": "same-origin"}
            ).status_code
            >= 400
        )
    assert sent == []


def test_local_initialization_is_idempotent_and_never_uses_argv(monkeypatch, capsys):
    from apps import local_read

    monkeypatch.delenv("QUANT_API_READ_TOKEN", raising=False)
    monkeypatch.setattr(local_read.sys, "platform", "darwin")
    saved = []

    def security(argv, **kwargs):
        assert argv[-1] == "-w" and "-U" not in argv and kwargs["capture_output"]
        if argv[1] == "add-generic-password":
            first, second = kwargs["input"].splitlines()
            assert first == second and first not in str(argv)
            saved.append(first)
        elif not saved:
            raise subprocess.CalledProcessError(44, argv)
        return subprocess.CompletedProcess(argv, 0, stdout=saved[0])

    monkeypatch.setattr(local_read.subprocess, "run", security)
    local_read.provision()
    local_read.provision()
    assert len(saved) == 1
    assert local_read.read_token() == saved[0]
    assert capsys.readouterr() == ("", "")


def test_csp_allows_only_the_built_in_theme_script_by_hash(tmp_path):
    import base64
    import hashlib
    import serve_web

    script = "document.documentElement.classList.add('dark');"
    (tmp_path / "index.html").write_text(
        f'<script data-app-loading="inject-js">{script}</script><script>unexpected()</script>'
    )
    site = serve_web.create_web(tmp_path, port=8888, token=None)
    client = TestClient(site, base_url="http://localhost:8888", client=("127.0.0.1", 50000))
    csp = client.get("/quant/health").headers["content-security-policy"]
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'self' 'sha256-{digest}';" in csp
