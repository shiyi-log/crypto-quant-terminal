# Python 运维与 uv 环境

使用根目录的 `run.py` 启动、停止、构建、审计、同步或截图。命令从仓库根目录运行，必须明确指定子命令；用 `uv run python run.py --help` 查看可用操作。旧脚本若调用根目录 `manage.py`，改为调用 `run.py`，原有子命令与参数保持不变。这里的命令只管理前端、认证代理、Freqtrade API、文件同步与高频行情采集。模型迭代、策略研究、研究刷新和原监控守护由原负责人维护。

## 安装依赖

安装 [uv](https://docs.astral.sh/uv/) 后，在项目根目录执行：

```text
uv sync --locked
```

项目固定使用 Python 3.15，依赖版本记录在 `uv.lock`。运行命令会自动使用根目录 `.venv`，无需手动激活虚拟环境。已有机器的 Freqtrade 优先使用 `bot/.venv/bin/python`；这个环境与模型环境保持独立管理。全新机器如果没有旧交易环境，可以额外安装交易引擎：

```text
uv sync --locked --extra trading
```

前端使用 `vben/package.json` 指定的 pnpm 版本和 `vben/.node-version` 指定的 Node 版本，安装命令为：

```text
pnpm --dir vben install --frozen-lockfile
```

使用已有或远程数据库时，将 `.env.example` 复制为 `.env` 并填写连接与认证设置；需要新建本机数据库时，按下文使用 `db init` 生成 `.env`。`runtime_config.load_environment()` 自动加载项目根目录 `.env`，已在终端或 CI 中设置的变量优先。`.env`、认证记录、数据库目录、日志和行情原始数据不提交到 Git。使用 `uv run python run.py init-config` 生成本机随机凭据的模拟盘配置后，按本机情况填写交易所 API 凭据与交易设置；配置中的 `dry_run` 应与计划的运行模式一致。

## 服务生命周期

```text
uv run python run.py status
uv run python run.py start
uv run python run.py stop
uv run python run.py restart
```

可在命令后指定一个或多个服务，避免重启整个系统：

```text
uv run python run.py start sync market market-live
uv run python run.py restart auth
uv run python run.py status auth web api webserver sync market market-live
```

| 服务名 | 作用 | 首选端口或配置 |
|---|---|---|
| `web` | 已构建前端 | `8888` |
| `auth` | 登录、代理及数据库查询 | `8890` |
| `api` | Freqtrade 交易 API | `8889`，`bot/user_data/config_trend_live.json` |
| `webserver` | Freqtrade 回测与下载 API | `8891`，`bot/user_data/config_trend_webserver.json` |
| `sync` | 文件与旧数据库增量接入 PostgreSQL | `data_sync.py --daemon` |
| `market` | 逐笔成交与盘口持续采集 | `market_stream.py` |
| `market-live` | 按页面选币及周期推送实时 K 线 | `8892`，`market_live.py` |

`start` 复用已运行的本项目服务。需要新建监听时，服务先尝试复用上次分配的端口，再尝试表中的首选端口，最后按从小到大的顺序寻找空位。可用端口必须在 `8888–9000` 内，并由本地端口管理器登记给当前项目目录。已被占用、未登记或保留给其他托管服务的端口会跳过；没有可用端口时，该服务启动失败，不会终止占用进程。已运行的服务不会主动换端口。PostgreSQL 端口（默认 `5433`）和截图浏览器的临时调试端口不受此范围限制。

用 `uv run python run.py status web auth` 查看当前前端 URL 和认证代理端口，不要把表中的首选端口当作实际地址。仍直连固定端口的旧监控和诊断脚本需要单独确认连接配置。
本地托管模式需要 `lsof` 核验监听进程。未配置本地端口登记的 Linux 部署沿用固定端口；设置 `QUANT_LOCAL_PORT_REGISTRY` 可指定登记文件。已配置但无法核验的登记会阻止启动，而不是退回固定端口。

`stop` 在发信号前核验进程入口和实际工作目录，使用 `SIGTERM` 等待正常退出；如果进程超时，命令报告失败并保留进程。管理 PID 保存在 `logs/manage-*.pid`，日志为 `logs/{服务名}.log`。

前端的一键登录入口继续保留。`QUANT_STREAM_ENABLED=false` 会使启动命令跳过逐笔与盘口采集。采集交易对通过 `QUANT_STREAM_PAIRS` 指定，默认 BTC 与 ETH；通过 `QUANT_STREAM_MARKET` 选择 `futures` 或 `spot`。

20 对横截面白名单中没有专用源的 17 对使用独立 `market-breadth` 侧车，默认不启动。确认
网络、数据库写入量和回补方案后再执行：

```text
QUANT_BREADTH_STREAM_ENABLED=true uv run python run.py start market-breadth
```

它不会替代现有 BTC/ETH/TRX 采集器，也不会自动回补历史缺口；完整性服务会按交易对和周期
报告 `stale_tail`/`timestamp_gaps`，读取端则对无法取得新鲜 5m 源的策略 fail-closed。

行情图表实时连接独立于逐笔/盘口归档。`market-live` 根据所有打开图表的交易对及周期共享订阅交易所 K 线，不受 `QUANT_STREAM_PAIRS` 的 BTC/ETH 范围限制；没有页面订阅时关闭上游连接。`QUANT_LIVE_PORT` 可指定范围内的首选端口。`/api/locals/market-stream-info` 需登录，默认按已核实的实际监听端口返回本机 WebSocket 地址。外部 HTTPS 部署时可用 `QUANT_LIVE_WS_URL=wss://你的域名/行情路径` 覆盖浏览器地址；反向代理须支持 WebSocket Upgrade，并在服务换端口后更新上游。登录令牌在连接后的首条认证消息中发送，不放入 URL。

## 构建与发布前端

```text
uv run python run.py build
```

该命令先执行 `pnpm typecheck`，再执行 `pnpm build:antd`。完整构建产物通过临时目录准备好后替换 `web/`，旧产物保存在 `logs/web-backups/`。目录替换失败时会恢复旧版本。运行时 API 默认使用前端同源的 `/api`，由托管前端转发至当前认证代理；外部部署仍可通过 `API_URL` 覆盖。
从旧版切换前，如果现有 `web/` 仍写死认证端口 `8890`，先在新版本下重新构建前端，并在计划维护时让托管进程加载新代码。仅扩充登记范围不会改写旧产物或迁移已运行的进程。

手动运行 Vite 的开发服务器独立于上述托管端口。先用 `uv run python run.py status auth` 查到实际认证端口，再启动 Vite，例如：

```text
QUANT_DEV_AUTH_PORT=8890 pnpm --dir vben dev:antd
```

示例中的 `8890` 应换成实际端口。未设置 `QUANT_DEV_AUTH_PORT` 时，Vite 不启用 `/ftapi` 代理；认证代理换端口后，重新确认端口并重启 Vite。

## 入库、状态与测试

```text
uv run python run.py sync
uv run python run.py sync --fast
uv run python run.py sync --force
uv run python run.py db status
uv run python run.py audit
uv run python run.py audit --skip-frontend
uv run python run.py shot desk-preview --wait 8
uv run python run.py shot orderflow-stats
uv run python run.py shot '/quant/demo-preview?preview=research&workspace=orderflow'
```

`sync` 默认单次执行，增量同步源文件、旧 SQLite 交易库与用户记录。`--fast` 只处理经常变化的业务快照；`--force` 强制重扫。服务模式 `start sync` 使用后台常驻同步。数据库状态命令调用 `DataStore.stats()`，不打印数据库密码；PostgreSQL 原生服务的安装及启动配置见数据库文档。

`audit` 只解析前后端运维与数据层 Python 入口、执行 `tests/` 下的 unittest，并检查前端类型。不会调用研究审计、模型训练或迭代程序。GitHub Actions 的后端测试使用 PostgreSQL 服务容器与 Python 3.15；前端任务独立安装、检查并构建 Vben。`run.py shot` 从仓库根调用 `tools.shot`，默认打开已核实的托管前端。也可用 `--fe` 或 `FE` 指定截图地址；自动登录仅用于当前托管前端，并通过已核实的认证代理获取令牌。

不传页面参数时，依次截取 `desk-preview`、`research-preview`、`governance-preview` 和 `orderflow-stats`。前三项展示公开固定样本，不尝试自动登录；订单流统计读取真实业务数据，需要登录。`market`、`positions` 等旧业务截图预设已退役，传入这些名称会在启动浏览器前报错。仍可传入以 `/` 开头的前端路由；含查询参数时用引号包起来。

## 新机器初始化 PostgreSQL

安装 PostgreSQL 17 的 `initdb`、`pg_ctl` 与 `psql` 工具后，可执行：

```text
uv run python run.py db init
uv run python run.py db start
uv run python run.py db migrate
```

`db init` 创建本项目独立 cluster、应用角色、业务库和测试库，生成随机密码并写入私有 `.env`。已有 `.env` 或 cluster 时拒绝覆盖。应用结构由 `db migrate` 显式安装，见[全局数据库迁移](GLOBAL_MIGRATION_OPERATIONS.md)。默认仅监听本机 5433。macOS 可使用 Homebrew 的 postgresql@17；其他安装路径可通过 `QUANT_PG_BIN` 指定。`db stop` 只操作本项目 cluster。外部 PostgreSQL 由外部运维管理，在 `.env` 中配置连接串即可。
