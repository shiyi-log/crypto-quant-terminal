# 仓库目录说明

量化终端按业务归属组织。新增实现按本页归位；迁移中的旧路径以当前分支和[重构计划](REFACTOR_PLAN.md)为准。职责、依赖与接口分别见[业务分区](ARCHITECTURE.md)和[开发接口规范](DEVELOPMENT_INTERFACES.md)。

## 当前目录

| 目录 | 内容与归属 |
| --- | --- |
| `core/market/collection/` | 行情采集与恢复能力 |
| `core/market/features/` | 盘口等行情特征 |
| `core/market/orderflow/` | 订单流检测、成熟度、查询与投影 |
| `core/market/storage/` | K 线、订单流写入、归档及存储值对象 |
| `core/demo/policy/` | Demo 账户政策、风险、准入、对账和成本规则 |
| `core/demo/evidence/` | Demo 证据采集、验收与只读查询 |
| `core/demo/runtime/` | Demo 执行、原生保护、账户协调和 writer |
| `core/demo/experiments/` | Demo 手续费、秒级信号与冒烟实验实现 |
| `core/demo/demo_api.py` | Demo HTTP 路由及其权限适配 |
| `core/demo/storage/` | Demo 表结构与订单、证据、命令和风险预占仓储 |
| `core/demo/exchange/binance/` | Binance Demo 交易和专用凭据适配 |
| `core/execution/` | 强平、费用、滑点、档位与执行预检计算 |
| `core/research/` | 研究协议、统计、两阶段研究合同、登记仓、产物核验、研究账本与策略实验室 |
| `core/research/strategies/` | 策略数据、费率与基差策略 |
| `core/storage/` | 通用数据仓储与全局迁移器 |
| `database/migrations/`、`database/demo_migrations/` | 主数据库与 Demo 的独立迁移域，既有 SQL 和校验和随代码保留 |
| `bot/` | Freqtrade 策略及适配，独立运行环境和私有数据按运维流程管理 |
| `research_multi_strategy/`、`research_orderflow/` | 对应研究的协议、模板和需要保留的可追溯材料 |
| `artifacts/` | 研究证据与本地产物，按用途分别管理 |
| `tests/`、`tools/`、`docs/` | 测试、维护工具、设计和运维文档 |
| [`tools/codex_bridge/`](../tools/codex_bridge/README.md) | 本地智能体协作桥接与操作说明 |
| `.github/` | CI、发布工作流和 PR 模板 |

根目录仍有迁移中的实现。下表是计划中的路径，实际移动后更新当前目录清单。

| 计划归位 | 实现职责 |
| --- | --- |
| `core/api/` | 认证、HTTP 路由和代理适配 |
| `core/runtime/` | 运行配置、服务监督、端口选择、健康检查和日志 |
| `core/research/` | 尚未迁移的策略和模拟实现 |
| `tools/` | 截图等独立操作工具，例如 `tools/shot.py`，由 `manage.py shot` 调用 |

新增业务代码放在所属域，测试跟随被测模块组织。跨域调用通过明确接口；业务规则和写入由各自所属域负责，迁移期间只保留一份实现。

## 前端源码与产物

| 路径 | 用途 |
| --- | --- |
| `vben/apps/web-antd/` | 唯一量化前端源码，Vue 3 + AntD |
| `vben/apps/web-antd/dist/` | 前端构建输出，由 `pnpm --dir vben build:antd` 生成 |
| `web/` | 本机静态部署目录，由 `manage.py build` 从构建输出部署并写入运行时 API 配置 |
| `web-dist/` | CD 在发布归档内附带的前端构建输出 |

后三项都是生成目录。`vben/packages/` 和 `vben/internal/` 包含共享构建与运行依赖。`vben/apps/` 下的其他 `web-*` 是仍在仓库内的上游模板，后续另批清理。清除模板或本地构建文件前，先核对工作区依赖和当前服务的部署路径。

## 根文件收口规则

最终根层只保留下面这些类型。清单用于验收目标；当前仍留在根层的业务实现、附属说明和内部工具应逐项迁走。

| 类型 | 目标位置 |
| --- | --- |
| 项目框架与主说明 | `LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md`。第三方声明随发布归档保留；核实上游授权条款和发布消费方对声明位置的要求后，才可在单独变更中调整位置。Vben 许可证保留在 `vben/LICENSE`。 |
| 项目配置 | `.env.example`、`.gitattributes`、`.gitignore`、`.python-version`、`pyproject.toml`、`uv.lock`。真实 `.env` 及本机配置留在本机。 |
| 正式启动入口 | `manage.py`、`auth_service.py`、`serve_web.py`、`data_sync.py`、`market_stream.py`、`market_live.py`、`strategy_lab_service.py`。这些脚本收口为薄入口，参数、退出码和受管进程身份沿用现有合同。 |

旧根入口 `risk_preflight` 调用的目标文件不在源码树中，已退役。账户风险预检仍使用[证据包导出命令](ACCOUNT_RISK_PREFLIGHT_BUNDLE.md)，参数按该命令的文档填写。

薄入口负责参数、退出状态和组装；HTTP 业务路由、仓储、风控或计算逻辑归入相应业务包。内部模块移动后调用方直接使用新路径。`manage.py` 按实际启动脚本、参数和工作目录识别受管进程；移动实现时先保留原脚本路径，避免旧进程无法识别。同样保留指向仓库根的配置、迁移资源、日志、状态和锁路径。非托管命令改用包路径时同步工具、文档和调用方。

## 目录变更怎样交付

按[项目规范的 PR 流程](PROJECT_STANDARDS.md#5-pull-request-流程)走主题分支、Draft PR、独立审查和 CI。目录迁移的 PR 应写明原路径、新路径、是否保留兼容入口、验证方式和回退办法。

1. 从候选提交的 Git 跟踪清单核对根文件。区分真实移动与重复实现，复查静态导入、动态导入、测试替身、`manage.py audit` 和 CI/CD 的编译及 Ruff 源码清单。收口后把最终根文件白名单纳入 CI，缺失必需文件或新增未分类文件应失败。
2. 在隔离环境验证受影响的入口、测试及冻结策略身份。移动托管服务实现时，核对原脚本名、真实路径、参数和工作目录识别；使用隔离进程或已有契约用例。数据库路径检查、迁移和恢复测试使用隔离库。
3. 从候选提交解包 `git archive` 检查代码、包、入口、SQL、许可证和第三方声明。验证正式 CD 归档时另外核对 `web-dist/index.html` 以及[发布身份](RELEASE_PROCESS.md)。PR 更新后复核实际 head、base、合并候选及最新 CI，记录与候选一致的证据。
4. 核对文档中的链接、命令和配置是否与候选实现一致，尤其是端口归属、前端构建命令和本机部署路径。

## 本机状态与历史产物

`.venv/`、`logs/`、`shots/`、`database/runtime/`、浏览器报告和其他本机缓存不是仓库源文件。目录整理不改变在用的数据库、WAL、认证库、端口登记和服务状态。公开远端可恢复公开源码与配置模板；凭据和私有运行数据要从各自的安全备份恢复，见[数据库备份与恢复](DATABASE_BACKUP.md)。

已移除的可再生历史文件包括此前跟踪的 Playwright 截图和快照、旧虚拟环境链接。CI 仍可在忽略的 `output/playwright/`、`vben/test-results/` 等目录生成新报告。`artifacts/` 等研究目录仍有被读取或用于冻结、回放和恢复的材料。清理前按引用、证据版本和恢复用途分类，保留所依赖的内容、校验和与必要路径。
