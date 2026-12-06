#!/usr/bin/env python3
"""量化终端运维入口（薄壳）

职责：仅保留命令行入口。完整实现位于 core/runtime/manage.py。
"""

from core.runtime.manage import main

if __name__ == "__main__":
    raise SystemExit(main())
