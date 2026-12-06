#!/usr/bin/env python3
"""前端静态服务启动器（薄壳）

职责：仅保留命令行入口。完整实现位于 core/runtime/serve_web.py。
显式传入 launch_file=__file__，使默认静态目录锚定在本文件所在目录
（abspath，不跟随符号链接），端口注册表 ROOT 仍由实现模块 resolve 到仓库。

用法:
  python3 serve_web.py [--port 8888] [--dir ./web]
"""

from core.runtime.serve_web import main

if __name__ == "__main__":
    main(launch_file=__file__)
