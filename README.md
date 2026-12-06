# Crypto Quant Terminal

基于 Freqtrade 与 Vue Vben Admin 的加密资产量化终端，包含行情图表、持仓和成交、回测任务、研究结果展示与运维页面。

开发、研究、验证、PR 和发布见[量化项目规范](docs/PROJECT_STANDARDS.md)。

## 项目结构

详细目录说明见[仓库目录说明](docs/REPOSITORY_LAYOUT.md)。

| 目录 / 文件 | 用途 |
| --- | --- |
| `vben/apps/web-antd/` | 唯一量化前端源码（Vue 3 + AntD）；`dist/` 为构建输出 |
| `web/`、`web-dist/` | 分别是本机静态部署目录和发布归档里的前端目录 |
| `core/` | 行情、Demo 政策、执行模型和研究等后端业务包 |
| `bot/` | 现有策略、数据采集和研究代码 |
| `database/` | 主库与 Demo 的 schema、迁移 SQL |
| `docs/DEVELOPMENT_LEDGER.md` | 开发任务、变更、验证与交接记录 |
| `run.py` | 项目统一启动与运维入口，由 uv 管理运行环境 |

当前开发职责为前端、后端与数据库。模型训练、模型自动迭代及策略决策由独立流程负责；数据层只接入其产物，不修改训练或上线行为。

## 数据架构

统一业务数据层使用 PostgreSQL，支持历史行情、逐笔成交、盘口、研究结果、任务进度与用户数据。Freqtrade 原有交易 SQLite 由交易引擎维护，数据层通过只读同步接入。

历史数据主要来自 Binance，补充数据来自 OKX 与 Deribit。运行中的模型及研究脚本继续生成现有文件，由增量同步服务写入统一数据库。具体建设状态见开发台账。

## 本地运行

已完成初始化的工作区，从仓库根目录运行 `uv run python run.py start`。查看其他子命令用 `uv run python run.py --help`。

仓库不包含交易所凭据、用户库、行情、交易数据库、训练缓存或模型权重。项目使用 Python 3.15 与 uv，前端使用仓库指定的 Node.js 与 pnpm。首次运行时，按下列顺序安装依赖、初始化本机数据库与构建前端：

```text
uv sync --locked
pnpm --dir vben install --frozen-lockfile
uv run python run.py init-config
uv run python run.py db init
uv run python run.py db start
uv run python run.py db migrate
uv run python run.py sync
uv run python run.py build
uv run python run.py start
```

数据库初始化使用本机 PostgreSQL 工具，生成的凭据保存在忽略的 `.env` 中。远程数据库请按 `.env.example` 配置。新机器还需 `uv sync --locked --extra trading` 安装交易引擎。配置模板默认模拟盘；一键登录入口保留。

运维说明见 [docs/OPERATIONS.md](docs/OPERATIONS.md)，数据接入见 [docs/DATA_SYNC.md](docs/DATA_SYNC.md)，采集范围和限制见 [docs/MARKET_STREAM.md](docs/MARKET_STREAM.md)。CI 在每次推送和 PR 时运行后端 PostgreSQL 集成测试及前端类型检查、构建。

启用本地端口登记时，托管服务在 `8888–9000` 范围内选择已登记的端口。前端首选 `8888`，Freqtrade 交易 API 首选 `8889`，认证代理首选 `8890`，Freqtrade 的 `webserver`（回测与下载 API）首选 `8891`。`strategy-lab` 是独立模拟任务，没有托管 HTTP 端口。启动时遇到占用会尝试其他可用端口；用 `uv run python run.py status` 查看所有托管服务的状态和已确认的端口。端口登记和部署细节见[运维说明](docs/OPERATIONS.md)。公网部署前应自行配置认证、网络隔离与交易所权限。

行情图表通过 `market-live`（首选端口 `8892`）共享 WebSocket 订阅当前选币及周期，首次加载历史后增量更新当前 K 线，策略信号独立刷新；断线重连后补取历史。实时显示不等待 PostgreSQL 归档。连接、数据新鲜度与事件延迟在图表中显示，配置见 [运维说明](docs/OPERATIONS.md)。

## 许可证与上游

根目录保留项目现有 GNU GPL v3 许可证；Vue Vben Admin 保留其 MIT 许可证。上游来源及版本记录见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
