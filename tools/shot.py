#!/usr/bin/env python3
"""
页面截图工具（基于 Chrome DevTools Protocol）

通过 CDP 打开页面、等待渲染并截图。

用法：
    python run.py shot login            # 截登录页（默认）
    python run.py shot market --wait 8  # 截当前托管前端的只读行情页
"""

import argparse
import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

# 默认输出和服务登记仍锚定仓库根，不受启动目录影响。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def service_origin(name):
    from core.runtime.local_service_ports import active_port

    port = active_port(Path(ROOT), name)
    return f"http://127.0.0.1:{port}" if port is not None else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
]


@dataclass(frozen=True)
class ShotPage:
    key: str
    title: str
    route: str
    needs_login: bool


PAGES = (
    ShotPage("login", "登录", "/login", False),
    ShotPage("market", "市场行情", "/market", True),
)
RETIRED_PAGE_KEYS = frozenset({
    "desk-preview", "research-preview", "governance-preview", "orderflow-stats",
    "overview", "positions", "tasks", "live", "pairlist", "backtest",
    "logs", "security", "detail", "research", "iteration", "ops", "data",
})


def explicit_page(route: str) -> ShotPage:
    path = route.split("?", 1)[0].split("#", 1)[0]
    page = next((page for page in PAGES if page.route == path), None)
    if page is None:
        raise ValueError("路由未在当前前端开放，请使用 /login 或 /market")
    # 路由查询不得进入文件名或输出日志。
    digest = hashlib.sha256(route.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]
    return ShotPage(f"route-{digest}", page.title, route, page.needs_login)


def find_chrome():
    for c in CHROME_CANDIDATES:
        if os.access(c, os.X_OK):
            return c
    return None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_debugger(port, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1):
                return True
        except Exception:
            time.sleep(0.3)
    return False


def page_ws_url(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
        targets = json.load(r)
    pages = [t for t in targets if t.get("type") == "page"]
    return pages[0]["webSocketDebuggerUrl"] if pages else None


async def capture(ws_url, url, out_path, width, height, wait_s, token=None, token_origin=None):
    import websockets

    async with websockets.connect(ws_url, max_size=200 * 1024 * 1024) as ws:
        async def cmd(mid, method, params=None):
            await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == mid:
                    return msg

        await cmd(1, "Page.enable")
        # 先离开当前文档，避免切换 hash 时继续复用内存中的会话。
        await cmd(20, "Page.navigate", {"url": "about:blank"})
        await cmd(2, "Page.navigate", {"url": url})

        try:
            if token and token_origin:
                # 临时浏览器只在已核实的前端同源页写入标签页会话。
                await asyncio.sleep(3)
                if token_origin != service_origin("web"):
                    raise RuntimeError("前端地址已变化，无法继续截图")
                result = await cmd(10, "Runtime.evaluate", {
                    "expression": "location.origin === %s && !sessionStorage.setItem('quant-terminal.session.v1', %s)"
                                  % (json.dumps(token_origin), json.dumps(token)),
                    "returnByValue": True,
                })
                if result.get("result", {}).get("result", {}).get("value") is not True:
                    raise RuntimeError("无法建立行情截图会话")
                await cmd(11, "Page.reload", {})
            await asyncio.sleep(wait_s)
            if token:
                result = await cmd(12, "Runtime.evaluate", {
                    "expression": "Boolean(document.querySelector('#market-title'))",
                    "returnByValue": True,
                })
                if result.get("result", {}).get("result", {}).get("value") is not True:
                    raise RuntimeError("行情页未加载，无法截图")

            res = await cmd(3, "Page.captureScreenshot", {
                "format": "png", "fromSurface": True,
            })
            data = res.get("result", {}).get("data")
            if not data:
                raise RuntimeError("Chrome 未返回截图数据")
            with open(out_path, "wb") as f:
                f.write(base64.b64decode(data))
            return os.path.getsize(out_path)
        finally:
            if token and token_origin:
                # 清理临时会话，避免同一浏览器随后截取登录页时被重定向。
                await cmd(13, "Runtime.evaluate", {
                    "expression": "location.origin === %s && !sessionStorage.removeItem('quant-terminal.session.v1')"
                                  % json.dumps(token_origin),
                })


async def run(pages: tuple[ShotPage, ...], args: argparse.Namespace) -> int:
    token = None
    if any(page.needs_login for page in pages):
        token = fetch_token(args.fe) if args.auto_login else None
        if not token:
            print("无法取得只读行情的本机会话，请检查当前认证服务")
            return 1
    chrome = find_chrome()
    if not chrome:
        print("❌ 未找到 Chrome/Chromium")
        return 1

    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    port = free_port()
    profile = tempfile.mkdtemp(prefix="shot-profile-")

    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            f"--window-size={args.width},{args.height}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    rc = 0
    try:
        if not wait_debugger(port):
            print("❌ Chrome 调试端口未就绪")
            return 1

        for page in pages:
            url = f"{args.fe}/#{page.route}"
            out = os.path.join(out_dir, f"{page.key}.png")
            try:
                ws_url = page_ws_url(port)
                if not ws_url:
                    print(f"  ❌ {page.key:<10} 无法获取调试目标，请确认 Chrome 调试会话仍在运行")
                    rc = 1
                    continue
                page_token = token if page.needs_login else None
                size = await capture(ws_url, url, out, args.width, args.height,
                                     args.wait, token=page_token, token_origin=args.fe if page_token else None)
                print(f"  ✅ {page.key:<10} ({page.title})  {size // 1024} KB")
            except Exception as exc:
                # 浏览器或文件异常可能带入原始 URL，只用异常类型辅助排查。
                print(f"  ❌ {page.key:<10} ({page.title}) 截图失败（{type(exc).__name__}），请检查页面和输出目录后重试")
                rc = 1
    finally:
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)

    print(f"\n输出目录: {out_dir}")
    return rc


def fetch_token(frontend="http://127.0.0.1:8888"):
    """仅为已核实的前端向当前认证代理请求自动登录令牌。"""
    try:
        if frontend != service_origin("web"):
            return None
        auth = service_origin("auth")
        if auth is None:
            return None
        req = urllib.request.Request(
            f"{auth}/auth/auto-login", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=10) as r:
            return json.load(r).get("access_token")
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    keys = ", ".join(page.key for page in PAGES)
    ap.add_argument("pages", nargs="*", help=f"预设（{keys}）或 / 开头的前端路由；留空则截登录页")
    ap.add_argument("--fe", default=os.environ.get("FE"), help="截图地址，默认使用当前托管前端")
    ap.add_argument("--out", default=os.path.join(ROOT, "shots"))
    ap.add_argument("--width", type=int, default=1600)
    ap.add_argument("--height", type=int, default=1000)
    ap.add_argument("--wait", type=float, default=8.0, help="每页等待秒数")
    args = ap.parse_args()

    presets = {page.key: page for page in PAGES}
    picked = []
    for key in args.pages:
        if key in presets:
            picked.append(presets[key])
        elif key.startswith("/"):
            try:
                picked.append(explicit_page(key))
            except ValueError as exc:
                ap.error(str(exc))
        elif key in RETIRED_PAGE_KEYS:
            ap.error(f"截图预设 {key!r} 已退役。请使用 {keys} 或指定 / 开头的前端路由")
        else:
            ap.error(f"未知截图预设。请使用 {keys} 或指定 / 开头的前端路由")

    current_frontend = service_origin("web")
    args.fe = args.fe.rstrip("/") if args.fe else current_frontend
    if not args.fe:
        ap.error("未找到已核实的托管前端；请查看 run.py status，或用 --fe 指定截图地址")
    args.auto_login = args.fe == current_frontend

    requested = tuple(picked) or (PAGES[0],)
    if any(page.needs_login for page in requested) and not args.auto_login:
        ap.error("行情截图仅支持当前托管前端")
    sys.exit(asyncio.run(run(requested, args)))


if __name__ == "__main__":
    main()
