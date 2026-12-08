# 业务分区与模块边界

本文规定 Crypto Quant Terminal 的业务归属、依赖方向和扩展位置。表中列出的文件用于定位当前实现。随重构逐条迁移调用链，目标边界在相应切片验收后才视为已落地。外部接口见[开发接口规范](DEVELOPMENT_INTERFACES.md)，文件归位见[仓库目录说明](REPOSITORY_LAYOUT.md)，实施顺序见[工程重构计划](REFACTOR_PLAN.md)。

## 1. 各域负责什么

| 业务域 | 职责与权威事实 | 当前实现入口 | 跨域出口与边界 |
| --- | --- | --- | --- |
| 入口与身份 | 会话认证、当前用户及权限、HTTP 路由、上游代理。身份配置和用户存储提供认证事实。 | `core/api/auth_service.py`（实现）、`core/runtime/entrypoints/`（内部服务入口）、`core/runtime/runtime_config.py`、前端请求层 | 认证后调用用例，适配已有响应。代理、页面和请求参数都不能赋予账户或策略准入资格。 |
| 行情与数据质量 | 市场订阅、逐笔、盘口、K 线、资金费、归档、缺口与数据可用性。交易所归档及其清单提供原始证据，PostgreSQL 提供已入库查询。 | `core/market/collection/market_stream.py`、`core/market/market_live.py`、`core/market/storage/candle_archive.py`、`core/storage/data_sync.py` | 输出带交易所、市场、合约、周期、来源及时间的行情和质量状态。实时展示、归档完成和冻结输入是三个可分别核对的状态。 |
| 因子与信号 | 从可用行情计算因子、特征和策略信号。冻结策略或因子版本定义计算规则。 | `core/market/features/orderbook_features.py`、`core/research/strategies/strategy_signals.py`、`strategy_*_signals.py` | 输出带输入指纹和决策时点的特征或信号。固定输入可复算。信号不直接生成交易所副作用，标签计算与信号可见输入隔离。 |
| 研究与回测 | 预注册、切窗、运行、统计、候选选择和证据归档。冻结研究协议、尝试记录及已校验产物定义研究结论。 | `core/research/strategies/strategy_simulation.py`、`bot/run_backtest_task.py`、`core/research/research_protocol.py`、`core/research/research_statistics.py`、`core/research/research_registry_store.py` | 输出运行状态、统计证据和候选身份。留出领取由持久事务管理。研究候选可提交下一阶段预检，交易许可由相应验收和批准域判断。 |
| 风险与执行模型 | 价格和数量精度、滑点、费用、资金费、保证金档位、强平和风险判定。冻结风险政策及已核验的账户、合约和模型输入定义计算口径。 | `core/execution/`、`core/demo/policy/demo_risk.py`、`core/demo/policy/demo_entry_decision.py`、`core/demo/runtime/demo_safety_runtime.py` | 输出风险结论、拒绝原因、预算和保护要求。纯计算与持久预占、交易所访问分别测试。发现未知或证据不足时由应用用例调用现有风控门槛。 |
| 交易执行与账户对账 | 幂等命令、订单及条件单生命周期、保护、持仓、成交和资金流对账。交易所事实及其可追溯归档是外部执行证据，交易账本记录本地状态与处理历史。 | `core/demo/runtime/demo_writer.py`、`core/demo/runtime/demo_runner_controller.py`、`core/demo/runtime/demo_execution_service.py`、`core/demo/exchange/binance/binance_demo_adapter.py`、`core/demo/policy/demo_account_reconciliation.py` | 写权限只在经批准的执行入口，由账户范围唯一 writer 持有。Demo 与实盘各自绑定环境、账户和账本。提交回执、实际成交、原生保护确认和账本对账分别记录。 |
| 验收、审批与审计 | 汇总所属阶段的证据，输出门槛状态，记录人工批准及历史。裁定绑定环境、账户、冻结策略、阶段与轮次。 | `core/demo/policy/demo_acceptance.py`、`core/demo/evidence/demo_acceptance_service.py`、`core/research/research_ledger.py`、`core/execution/audit/trading_audit.py` | 输出可追溯的裁定与批准。展示、代码发布和启动回执各有自己的证据。审批与执行按场景显式衔接。 |
| 持久化与外部适配 | PostgreSQL 连接、事务、仓储、版本迁移，以及交易所、文件、旧 SQLite 和 Freqtrade 的读写适配。 | `core/storage/data_store.py`、`core/demo/storage/demo_store.py`、`core/market/storage/`、`core/storage/sql/migrations/`、`core/demo/storage/sql/migrations/` | 仓储提供明确的查询、追加和原子变更能力。数据库对象按迁移域管理。旧 SQLite 交易库通过只读同步接入，私有产物通过受控路径访问。 |
| 运维与交付 | 运行配置、服务启动与监督、健康、归档、备份恢复及代码发布。进程身份、运行回执、工作流和实际归档各提供相应证据。 | `run.py`、`core/runtime/service_supervision.py`、`core/runtime/runtime_health.py`、`tools/database_backup.py`、`.github/workflows/` | 从 `run.py` 编排启停、监督、端口、合流日志及健康检查；独立调度的研究作业按自己的状态验证。真实数据库迁移按[显式迁移流程](operations/data.md)执行。 |
| 前端工作区 | 依业务域展示数据、收集交互和呈现状态。路由与页面配置提供导航事实，后端响应提供状态事实。 | `vben/apps/web-antd/`、`src/main.ts`（相对前端应用） | 页面经所属域 API 客户端访问后端。当前应用只开放认证后的只读市场行情；领域页面通过各自的 API 边界读取事实。金额、审批、订单和风险结论使用后端证据，页面负责映射和显示。 |

## 2. 依赖方向与运行边界

```text
页面 → 前端 API 客户端 → HTTP / WebSocket 入口
CLI / 后台任务 ─────────→ 应用用例 → 领域规则
HTTP / WebSocket 入口 ──→ 应用用例 → 仓储 / 外部能力接口
启动入口 ───────────────→ 组装用例与 PostgreSQL、文件和交易所适配器
```

- HTTP、WebSocket、CLI 和任务入口负责解析、授权、调度和输出适配。应用用例接收带类型的参数，管理事务和调用顺序。跨入口复用行为时调用同一个用例。
- 纯领域规则接收已验证的事实与明确的时钟输入，返回结果、拒绝原因或待提交意图。它们不依赖路由、页面、配置文件、数据库连接或实际网络。存储、交易所、时间与文件能力由调用方传入，优先沿用已有可替换的接口。
- 跨域经明确的查询、命令或事件契约传递事实。使用方引用稳定身份，不访问对方私有函数和表来重算业务规则。新增跨域调用先明确谁拥有状态、谁负责重试以及哪个边界落审计。
- 读请求按所属契约读取已存在事实。训练、回测和持续执行由后台任务处理。需要命令入队时返回接受状态和稳定身份，最终状态用后续查询或事件表达。
- 应用启动处集中选择实际适配器及配置。交易执行能力只交给对应环境的 writer。迁移期间兼容入口可以转发到同一实现，避免在两个入口各判断一次风险、各写一次业务事实。

## 3. 新功能放在哪里

| 变更 | 首先检查的位置 | 合理的新增范围 |
| --- | --- | --- |
| 新数据、字段或交易所 | 行情身份、现有市场适配与归档合同 | 在数据域扩展能力，标注来源、版本、覆盖和不可用场景，经公开结构给研究和前端消费。 |
| 新因子或策略 | 现有信号与冻结策略注册 | 先确定输入和版本，在信号/研究域增加可复算实现。交易执行从原有受控用例获取审批后的意图。 |
| 新风控或执行能力 | 已有风险政策、模型、预占与执行入口 | 在所属域扩展规则并给出边界测试，让已有调用点复用同一个规则。按计划版本化保留既有研究身份。 |
| 新操作或页面 | 同域用例、现有路由和客户端 | 先补足已有用例或 API 合同。页面只新增该域交互和状态映射。 |
| 新数据表或事件 | 已有权威对象、审计与迁移域 | 先说明与现有数据的关系、唯一身份、保留和重放方式，再决定是否增加结构。 |

## 4. 防止重复实现长期保留

1. PR 写明新增功能归属、现有入口、权威状态以及依赖变化。出现两个位置都能处理同一事实时，先查清调用方和历史原因，指定后续统一入口。
2. 同一业务行为只有一处负责计算和写入。兼容层仅翻译路径、身份或响应，记录消费方、迁移切片、对照证据和明确退出条件。影子验证只生成比较证据，生产写入保持一个所有者。
3. 一次提取沿一条可测调用链完成。先覆盖现行行为，再替换依赖或迁移实现，最后在确认调用方切换后删除旧实现。结构调整与业务裁定变化分别展示与审查。需要改变冻结规则时按原协议新建版本。
4. 新增公共工具前确认存在多个实际调用方和稳定语义。跨域共用层仅承载明确的技术能力或共享值对象。域专用逻辑留在域内，逐步收敛现有根目录模块。目录结构随已迁移代码形成。
5. 对新增开关或临时路径写清默认行为、责任人、何时停止读写和删除条件。发布兼容涉及外部消费者时注明弃用版本与迁移方式。删除前查代码、运行配置、冻结身份、日志和消费者证据。
