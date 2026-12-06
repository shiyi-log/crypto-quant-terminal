# R0 接口合同与验证基线

本页冻结本地整合候选 `4ff2394d98c7ec9b865478e01b8701d0edf6a07c`（2026-12-06）的验证入口。开发起点为 `2ea8b045c06176be1854e4139e82cbc8d68c012e`；共享工作区 `main` 在核对时为 `5133227c8ff5da2ee6e757eca102937105f9264c`，两个检出不能互作运行证据。字段和参数的详细约定见[开发接口规范](DEVELOPMENT_INTERFACES.md)，阶段顺序见[重构计划](REFACTOR_PLAN.md)。本页记录候选代码和隔离验收，不代表 GitHub 已合并、发布或当前服务已加载新版。

## 固定的行为与验收入口

| 边界 | 冻结行为与主要调用方 | 验收落点 |
| --- | --- | --- |
| 认证与路由 | 浏览器经同源静态代理访问 `/auth/*` 和 `/api/*`；回测还读取 `GET /run_progress.json`、经 `PATCH` 更新备注。`GET /api/quant/v1/market/orderflow/surge-stats` 和两个旧统计地址使用同一个已认证的只读用例，返回裸 JSON；无会话先返回 401，筛选无效为 400，空样本与未知值区分，捕获到查询错误时用脱敏的 503。未知 `/api/quant/*` 在本地返回 404，已知统计入口的预检为 204，已分派的不支持方法为 405。 | [HTTP 合同测试](../tests/test_orderflow_api.py)、[托管端口消费者](../tests/test_managed_port_consumers.py)、[登录与独立数据库](../tests/test_auth_database.py)。 |
| Freqtrade 代理 | `/api/v1/*` 到交易实例，`/api/web/v1/*` 到回测实例并去除 `/web`；保留查询参数，各实例独立获取和缓存上游令牌。未认证不取令牌、不外发；仅端口迁移不能改变真实交易门禁，结果未知不自动重发写请求。 | [代理和交易审计测试](../tests/test_proxy_trading_audit.py)、[托管端口消费者](../tests/test_managed_port_consumers.py)。 |
| WebSocket | 图表客户端的 `/ws/market` 校验 Origin，不接受 URL 查询参数传令牌，先认证再订阅。现货与合约隔离；迟到收盘可补历史，但不得回退当前 K 线。图表推送和[采集入库](MARKET_STREAM.md)分开验收。 | [连接、市场隔离与消息顺序](../tests/test_market_live.py)、[托管 WebSocket 来源切换](../tests/test_managed_port_consumers.py)。测试用合成上游。 |
| CLI 与端口 | `manage.py` 核对进程和工作目录，复用自己的监听，仅按归属停止服务。托管启动在登记的 8888–9000 中选空位，核验监听后写入实际地址；端口不足或登记不可核验时拒绝启动。`status web auth` 显示实际地址；未配置登记的 Linux 部署保留固定端口，PostgreSQL 端口不属于此范围。 | [进程与命令合同](../tests/test_manage.py)、[端口分配测试](../tests/test_local_service_ports.py)、[运行说明](OPERATIONS.md)。 |
| 迁移域 | 常规启动和 `db check` 只校验结构。`db migrate` 才显式安装全局冻结基线；旧订单流导入限其事务，接管已有结构须有已验证的恢复回执。Demo 使用独立迁移历史，其中研究和命令账本不借全局初始化改表。 | [全局迁移入口](../tests/test_global_migration_wiring.py)、[迁移器合同](../tests/test_database_migrations.py)、[全局迁移说明](GLOBAL_MIGRATION_OPERATIONS.md)、[Demo 命令账本](DEMO_WRITER_COMMANDS.md)。 |
| 冻结身份 | CI 用冻结样本检测规则、策略和执行身份的摘要漂移；不读取现场数据库，不创建账户。研究留出和 Demo 命令的票据只在领取事务成功提交后生效，精确重试不再出票；v2 未具备可信计算边界时继续拒绝出票。 | [冻结身份门禁](../tests/test_frozen_identity_gate.py)、[研究注册表](../tests/test_research_registry_store.py)、[Demo 命令账本测试](../tests/test_demo_command_store.py)、[CI 配置](../.github/workflows/ci.yml)。 |

## 定向复验

在协调者分配的候选工作树中核对 `git rev-parse HEAD` 和 `git status --short`。以下是可重跑的受影响检查，不等同于本页编写时执行过的命令。代理、端口和进程操作由测试替身控制；不要用实际服务启动或停机替代测试。

```sh
uv sync --locked --group dev
uv run --frozen --group dev pytest -q tests/test_orderflow_api.py tests/test_proxy_trading_audit.py
uv run --frozen --group dev pytest -q tests/test_market_live.py::LocalWebSocketTests \
  -k 'auth_origin_timeout_token_query_and_expiration or dynamic_subscriptions_shared_between_clients_and_separate_markets or authoritative_fanout_ordering_closed_candles_and_archive or late_final_previous_candle_updates_history_without_current_regression'
uv run --frozen --group dev pytest -q tests/test_manage.py tests/test_local_service_ports.py tests/test_managed_port_consumers.py tests/test_shot.py
uv run --frozen --group dev pytest -q tests/test_global_migration_wiring.py -k 'not real_postgres'
uv run --frozen --group dev pytest -q tests/test_research_two_stage_migration.py tests/test_research_two_stage_protocol.py
uv run --frozen --group dev python tools/check_frozen_strategy_identities.py --ci
uv run --frozen --group dev pytest -q tests/test_frozen_identity_gate.py tests/test_strategy_frozen_resume.py
```

需要验证实际 SQL 时，在不带现场 `.env`、应用连接串或交易凭据的隔离检出中，由测试操作者给 `QUANT_TEST_DATABASE_URL` 设置专属 PostgreSQL 17 的 `quant_test` 地址。核对目标数据库身份和实际收集到的用例，缺失测试连接造成的跳过不能当作通过。不要把测试命令对准业务数据库。

```sh
uv run --frozen --group dev pytest -q -rs tests/test_auth_database.py \
  tests/test_global_migration_wiring.py::test_real_postgres_missing_check_creates_nothing_then_explicit_migration_opens_business_pool \
  tests/test_database_migrations.py
```

## 已有证据与待补项

以下是原提交的记录，未在 `4ff2394` 重跑整套；在仓库有本地验收注记时，可用 `git notes --ref=quant-refactor show <提交>` 读回执。引用旧结果时，先对照受测源文件、依赖和夹具；测试文件相同而实现已变，不视为等价。后续提交按实际受影响范围核对和复跑。

- `c7f7366` 的整套后端（隔离 PG17）记录 3840 通过、57 跳过、3087 个子测试通过，见 `a7e0f23` 注记。已核对 `data_store.py`、`database_migrations.py`、`demo_schema.py`、冻结身份门禁脚本及对应测试文件内容一致；这不把原套件结果归给当前候选。`7bd47d6` 的代理 GET 定向测试记录 46 通过、59 个子测试通过；此后认证代理已改动，不能把这次 GET 计数直接算到当前候选。
- `36c2eda` 的端口定向检查记录 83 通过、11 个子测试通过；合成本机 TCP 验证占用 8890 后分配认证 8999、前端 9000，旧监听归属变更时代理返回 503。相关监听与代理文件未变；`manage.py` 随后调整了截图命令日志，`4ff2394` 保留与原验收 `76e8952` 相同的截图相关文件，原验收为 45 通过、5 个子测试。两项证据均不证明当前进程已切换。
- `83da4f3` 使用与 `a1359ad` 相同的两份联测文件，记录 Chromium → 真实 Handler → 隔离 PostgreSQL 17.11 一项通过。已验证查询故障脱敏 503、恢复后同一会话刷新；浏览器通过测试路由连接 Unix socket，未经过托管静态代理，也未走冷初始化失败路径。
- 当前冷启动数据库初始化抛出的部分 `RuntimeError` 未被 HTTP 数据库守卫转换为 503，留待独立切片。旧 `/api/locals/*` 的未知路径可能进入通用代理；未把版本化命名空间的 404 行为扩到旧合同。统计别名、旧列表及详情继续提供，未验证外部消费者切换或退役条件。
- 环境方面仍缺正式端口区间切换与前端产物切换回执。`d22f0a1` 的单项 Vite 严格类型对照去除了此次引入的 `TS2339`；原基线已有 `vxe-table.ts` 的 `TS2321`，不能记录为全仓严格类型绿灯或当前候选 CI 已通过。
