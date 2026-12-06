# 量化开发接口规范

本文约定前端、HTTP、WebSocket、运维 CLI、领域用例及存储之间的接口。第一节描述当前代码已接线的入口，发布和运行状态另以对应环境的回执为准。后续带“目标”标记的版本化路径、消息字段和状态码属于重构合同。目标示例须在对应接线 PR 验收后才视为可用。调度顺序见[工程重构计划](REFACTOR_PLAN.md)，代码和交付标准见[项目规范](PROJECT_STANDARDS.md)。

## 1. 现有入口与兼容范围

| 入口 | 当前职责和合同 | 演进方式 |
| --- | --- | --- |
| `core/runtime/serve_web.py` | 供应前端静态文件，按路径转发 `/auth/*` 和 `/api/*` 到认证代理。当前静态代理处理 GET、HEAD、POST、PUT、DELETE 和 OPTIONS。 | 保留同源浏览器入口。新接口沿既有代理链验证，新增 HTTP 方法时同时核对代理和后端。WebSocket 使用独立入口。见[静态服务](../core/runtime/serve_web.py)。 |
| 认证代理的 `/auth/*` 和 `/api/locals/*` | 认证以及本地业务路由共用 `Handler`。部分入口按路径前缀分派。现有迭代查询使用 Bearer，返回裸 JSON。Demo 路由先于通用代理分派，并经专用 guard。 | 用精确方法和路径匹配切出领域路由。把原认证、方法、参数、响应及错误状态保留在兼容层。陌生的新量化路由在自己的命名空间结束分派。见[认证和本地路由](../core/api/auth_service.py)、[迭代投影](../core/api/iterations_api.py)及[Demo 路由](../core/demo/demo_api.py)。 |
| 订单流读取 | 登录后的 `/market/orderflow-stats` 页面经[订单流客户端](../vben/apps/web-antd/src/api/orderflow/index.ts)读取 `GET /api/quant/v1/market/orderflow/surge-stats`。统计归行情数据域，由认证入口验会话，读取 PostgreSQL 的订单流观测与成熟结果。 | 两个旧统计 URL 复用同一校验和投影；列表和详情保留原路由。见下方合同及[订单流 HTTP 测试](../tests/test_orderflow_api.py)。 |
| Freqtrade `/api/v1/*`、`/api/web/v1/*` | 分别供交易引擎和研究实例访问。第二条路径转发前去除 `/web`。Freqtrade 使用裸 JSON，`ftClient` 也承担部分已有 `/locals/*` 请求。认证代理代持上游凭据，受控交易写入按门禁和审计处理。 | 保留在上游适配器，维护两类实例的请求范围。新增量化用例通过领域客户端访问。见[代理实现](../core/api/auth_service.py)、[Freqtrade 客户端](../vben/apps/web-antd/src/api/freqtrade/client.ts)及[现有 API 调用](../vben/apps/web-antd/src/api/freqtrade/index.ts)。 |
| 前端通用 `requestClient` | `request.ts` 按 Vben 的 `{code,data}` 信封和成功码 `0` 解包。应用会话的失效处理会核对请求发出时的令牌。 | 量化 API 客户端单独声明裸 JSON 的请求和响应类型，复用认证与传输机制。Vben 和 Freqtrade 的解包规则在各自的适配器处理。见[Vben 请求层](../vben/apps/web-antd/src/api/request.ts)。 |
| `core/market/market_live.py` | `/ws/market` 提供图表行情，`/health` 提供进程内部状态；图表用历史快照加增量更新。`core/market/collection/market_stream.py` 负责独立的市场采集与持久化。 | 图表推送、历史读和入库只能通过约定的事件或查询数据交接。保持已有订阅、首帧鉴权及恢复行为。见[实时行情实现](../core/market/market_live.py)与[行情采集说明](domains/market.md)。 |
| `run.py`、回测包装器 | `run.py` 管理服务生命周期和数据库操作。`bot/run_backtest_task.py` 启动隔离回测并产出运行证据。 | 保留子命令、参数、退出码和机器可读结果。调度完成后通过已有证据入口报告验收。见[本机运维](OPERATIONS.md)与[回测证据](domains/research.md)。 |
| Demo 命令账本及 writer | `DemoCommandStore` 已实现被动命令入账、读取和单次领取。仓库有 writer 实现与组合入口。当前 Demo HTTP 的控制路径沿用原控制器，账本提交与查询的 HTTP 合同尚未接线。 | 接线前明确账户所有权、冻结绑定和旧入口的迁移顺序。见[命令账本](domains/demo-execution.md)、[writer 组成](../core/demo/runtime/demo_writer_composition.py)和[旧 HTTP 控制器](../core/demo/demo_api.py)。 |

现有读取示例是 `GET /api/locals/iterations?limit=20`。认证成功返回 `200`，裸 JSON 对象包含 `generated_at`、`total` 和 `items`。`limit` 接受 1 到 100，省略为 50。详细查询使用 `/api/locals/iterations/{run_id}`，身份不存在时返回 `404`，无会话返回 `401`。接口通过已同步的迭代事实生成受限视图，请求给出的 `run_id` 只用于受校验的身份查询。此例用于迁移前后兼容对照。见[迭代路由测试](../tests/test_iterations_api.py)。

**订单流统计合同。** 统计 GET 使用 Bearer 会话和裸 JSON，`market` 与 `timeframe` 分别默认且仅支持 `futures`、`5m`；可选 `pair` 支持 `BTC/USDT:USDT`、`ETH/USDT:USDT`，省略时汇总两者。成功返回 `200`，包含 `summary`、`pairs`、`warmup` 等字段。空样本保留零计数，未知指标以 `null` 表示，可用的真实零值仍为数字 `0`。无有效会话返回 `401`，已识别的筛选参数无效或重复返回 `400`，没有兼容读取接口或捕获到数据库访问错误时返回 `503`；这些错误响应仍使用 `detail` 字段。[订单流查询](../core/market/orderflow/orderflow_queries.py)负责筛选和投影，`DataStore.surge_stats()` 委托[订单流仓储](../core/market/storage/orderflow_storage.py)查询 PostgreSQL。

版本化入口与两个旧统计 URL（`GET /api/locals/orderflow/surge-stats`、`GET /api/locals/database/orderflow-surges/stats`）共用同一用例。列表仍通过 `GET /api/locals/orderflow/surges` 与 `GET /api/locals/database/orderflow-surges` 读取，详情继续在这两个路径下追加 `/{event_id}`。当前代码保留这些兼容入口；待核实发布、切流及外部调用方迁移证据后，再按[重构计划](REFACTOR_PLAN.md)的 R6 退役条件处理。

## 2. 接口归属与依赖

正常调用链为页面或终端 → HTTP/WS/CLI 适配器 → 应用用例 → 领域规则和用例所需的依赖接口。进程启动处组合 PostgreSQL、交易所、文件归档和时钟等实现。领域代码负责计算、身份约束和状态转换。适配器负责协议转换、认证和外部 I/O。跨域读取使用拥有该事实的查询接口或已发布证据，跨域写入交给该域用例。见[业务分区与模块边界](ARCHITECTURE.md)。

- **HTTP/CLI。** 解析参数、核验身份、限制请求大小，构造应用层请求，并把用例结果翻译成状态码或退出码。同一行为有多个入口时，应复用用例和校验。请求处理器不连接交易所下单、启动训练或持有后台循环。
- **用例。** 每个用例负责一项清楚的业务动作或查询。参数、可空性、调用者、幂等范围、事务和失败结果应可在签名、请求模型或接口文档中找到。有外部依赖才在用例调用处注入类型明确的接口，避免通用仓储和多层透传。跨模块使用公开接口，历史私有 helper 调用随具体切片迁移。
- **领域。** 价格档位、研究裁定、保护单约束等规则各由所属领域实现。交易所、数据库行及 HTTP 请求先转为有单位和范围的领域值。领域计算不依赖 UI、HTTP 对象、连接池或原始交易所响应。
- **存储与执行。** 表、账本、迁移域及批量游标由对应存储实现负责。只读视图从已提交事实投影；具有权限的 writer 独占账户执行。前端、只读服务和研究 worker 通过相应查询接口读取状态。
- **前端。** 领域客户端是页面访问接口的入口。投影到页面模型的转换集中在领域客户端或其相邻映射模块，页面负责交互与显示。切换账户、环境、策略或运行时取消旧请求，或在更新状态前核对请求身份，使旧响应无法覆盖当前选择。

## 3. HTTP 合同

新量化接口采用独立版本命名空间，建议路径形态为 `/api/quant/v1/<领域>/<资源>`。在通用 `/api/*` 代理之前接管该命名空间，未匹配的路径或方法在本地结束分派。启用一条路由时应同时交付方法、路径、入参、成功和失败响应、认证授权、所属数据来源、性能边界及兼容测试。只读 GET 不创建任务、迁移 schema 或发送交易命令。会刷新外部事实、落账或改变状态的操作使用有名的显式用例和相应的写入口。

| 合同项 | 新接口约定 |
| --- | --- |
| 路由与参数 | 方法和路由精确匹配。资源 ID 有明确长度和字符范围。区分缺失、空字符串与 `null`。控制命令使用严格 JSON 对象，拒绝重复键、未知字段和超出限额的请求。列表声明默认值、最大页长、排序与稳定分页键；账户、环境或过滤条件变化后重新分页。 |
| 身份与授权 | 先确认有效会话，再核对目标环境、账户、动作和资源访问权限。对象 ID 只用于定位，actor、权限及冻结哈希由可信服务端身份和绑定解析。写入口保留当前守卫，浏览器控制动作沿用 Demo 的本机访问、Bearer、允许的 Origin 及 JSON 要求，任何后续授权扩展须在其迁移任务中明确。 |
| 成功响应 | 新量化接口使用明确类型的裸 JSON。风险和验收投影包含 `environment`、`account_id`、`strategy_version_id`、`run_id`、`as_of`、`data_quality`、`cost_completeness`、`status` 和 `reason`。适用的空值和枚举在单接口合同中定义。列表中 `items: []` 表示成功读取的空集合。 |
| 失败响应 | 新接口统一返回稳定的 `code`、可展示的 `message`，可带 `request_id` 关联日志。`400` 表示参数或请求格式无效，`401` 表示会话缺失或无效，`403` 表示当前身份没有权限，`404` 表示资源或路径不可用，`409` 表示状态或幂等冲突，`503` 表示所需服务暂不可用。方法、内容类型、体积限制分别按路由约定返回 `405`、`415`、`413`。第一节列明的现有入口沿用其 `detail` 等字段。 |
| 时间和数值 | 每个字段声明观测时间、可用时间或处理时间及单位。目标 API 的交易时间使用 UTC ISO 8601 或明确命名的 *_ms 字段；时间窗口指定边界，研究默认遵循冻结协议的左闭右开区间。自然日验收明确时区和边界。新增精确金额、数量和费率使用有效十进制字符串，服务内部使用 `Decimal`、`NUMERIC` 或等价精确运算。页面格式化只用于显示。已有数字字段转换类型要走版本迁移。 |
| 质量与未知 | 成功返回的快照仍可处于 `stale`、`unknown` 或其他已约定的质量状态。数据缺失用 `null` 配原因，显式零值来自已核对事实。读取失败由错误合同承载，页面同时显示快照的时间和适用环境。 |

尚未接线的目标只读示例为 `GET /api/quant/v1/risk/accounts/demo-example?environment=binance_demo`。服务端在授权范围内读取已提交快照。以下数据是示例响应，表示快照存在而费用未齐。页面保留该状态与时间。

```json
{
  "environment": "binance_demo",
  "account_id": "demo-example",
  "strategy_version_id": "strategy-v1",
  "run_id": "demo-run-01",
  "as_of": "2026-12-06T09:00:00Z",
  "data_quality": "complete",
  "cost_completeness": "unknown",
  "status": "not_estimable",
  "reason": "funding_coverage_unknown",
  "net_pnl_usdt": null
}
```

## 4. 写入、事务与结果确认

1. **先持久化请求。** 用例使用按环境和账户限定的稳定幂等键。核验 actor 与冻结绑定，在同一事务内保存意图及接受事件，提交后才返回收据。重试使用原键并比对规范化输入，精确重试返回原身份及已持久状态。相同键对应不同动作、范围、原因或 actor 时返回冲突。客户端发送时间的变化是否参与比较应写进单接口合同。
2. **事务内核对状态，事务外执行外部调用。** 仅应用用例和存储边界决定原子写入范围。同一事务复用连接，用唯一约束、行锁或所属域的锁策略处理并发。交易 writer 在持有账户执行权的上下文内领取单次动作票据，提交后才产生外部副作用。命令 ID、订单 client ID 和归档证据 ID 的命名空间分别维护。
3. **查询结果。** 接收、领取、应用与业务最终事实分别记录。请求超时、响应丢失或外部提交结果未知时按原身份先查询状态。未知订单依原 client ID 核对普通单、条件单、成交及仓位，记录观察和必要的后续人工处置。归档引用和内容摘要一起核对；有处置状态也须独立验证实际成交、对账及批准。
4. **保持可恢复。** 明确崩溃点、可重试条件、修正事件和恢复依据。追加型账本保留原事件；精确重放仅返回既有结果。服务初始化核对 schema，安装或升级走显式迁移，查询与命令入口各有清楚的可用性和失败语义。见[数据库迁移](operations/data.md)及[命令账本](domains/demo-execution.md)。

尚未接线的目标命令示例使用 `POST /api/quant/v1/demo/accounts/demo-example/commands`、`Idempotency-Key: cmd-example-01` 和请求体 `{"kind":"pause_entries","reason_code":"operator_pause"}`。服务端解析可信 actor 与冻结绑定。首次成功入账返回 `202`，可按 `Location: /api/quant/v1/demo/accounts/demo-example/commands/cmd-example-01` 查询。精确重试使用同一地址和身份，返回既有状态。未知状态先用这条 GET 查询。例中的键、字段和 HTTP 状态是拟定映射，供接线 PR 验证。当前账本对 `pause_entries`、`reconcile_owned` 和各自原因码有明确定义，HTTP 接线沿用该范围。

```json
{
  "command_id": "cmd-example-01",
  "status": "accepted",
  "committed": true,
  "execution_complete": false,
  "acceptance_eligible": false,
  "production_authorized": false
}
```

读取返回的 `accepted` 表示已入账，`claimed` 表示 writer 首次领取，`applied` 表示控制动作已按账本提交证据。`rejected` 表示拒绝，`unknown` 表示结果待核对，需要保留原命令身份并继续观察。单次执行票据只在首次提交领取事务后交给持有账户执行权的 writer。当前暂停命令的 `accepted` 只证明排队，接线阶段须以持久风险栅栏的验证结果决定何时可以展示暂停已生效。

## 5. WebSocket、CLI 与日志

- **WebSocket。** 现有 `/ws/market` 拒绝带 query 的连接，并用首条 `{"type":"auth","token":"<会话令牌>"}` 鉴权。收到 `{"type":"ready"}` 后发送 `{"type":"subscribe","subscriptions":[{"pair":"BTC/USDT:USDT","timeframe":"1m"}]}`。服务端由交易对推导市场，订阅消息表示完整集合。以已定义的行情身份合并 K 线，重连后用 REST 历史核对缺口，收盘事实和旧版本按合并规则处理。现有 Freqtrade 消息流使用独立地址和认证，返回的地址含令牌，日志先脱敏。新增消息应声明版本、身份、观测时间、顺序、重复与断线恢复语义。缓冲和并发设上限。见[图表行情](domains/market.md)、[旧消息流](../core/api/auth_service.py)和[WebSocket 测试](../tests/test_market_live.py)。
- **CLI。** 人工从仓库根目录使用 `uv run python run.py` 一键启动并跟踪日志；自动化启动时明确传 `start --detach`，其余操作传对应子命令。查询与变更各有命令，`run.py status` 与 `run.py db check` 用于检查，`run.py db migrate` 明确执行迁移。兼容现有返回码和结构化输出。实现有机器调用方时，将 JSON 协议写在 stdout，诊断走 stderr 或既有日志入口。运行、发布与阶段验收的完成依据分别记录。
- **日志。** 访问日志主要记录方法、脱敏路径、状态和耗时。业务写入保留授权主体、操作身份和证据引用，按对应审计存储要求保存。令牌、凭据、连接串、完整请求和未经脱敏的上游正文留在各自的可信边界。日志和错误响应使用稳定原因码，必要时用请求标识关联。见[API 访问日志](OPERATIONS.md)。

## 6. 接口演进与交付

1. PR 先列出现有调用方、权威数据、边界变化和新增或变更合同。已有字段的删除、改名、类型或单位变化、权限变化及错误语义变化需要兼容策略。可选新增字段也需确认旧客户端会忽略。枚举扩展前验证客户端能处理未知值。
2. 对旧入口先留合同用例。可用同一底层用例提供旧映射和新映射，选择一条真实调用链迁移。读路径可以离线对照，写路径必须核对只存在一个执行权威。回退保留可重放数据与证据，兼容层退役条件写入重构计划。
3. 验证至少覆盖受影响的成功场景和失败边界。涉及认证与路由时核对无会话、权限不足、未知路径、错误方法与代理边界；涉及精确业务值时核对类型、舍入、空值与阈值；涉及命令时核对事务失败、精确重试、冲突、并发、超时和未知结果；涉及页面时核对过期会话、迟到响应、真实零值与未知状态。参见[Demo HTTP 测试](../tests/test_binance_demo_api.py)、[命令账本测试](../tests/test_demo_command_store.py)、[writer 测试](../tests/test_demo_writer.py)及[前端会话测试](../vben/apps/web-antd/src/api/__tests__/session.test.ts)。
4. 用仓库现有 CI 验证改动，数据库契约使用独立 PostgreSQL 与隔离 schema，浏览器验证以真实构建和离线夹具覆盖交互。交接记录实际命令、证据、失败和跳过项。接线和生产启用状态各自归档。见[PR 流程](PROJECT_STANDARDS.md#5-pull-request-流程)。
