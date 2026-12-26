"""仅监听本机的量化终端静态站点和同源 API 代理。"""

import argparse
import asyncio
import base64
import hashlib
import re
from pathlib import Path

import aiohttp
import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from apps.local_read import PRIVATE_ENDPOINTS, read_token

_PAGES = {
    "overview",
    "account",
    "universe",
    "signals",
    "portfolio",
    "positions",
    "orders",
    "fills",
    "fees",
    "risk",
    "reconciliation",
    "strategies",
    "runs",
    "modes",
    "settings",
    "health",
}
_ROUTES = {"/", "/quant", *(f"/quant/{name}" for name in _PAGES)}
_SETTINGS = {"/api/v1/settings/demo", "/api/v1/settings/demo/test"}
_PRIVATE = {f"/api/v1/{name}" for name in PRIVATE_ENDPOINTS}
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


async def forward_api(method: str, path: str, headers: dict[str, str], body: bytes) -> Response:
    # 上游固定为本机 API，不转发 Cookie、浏览器认证头或上游重定向。
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=52)) as client:
            async with client.request(
                method,
                f"http://127.0.0.1:8890{path}",
                data=body or None,
                headers=headers,
                allow_redirects=False,
            ) as reply:
                if 300 <= reply.status < 400:
                    return Response(status_code=502)
                return Response(
                    await reply.read(), status_code=reply.status, media_type="application/json"
                )
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return Response(status_code=502)


def _same_origin(request: Request, host: str) -> bool:
    headers = request.headers
    names = ("origin", "referer", "sec-fetch-site")
    if any(len(headers.getlist(key)) > 1 for key in names):
        return False
    origin, referer, site = (headers.get(name) for name in names)
    local = f"http://{host}"
    return (
        any((origin, referer, site))
        and (origin is None or origin == local)
        and (referer is None or referer.startswith(local + "/"))
        and (site is None or site == "same-origin")
    )


def create_web(directory: Path, *, port: int, token: str | None, forward=forward_api) -> Starlette:
    static = StaticFiles(directory=directory)
    # Vben 构建时注入首屏主题脚本，仅允许该脚本的内容摘要。
    csp = _CSP
    html = (directory / "index.html").read_text(encoding="utf-8")
    theme = re.search(r'<script data-app-loading="inject-js">([^<]+)</script>', html)
    if theme:
        digest = base64.b64encode(hashlib.sha256(theme[1].encode()).digest()).decode()
        csp = csp.replace("script-src 'self'", f"script-src 'self' 'sha256-{digest}'")

    async def proxy(request: Request, path: str, host: str) -> Response:
        if request.scope["raw_path"] != path.encode() or request.scope["query_string"]:
            raise HTTPException(400)
        if not re.fullmatch(r"/api/v1/[a-z]+", path) and path not in _SETTINGS:
            raise HTTPException(404)
        if request.method != "GET" and not (request.method == "POST" and path in _SETTINGS):
            raise HTTPException(405)
        if "authorization" in request.headers:
            raise HTTPException(403)
        if (path in _PRIVATE or path in _SETTINGS) and not _same_origin(request, host):
            raise HTTPException(403)
        headers = {"Accept": "application/json"}
        if path in _PRIVATE:
            if not token:
                return Response(
                    '{"detail":{"code":"private_read_auth_not_configured"}}',
                    status_code=503,
                    media_type="application/json",
                )
            headers["Authorization"] = f"Bearer {token}"
        body = b""
        if request.method == "POST":
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise HTTPException(415)
            headers["Content-Type"] = "application/json"
            body = await request.body()
        return await forward(request.method, path, headers, body)

    async def serve(request: Request) -> Response:
        hosts = request.headers.getlist("host")
        if (
            not request.client
            or request.client.host != "127.0.0.1"
            or len(hosts) != 1
            or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}
        ):
            raise HTTPException(403)
        path = request.scope["path"]
        if path.startswith("/api/"):
            response = await proxy(request, path, hosts[0])
        else:
            # 仅已注册的 Vue 路由回退到入口，保留不存在的文件和 API 的 404。
            target = (
                "index.html"
                if path.removesuffix("/") in _ROUTES or path == "/"
                else path.lstrip("/")
            )
            if any(part.startswith(".") for part in target.split("/")):
                raise HTTPException(404)
            response = await static.get_response(target, request.scope)
            response.headers["Content-Security-Policy"] = csp
            response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return Starlette(routes=[Route("/{path:path}", serve, methods=["GET", "HEAD", "POST"])])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8888)
    parser.add_argument("--dir", type=Path, default=Path(__file__).resolve().parent / "web")
    args = parser.parse_args()
    uvicorn.run(
        create_web(args.dir, port=args.port, token=read_token()),
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
    )
