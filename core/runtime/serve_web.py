"""前端静态服务器（带正确的缓存策略）

职责：为量化平台前端提供 HTTP 静态文件服务，实施差异化缓存头策略，
并将 /api/、/auth/ 等动态路径反向代理到认证服务上游。

为什么不用 python -m http.server：
  index.html 会被浏览器缓存，改了代码后不强制刷新就看不到新版，
  表现就是「登录没反应」—— 因为跑的还是旧的 JS。

策略：
  - .html 与 _app-config*.js  → no-store，每次都取最新
  - /js/ /jse/ /css/ 下的带哈希资源 → 长期缓存（文件名变了自然失效）

用法（通过根启动器）：
  python3 serve_web.py [--port 8888] [--dir ./web]

直接调用：
  python3 -m core.runtime.serve_web [--port 8888] [--dir ./web]
"""

import argparse
import functools
import http.client
import http.server
import os
from pathlib import Path
import sys
import urllib.parse

# 仓库根目录：用于端口注册表查找（resolve 跟随符号链接，始终指向真实仓库）。
ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = ("127.0.0.1", 8890)
PROXY_PREFIXES = ("/api/", "/auth/")

NO_STORE_SUFFIX = (".html",)
NO_STORE_PREFIX = ("_app-config",)


def _is_proxy_path(method: str, path: str) -> bool:
    return path.startswith(PROXY_PREFIXES) or (method == "GET" and path == "/run_progress.json")


class Handler(http.server.SimpleHTTPRequestHandler):
    # 浏览器会预开连接（preconnect），若不设超时，单线程服务器会被
    # 一个不发请求的空连接永久阻塞。这里配合 ThreadingHTTPServer 使用。
    timeout = 15

    def end_headers(self):
        path = urllib.parse.urlsplit(self.path).path
        if _is_proxy_path(self.command, path):
            # 动态响应及上游不可用错误，都不能使用静态资源缓存策略。
            self.send_header("Cache-Control", "no-store")
            super().end_headers()
            return
        name = os.path.basename(path)
        no_store = (
            path.endswith("/")
            or name.endswith(NO_STORE_SUFFIX)
            or name.startswith(NO_STORE_PREFIX)
        )
        if no_store:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        else:
            # 带内容哈希的资源可以长期缓存
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        super().end_headers()

    def handle_one_request(self):
        # 空连接/客户端提前断开不应打断服务
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def _proxy(self, method: str) -> bool:
        """Forward API, auth and progress requests to the current auth service."""
        parsed = urllib.parse.urlsplit(self.path)
        if not _is_proxy_path(method, parsed.path):
            return False
        upstream = UPSTREAM
        if os.environ.get("QUANT_MANAGED_PORTS") == "1":
            from core.runtime.local_service_ports import active_port

            port = active_port(ROOT, "auth")
            if port is None:
                self.send_error(503, "Auth service unavailable")
                return True
            upstream = ("127.0.0.1", port)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection")}
        headers["Host"] = f"{upstream[0]}:{upstream[1]}"
        conn = http.client.HTTPConnection(*upstream, timeout=30)
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status, response_headers = resp.status, resp.getheaders()
        except (OSError, http.client.HTTPException):
            # The service may have moved since resolution. Do not retry a write.
            self.send_error(502, "Auth service connection failed")
            return True
        finally:
            conn.close()
        self.send_response(status)
        for key, value in response_headers:
            if key.lower() in ("content-length", "transfer-encoding", "connection", "cache-control"):
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(data)
        return True

    def do_GET(self):
        if self._proxy("GET"):
            return
        super().do_GET()

    def do_HEAD(self):
        if self._proxy("HEAD"):
            return
        super().do_HEAD()

    def do_POST(self):
        if self._proxy("POST"):
            return
        self.send_error(404)

    def do_PUT(self):
        if self._proxy("PUT"):
            return
        self.send_error(404)

    def do_PATCH(self):
        if self._proxy("PATCH"):
            return
        self.send_error(404)

    def do_DELETE(self):
        if self._proxy("DELETE"):
            return
        self.send_error(404)

    def do_OPTIONS(self):
        if self._proxy("OPTIONS"):
            return
        self.send_error(404)

    def log_message(self, fmt, *args):
        # 只记录错误，保持终端清爽
        status = str(args[1]) if len(args) > 1 else ""
        if status.startswith(("4", "5")):
            sys.stderr.write("  %s\n" % (fmt % args))


def main(launch_file: str | None = None) -> None:
    """启动前端静态服务器。

    Parameters
    ----------
    launch_file:
        调用方的 ``__file__``。用于计算默认静态目录（取其所在目录 + ``web``）。
        使用 ``os.path.abspath`` 而非 ``Path.resolve``，以保持软链接路径原样，
        避免在 worktree 或符号链接部署下意外跟随链接到其他目录。
        根启动器应显式传入自身 ``__file__``；若不传则使用真实的仓库根。
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8888)
    # abspath 不跟随符号链接，保证默认目录锚定在启动文件所在位置。
    base_dir = os.path.dirname(os.path.abspath(launch_file)) if launch_file else str(ROOT)
    ap.add_argument("--dir", default=os.path.join(base_dir, "web"))
    ap.add_argument("--bind", default="127.0.0.1")
    args = ap.parse_args()

    if not os.path.isdir(args.dir):
        raise SystemExit(f"目录不存在: {args.dir}")

    handler = functools.partial(Handler, directory=args.dir)
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    # 多线程：浏览器并发加载上百个静态资源，单线程会被预连接阻塞
    with http.server.ThreadingHTTPServer((args.bind, args.port), handler) as httpd:
        httpd.daemon_threads = True
        print(f"前端服务已启动: http://{args.bind}:{args.port}  (目录: {args.dir}, 多线程)")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
