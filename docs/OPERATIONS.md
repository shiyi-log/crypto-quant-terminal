# 本机启动与日常运维

## 首次使用

安装 Python 3.15、[uv](https://docs.astral.sh/uv/) 以及 `vben/.node-version`、`vben/package.json` 指定的 Node.js 和 pnpm。新机器在根虚拟环境安装 Freqtrade；已有 `bot/.venv/bin/python` 时托管层优先用它运行 Freqtrade，可以省略 `--extra trading`。

```sh
uv sync --locked --extra trading
pnpm --dir vben install --frozen-lockfile
uv run --locked --extra trading python run.py init-config
uv run --locked --extra trading python run.py db init
uv run --locked --extra trading python run.py db start
uv run --locked --extra trading python run.py db migrate
uv run --locked --extra trading python run.py build
uv run --locked --extra trading python run.py
```

`init-config` 创建带随机凭据的模拟盘配置，拒绝覆盖已有文件。示例使用本机 PostgreSQL 17。使用已有的外部数据库时，从 `.env.example` 建立私有 `.env`，填写实际连接，不运行 `db init`；迁移、接管、备份和恢复按[数据运维](operations/data.md)执行。`build` 发布前端到本机 `web/`，失败时保留旧产物。

启动前核对运行模式、数据库和工作区端口登记。现有真实账户切换工作区须核对[阶段批准和唯一 writer](PROJECT_STANDARDS.md#4-执行成本风控与阶段准入)。独立研究和模型训练继续由各自流程管理。

## 启停与日志

下列命令使用已准备的环境。根虚拟环境安装 Freqtrade 时，统一使用 `uv run --locked --extra trading` 前缀。

```sh
uv run python run.py
uv run python run.py start --detach
uv run python run.py start web auth
uv run python run.py status
uv run python run.py logs web auth --follow --lines 30
uv run python run.py restart auth
uv run python run.py stop
```

`run.py` 无参数等同 `start`，按配置和原有门禁启动。可显式指定服务；默认启动后持续显示各服务输出。未配置研究 ID 或账户范围的策略实验室会在批量启动时跳过；显式启动该服务时会提示补齐配置。`Ctrl+C` 结束日志观看，服务继续运行。`--detach` 在启动后返回；`logs` 可单独查看近期内容或持续跟踪，原日志和轮转文件仍保存在 `logs/`。进程使用 `logs/manage-*.pid`。可用参数以 `run.py --help` 为准。

| 服务 | 职责 | 首选端口 |
| --- | --- | --- |
| `web`、`auth` | 前端与认证/API 代理 | `8888`、`8890` |
| `api`、`webserver` | Freqtrade 交易 API 与回测实例 | `8889`、`8891` |
| `market-live` | 图表实时 WebSocket | `8892` |
| `sync`、`market`、`market-trx`、`market-spot`、`market-breadth` | 文件入库及行情采集 | 无 HTTP 监听 |
| `strategy-lab`、`integrity`、`spot-basis` | 研究、完整性与现货基差任务 | 无 HTTP 监听 |

启用本机端口登记时，从分配给当前工作区的 `8888–9000` 选择，避开占用端口；用 `status web auth` 查看实际地址。进程按命令身份及项目目录识别，`stop` 发信号前重新核验。工作区切换前另行核对旧进程、数据、状态和端口所有权。未设置端口登记的 Linux 部署沿用固定监听端口。行情细节见[采集和实时图表](domains/market.md)。

## 常用运维

访问日志只记录方法、脱敏路径、状态和耗时，不记录完整请求正文、令牌或库连接串；资金、审批和成交审计按业务记录独立保存。

- `run.py sync` 单次入库；`--fast` 处理常变快照，`--force` 强制重扫。常驻同步用 `start sync`。
- `run.py audit` 校验运维和数据层源码及测试；`--skip-frontend` 跳过前端。合并前仍以实际 CI 为准。
- `run.py shot desk-preview` 截取公开预览；`shot orderflow-stats` 需要登录。截图默认使用已核实的当前工作区前端。详情见[前端验收](domains/frontend.md)。
- 本机配置、原始日志、数据库、WAL 和独立研究状态分别管理。共享回执记录公开结果、原因码和端口，不提交凭据或未脱敏的订单、账户及日志原文。
