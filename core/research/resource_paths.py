"""研究服务共用的静态资源位置。"""

from pathlib import Path


STRATEGY_SPECS_RELATIVE_PATH = Path("core/research/resources/strategy_specs.json")
# 从模块位置定位仓库，读取策略规格时不依赖启动进程的工作目录。
STRATEGY_SPECS_PATH = Path(__file__).resolve().parents[2] / STRATEGY_SPECS_RELATIVE_PATH
