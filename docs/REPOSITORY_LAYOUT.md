# 仓库目录说明

量化终端按业务归属组织。新增实现放入本页列出的业务包。职责、依赖和接口见[业务分区](ARCHITECTURE.md)与[开发接口规范](DEVELOPMENT_INTERFACES.md)，后续工程切片见[重构计划](REFACTOR_PLAN.md)。

## 当前目录

| 目录 | 内容与归属 |
| --- | --- |
| `core/market/collection/` | 行情采集与恢复能力 |
| `core/market/features/` | 盘口等行情特征 |
| `core/market/orderflow/` | 订单流检测、成熟度、查询与投影 |
| `core/market/storage/` | K 线、订单流写入、归档及存储值对象 |
| `core/demo/policy/` | Demo 账户政策、风险、准入、对账和成本规则 |
| `core/demo/storage/` | Demo 表结构与订单、证据、命令和风险预占仓储 |
| `core/demo/exchange/binance/` | Binance Demo 交易和专用凭据适配 |
| `core/demo/evidence/` | Demo 账户采集、证据归档和验收 |
| `core/demo/runtime/`、`core/demo/experiments/` | Demo 运行、执行及独立实验；Demo HTTP 适配位于 `core/demo/demo_api.py` |
| `core/api/` | 认证、HTTP 路由、迭代接口和代理适配 |
| `core/runtime/` | 运行配置、端口选择、服务监督、健康检查和日志 |
| `core/execution/` | 强平、费用、滑点、档位、执行预检及操作审计 |
| `core/shared/` | 多个业务域复用的证据脱敏 |
| `core/research/` | 研究协议、统计、两阶段研究合同、登记仓、研究账本、实验室运行和产物核验 |
| `core/research/strategies/` | 策略数据、信号、费率、策略与模拟实现 |
| `core/storage/` | 通用数据仓储、历史数据同步与全局迁移器 |
| `database/migrations/`、`database/demo_migrations/` | 主数据库与 Demo 的独立迁移域，既有 SQL 和校验和随代码保留 |
| `bot/` | Freqtrade 策略及适配，独立运行环境和私有数据按运维流程管理 |
| `research_multi_strategy/`、`research_orderflow/` | 对应研究的协议、模板和需要保留的可追溯材料 |
| `artifacts/` | 研究证据与本地产物，按用途分别管理 |
| `tests/`、`docs/` | 测试、设计和运维文档 |
| `tools/` | 维护与验证工具；`run.py shot` 调用 `tools/shot.py` |
| [`tools/codex_bridge/`](../tools/codex_bridge/README.md) | 本地智能体协作桥接与操作说明 |
| `.github/` | CI、发布工作流和 PR 模板 |

测试跟随被测模块组织。跨域调用使用明确的接口；规则与写入由所属域负责，只保留一份实现。

## 前端源码与产物

| 路径 | 用途 |
| --- | --- |
| `vben/apps/web-antd/` | 唯一量化前端源码，Vue 3 + AntD |
| `vben/apps/web-antd/dist/` | 前端构建输出，由 `pnpm --dir vben build:antd` 生成 |
| `web/` | 本机静态部署目录，由 `run.py build` 从构建输出部署并写入运行时 API 配置 |
| `web-dist/` | CD 在发布归档内附带的前端构建输出 |

后三项都是生成目录。`vben/apps/` 只保留量化前端和开发用的 `backend-mock`；四套闲置 Web 模板已移除。`vben/playground/`、`vben/packages/` 和 `vben/internal/` 保留，用于组件演示和共享构建、运行依赖。

## 根目录允许的文件

Git 在根目录跟踪以下 16 个文件。一级目录按上表分类，业务实现不得放回根层。

| 类型 | 根层文件 |
| --- | --- |
| 项目框架与主说明 | `LICENSE`、`README.md`、`THIRD_PARTY_NOTICES.md`。第三方声明随发布归档保留；核实上游授权条款和发布消费方对声明位置的要求后，才可在单独变更中调整位置。Vben 许可证保留在 `vben/LICENSE`。 |
| 项目配置 | `.env.example`、`.gitattributes`、`.gitignore`、`.python-version`、`pyproject.toml`、`uv.lock`。真实 `.env` 及本机配置留在本机。 |
| 统一运维入口 | `run.py`。公开启动命令为 `uv run python run.py start`；入口将子命令、参数和退出码交给 `core/runtime/manage.py` 中的 `main()`。 |
| 受管服务入口 | `auth_service.py`、`serve_web.py`、`data_sync.py`、`market_stream.py`、`market_live.py`、`strategy_lab_service.py`。这六个内部脚本只转发给对应的业务包，并保留原名以识别受管进程。 |

旧根入口 `risk_preflight` 调用的目标文件不在源码树中，已退役。账户风险预检仍使用[证据包导出命令](ACCOUNT_RISK_PREFLIGHT_BUNDLE.md)，参数按该命令的文档填写。

参数解析和依赖组装由包内实现完成。业务调用、测试替身及工具直接引用实现模块。运行管理模块按实际启动脚本、参数和工作目录识别受管进程。所有日常服务管理统一调用 `run.py`。配置、迁移资源、日志、状态和锁仍按原合同定位；非托管命令改用包路径时同步工具、文档和调用方。

## 目录变更怎样交付

按[项目规范的 PR 流程](PROJECT_STANDARDS.md#5-pull-request-流程)走主题分支、Draft PR、独立审查和 CI。目录迁移的 PR 应写明原路径、新路径、是否保留兼容入口、验证方式和回退办法。

1. CI 和 CD 在实际检出的提交上执行 `uv run --no-project --python 3.15 python tools/check_repository_layout.py`。检查根层白名单、薄入口及源码归档；多余根文件、缺少必需文件或启动入口不符均使任务失败。评审还需复查静态导入、动态导入、测试替身、`run.py audit` 和 CI/CD 的编译及 Ruff 源码清单。
2. 在隔离环境验证受影响的入口、测试及冻结策略身份。移动托管服务实现时，核对原脚本名、真实路径、参数和工作目录识别；使用隔离进程或已有契约用例。数据库路径检查、迁移和恢复测试使用隔离库。
3. 目录检查器用 `git archive` 核对入口、实现、包标记、SQL、许可证和第三方声明，确认必需文件与候选 Git 内容一致。迁移评审可传 `--baseline <提交>` 对照原始 SQL 和许可证。正式 CD 归档还要核对 `web-dist/index.html` 与[发布身份](RELEASE_PROCESS.md)。PR 更新后重新核对 head、base、合并候选和对应 CI。
4. 核对文档中的链接、命令和配置是否与候选实现一致，尤其是端口归属、前端构建命令和本机部署路径。

## 本机状态与历史产物

`.venv/`、`logs/`、`shots/`、`database/runtime/`、浏览器报告和其他本机缓存不是仓库源文件。目录整理不改变在用的数据库、WAL、认证库、端口登记和服务状态。公开远端可恢复公开源码与配置模板；凭据和私有运行数据要从各自的安全备份恢复，见[数据库备份与恢复](DATABASE_BACKUP.md)。

已移除的可再生历史文件包括此前跟踪的 Playwright 截图和快照、旧虚拟环境链接。CI 仍可在忽略的 `output/playwright/`、`vben/test-results/` 等目录生成新报告。`artifacts/` 等研究目录仍有被读取或用于冻结、回放和恢复的材料。清理前按引用、证据版本和恢复用途分类，保留所依赖的内容、校验和与必要路径。
