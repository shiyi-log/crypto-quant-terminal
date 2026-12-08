"""一键启动在修改服务状态前准备所需的前端产物。"""

from io import BytesIO
from types import SimpleNamespace

import pytest

from core.runtime import manage
from core.runtime.serve_web import Handler
from core.runtime.service_state import desired_state, set_desired


def _spec(name):
    return SimpleNamespace(name=name)


def _write_build(root, relative_path, config_name):
    dist = root / relative_path
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("可部署前端", encoding="utf-8")
    (dist / config_name).write_text(
        'window.config={"VITE_GLOB_API_URL":"http://build-host/api"}', encoding="utf-8"
    )
    return dist


@pytest.mark.parametrize("source", ["web-dist", "vben/apps/web-antd/dist"])
@pytest.mark.parametrize("config_name", ["_app.config.js", "_app-config-test.js"])
def test_start_stages_prebuilt_web_before_the_first_child(tmp_path, monkeypatch, source, config_name):
    dist = _write_build(tmp_path, source, config_name)
    calls = []

    def start_service(spec, root):
        assert (root / "web/index.html").read_text(encoding="utf-8") == "可部署前端"
        assert '"VITE_GLOB_API_URL":"/api"' in (
            root / "web" / config_name
        ).read_text(encoding="utf-8")
        calls.append(spec.name)
        return True

    monkeypatch.delenv("API_URL", raising=False)
    monkeypatch.setattr(manage, "start_service", start_service)
    assert manage.run_lifecycle("start", [_spec("api"), _spec("web")], tmp_path) == 0
    assert calls == ["api", "web"]
    assert "http://build-host/api" in (dist / config_name).read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["/_app.config.js?v=5.7.0-abc", "/_app-config-test.js"])
def test_runtime_config_is_not_cached_after_local_api_changes(path):
    request = Handler.__new__(Handler)
    request.path = path
    request.command = "GET"
    request.request_version = "HTTP/1.1"
    request.wfile = BytesIO()

    request.end_headers()

    assert b"Cache-Control: no-store" in request.wfile.getvalue()


def test_restart_without_web_build_preserves_current_service_state(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(manage, "ensure_local_postgres", lambda *args: events.append("database"))
    monkeypatch.setattr(manage, "stop_service", lambda *args: events.append("stop") or True)
    monkeypatch.setattr(manage, "start_service", lambda *args: events.append("start") or True)
    set_desired(tmp_path, ["api", "auth", "web"], "running")
    before = {name: desired_state(tmp_path, name) for name in ("api", "auth", "web")}

    with pytest.raises(RuntimeError, match=r"先执行 uv run python run\.py build"):
        manage.run_lifecycle("restart", [_spec("api"), _spec("auth"), _spec("web")], tmp_path)

    assert not events
    assert {name: desired_state(tmp_path, name) for name in before} == before
