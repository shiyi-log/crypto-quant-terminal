"""网页代理和 API 共用的本机只读认证。与交易所账户密钥分开保存。"""

import os
import secrets
import subprocess
import sys

PRIVATE_ENDPOINTS = frozenset(
    {"account", "portfolio", "risk", "orders", "fills", "fees", "reconciliation"}
)
_ITEM = ["-s", "quant-terminal/local-read", "-a", "quant-terminal:api-read"]


def _security(action: str, *, stdin: str | None = None) -> str:
    # 令牌只经匿名管道传递，禁止放进命令行、配置文件或诊断信息。
    result = subprocess.run(
        ["/usr/bin/security", action, *_ITEM, "-w"],
        input=stdin,
        capture_output=True,
        timeout=5,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _keychain_token() -> str | None:
    if sys.platform != "darwin":
        return None
    return _security("find-generic-password")


def read_token() -> str | None:
    """显式配置优先。钥匙串不可用时保持私有接口关闭。"""
    try:
        value = (
            os.environ["QUANT_API_READ_TOKEN"]
            if "QUANT_API_READ_TOKEN" in os.environ
            else _keychain_token()
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        return None
    return value


def provision() -> None:
    """仅由本机维护命令初始化。既有条目不覆盖，启动服务不会自动写入。"""
    if sys.platform != "darwin" or "QUANT_API_READ_TOKEN" in os.environ:
        raise SystemExit("仅支持未指定环境令牌的 macOS 本机。")
    if read_token():
        return
    token = secrets.token_urlsafe(40)
    try:
        _security("add-generic-password", stdin=f"{token}\n{token}\n")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise SystemExit("本机只读认证初始化失败，未覆盖已有条目。") from None
    if read_token() != token:
        raise SystemExit("本机只读认证回读失败。")


if __name__ == "__main__":
    provision()
