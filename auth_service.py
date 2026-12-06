#!/usr/bin/env python3
"""认证代理服务启动入口（端口 8890）。

实现已移至 core/api/auth_service.py；本文件仅保留启动入口，
供 manage.py 和直接运行脚本使用。

用法：
    python3 auth_service.py [--port 8890] [--freqtrade http://127.0.0.1:8889]
"""

from core.api.auth_service import main

if __name__ == "__main__":
    main()
