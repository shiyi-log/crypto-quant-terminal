#!/usr/bin/env python3
"""
页面截图工具（基于 Chrome DevTools Protocol）

为什么不用 chrome --screenshot：
  它依赖 --virtual-time-budget 判断"页面加载完成"，而本项目的页面有
  setInterval 轮询 + ECharts 动画，虚拟时间永远不会耗尽，命令会一直挂着。

CDP 方案改为「导航 → 真实等待 N 秒 → 主动截图」，时机完全可控。

用法:
    python3 -m tools.shot                           # 截默认预设
    python3 -m tools.shot desk-preview              # 截公开演示
    python3 -m tools.shot orderflow-stats --wait 8   # 截登录后的订单流统计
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


# 显式区分固定样本演示与登录后的真实查询，不从预设名推导旧 /quant 路由。
PAGES = (
    ShotPage("desk-preview", "交易台演示", "/quant/demo-preview?preview=desk&workspace=desk", False),
    ShotPage("research-preview", "策略研究演示", "/quant/demo-preview?preview=research&workspace=research", False),
    ShotPage("governance-preview", "运维治理演示", "/quant/demo-preview?preview=governance&workspace=operations", False),
    ShotPage("orderflow-stats", "订单流统计", "/market/orderflow-stats", True),
)

# 旧业务截图预设已退役；其中部分浏览器别名仍保留为公开演示，不改变它们的路由合同。
RETIRED_PAGE_KEYS = frozenset({
    "overview", "positions", "market", "tasks", "live", "pairlist", "backtest",
    "logs", "security", "detail", "research", "iteration", "ops", "data",
})


def explicit_page(route: str) -> ShotPage:
    path = route.split("?", 1)[0].split("#", 1)[0]
    # 路径段也可能是业务标识，只显示已知固定路径；用短摘要区分同一路径的查询变体。
    known_routes = {
        "/quant/demo-preview": "演示",
        "/market/orderflow-stats": "订单流统计",
        "/profile": "个人资料",
    }
    digest = hashlib.sha256(route.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]
    title = known_routes.get(path, "自定义路由")
    return ShotPage(f"route-{digest}", title, route, path != "/quant/demo-preview")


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
        await cmd(2, "Page.navigate", {"url": url})

        if token and token_origin:
            # localStorage 按 origin 隔离 —— 必须先导航到目标 origin 才能注入
            await asyncio.sleep(3)
            if token_origin == service_origin("web"):
                result = await cmd(10, "Runtime.evaluate", {
                    "expression": "location.origin === %s && !localStorage.setItem('ft_access_token', %s)"
                                  % (json.dumps(token_origin), json.dumps(token)),
                    "returnByValue": True,
                })
                if result.get("result", {}).get("result", {}).get("value") is True:
                    await cmd(11, "Page.reload", {})
            await asyncio.sleep(wait_s)
        else:
            # 真实等待：让自动登录、接口请求、图表渲染都完成
            await asyncio.sleep(wait_s)

        res = await cmd(3, "Page.captureScreenshot", {
            "format": "png", "fromSurface": True,
        })
        data = res.get("result", {}).get("data")
        if not data:
            raise RuntimeError("Chrome 未返回截图数据")
        with open(out_path, "wb") as f:
            f.write(base64.b64decode(data))
        return os.path.getsize(out_path)


async def run(pages: tuple[ShotPage, ...], args: argparse.Namespace) -> int:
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

        # 公开预设不需要令牌；其余页面仍只对已核实的托管前端启用自动登录。
        token = None
        if any(page.needs_login for page in pages):
            token = fetch_token(args.fe) if args.auto_login else None
            if token:
                print("  🔑 已取得自动登录令牌")
            else:
                print("  ⚠ 未取得令牌，页面可能停在登录页")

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


async def inject_token(ws_url, token):
    """通过 CDP 把 token 写进 localStorage（避免每次都要手动登录）"""
    import websockets
    async with websockets.connect(ws_url, max_size=50 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"id": 9001, "method": "Runtime.evaluate",
                                  "params": {"expression":
                                             "localStorage.setItem('ft_access_token', %s); 'ok'"
                                             % json.dumps(token)}}))
        await asyncio.wait_for(ws.recv(), timeout=10)


def main():
    ap = argparse.ArgumentParser()
    keys = ", ".join(page.key for page in PAGES)
    ap.add_argument("pages", nargs="*", help=f"预设（{keys}）或 / 开头的前端路由；留空则截全部预设")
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
            picked.append(explicit_page(key))
        elif key in RETIRED_PAGE_KEYS:
            ap.error(f"截图预设 {key!r} 已退役。请使用 {keys} 或指定 / 开头的前端路由")
        else:
            ap.error(f"未知截图预设。请使用 {keys} 或指定 / 开头的前端路由")

    current_frontend = service_origin("web")
    args.fe = args.fe.rstrip("/") if args.fe else current_frontend
    if not args.fe:
        ap.error("未找到已核实的托管前端；请查看 manage.py status，或用 --fe 指定截图地址")
    args.auto_login = args.fe == current_frontend

    sys.exit(asyncio.run(run(tuple(picked) or PAGES, args)))


if __name__ == "__main__":
    main()
