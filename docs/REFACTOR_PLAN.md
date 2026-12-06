# 量化工程重构计划

本计划把现有调用链逐步收敛到有明确业务归属的模块。每个 PR 独立验证、可独立回退。交易政策、验收轮次和实盘阶段继续以[产品与实盘计划](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/REFACTOR_PLAN_LIVE_TRADING_20261116.md)和当轮冻结证据为准。根目录的文件归位已完成，实际位置和保留规则见[仓库目录说明](REPOSITORY_LAYOUT.md)。下文各阶段继续说明调用链拆分、接口兼容和旧入口退役的目标及验收条件。

开发与审查按[项目规范](PROJECT_STANDARDS.md)、[业务分区](ARCHITECTURE.md)、[开发接口规范](DEVELOPMENT_INTERFACES.md)和[代码规范](CODE_STANDARDS.md)执行。以下阶段编号表示工程顺序，适合按依赖并行的切片仍通过文件范围约定避免并发写同一文件。

## 基线与优先级

| 现有边界 | 现状与要解决的耦合 | 首批交付 |
| --- | --- | --- |
| HTTP 和运维 | [core/api/auth_service.py](../core/api/auth_service.py) 同时负责登录、代理、认证后的本地数据读取和多个业务分发；子进程启动脚本统一归入运行包。订单流旧别名和研究子路由依赖前缀顺序。[core/runtime/manage.py](../core/runtime/manage.py) 组装依赖，并负责服务生命周期、数据库命令和前端发布；[统一入口 run.py](../run.py) 保留原有子命令、参数和退出码。 | 先迁一条只读 HTTP 请求，保留代理和认证合同。CLI 只在后续调用方迁移时调整组装。 |
| 行情与数据 | [market_live.py](../core/market/market_live.py) 处理浏览器实时订阅，[market_stream.py](../core/market/collection/market_stream.py) 负责采集、归档、缺口及恢复。[data_store.py](../core/storage/data_store.py) 同时持有连接池、通用文档、行情、账户及业务读写。 | 分别固定实时和归档契约，从一条订单流只读查询提取仓储边界。 |
| 研究与账本 | [research_registry_store.py](../core/research/research_registry_store.py) 继承 Demo 存储。协议、统计、产物和存储有独立模块，但有跨域账户和 SQL 耦合。[research_two_stage.py](../core/research/research_two_stage.py) 的 v2 留出入口仍拒绝执行票据。 | 先迁研究注册表读取和事务组装，保持原账本与 v2 拒绝合同。 |
| 风险、执行与 Demo | [core/execution](../core/execution) 内的计算与档位规则，与 [demo_execution_service.py](../core/demo/runtime/demo_execution_service.py)、[demo_runner_controller.py](../core/demo/runtime/demo_runner_controller.py) 的账户协调职责不同。部分存储层复用跨模块私有函数。 | 先厘清精确强平、档位和费用等合同，再逐步整理 Demo writer 的账户持久化和恢复边界。 |
| 前端 | [当前路由](../vben/apps/web-antd/src/router/routes/core.ts) 的公开预览使用固定样本，历史别名指向预览。认证入口、Vben 客户端和 Freqtrade 裸响应仍有各自合同。 | 先分离预览样本和业务接口 DTO，选择一条只读业务流程开启真实数据接入。 |

每个切片开始前，以目标分支的明确提交为基线复跑相关合同，记录环境、命令、实测结果、已知失败及跳过项。强平用例若有差异，先复核档位边界、公式和精度口径，再单独评审行为或断言的修订。与本切片无关的本地改动应独立保全。

## 执行顺序

`R0` 产出合同基线。`R1` 迁一条 HTTP 只读入口，`R2` 沿同一条调用链迁行情查询。`R3` 分成注册表查询和事务两次评审，`R4` 分成执行计算与 Demo writer 合同两次评审。`R5` 可先做前端纯预览拆分，真实只读接线依赖后端同一路由具备合同证据。`R6` 在调用方和发布版本完成迁移后逐项退役。每次增加一个有效的目标入口，就更新同一功能的所有者和旧入口退出条件。

### R0｜冻结可复验基线

- **首个 PR** 记录 HTTP 方法/路径/权限/错误、WebSocket 身份/时序、CLI 参数与退出码、数据库迁移域、产物或策略身份。利用已有订单流测试验证新旧别名、有数据、空数据、未认证与数据库失败。补齐确有缺口的同前缀未知路径等用例。范围限订单流入口测试及基线记录。
- **前置与验收** 记录目标分支 SHA、当前已知失败、隔离环境与调用方。用 `tests/test_orderflow_api.py`、`tests/test_auth_database.py` 和冻结身份 CI 检查为首批证据。补查 `/api/v1/*`、`/api/web/v1/*` 转发行为。合同不齐时明确缺项，不把用例输出当成整个系统验收结果。
- **回退与退役** PR 撤回仅影响记录与测试。旧路由先保留。后续只有在重放 fixture、客户端调用方与兼容期依据齐备时，才可删旧接口用例。

### R1｜迁移 HTTP 路由和用例边界

- **首个 PR** 把 `GET /api/locals/orderflow/surge-stats` 与旧 `GET /api/locals/database/orderflow-surges/stats` 映射到同一个只读用例。计划新增统计入口 `GET /api/quant/v1/market/orderflow/surge-stats`，沿用同一投影。`Handler` 继续处理请求、认证、CORS 和响应。用例接收已验证筛选和读取依赖，沿用现有查询及输出。只迁统计，订单流列表和详情稳定后用下一 PR 迁入。`/api/locals/*` 的未知路径是否停止落入通用代理，须单独核对调用方并作为兼容变更评审。
- **前置与验收** `R0` 合同已覆盖路径顺序。确认两条路径在有数据、空、无认证、坏参数和库不可用时返回原合同。确认普通 Freqtrade 和 webserver 转发、登录、本地预览、Demo 头与日志行为保持兼容。记录主路由与兼容路由的具体测试名。
- **回退与退役** 用单一接线点切回原用例，保留原请求和 store 依赖可运行。验收后删除被迁走的重复实现。旧 URL 作为薄适配保留，进入 `R6` 前不删除。

### R2｜分离行情读写和数据库实现

- **首个 PR** 从 `DataStore` 的 `surge_stats` 与 `read_orderflow_surges` 提取统计用例所需的最小查询边界。沿用 PostgreSQL 的排序、分页、时间边界和版本筛选，通过 `DataStore` 兼容入口接到同一查询实现。连接池、schema 检查和事务继续由当前数据库组装提供。后续才把已迁的 K 线查询或采集写入移到各自接口。
- **前置与验收** `R1` 已固定只读用例。运行 `tests/test_data_store.py`、`tests/test_orderflow_storage.py`、`tests/test_orderflow_api.py`。用隔离 PostgreSQL 17 对照查询行、边界、空值、价格精度和错误。涉及实时与归档交界时，分别用 `tests/test_market_live.py`、`tests/test_market_stream_klines.py`、`tests/test_market_stream_gaps.py` 与存储失败重放证明实时流和归档各自连续。
- **回退与退役** 先保持原表、索引、采集进程和 `DataStore` 方法签名，回滚为单入口接回。确需 DDL 时另开 PR，按[显式迁移](operations/data.md)与[隔离恢复](operations/data.md)核验，新旧进程兼容后安排实际切换。所有读取和写入调用方迁完才移除旧数据库方法。切换采集 writer 前须有旧 writer 停止与新进程重放证据。

### R3｜收敛研究的版本、查询和一次性消费

- **首个 PR** 从 `ResearchRegistryStore.get_family` 提取查询实现，由原公开方法委托，保留原表、账户范围及历史身份。`get_holdout` 读取领取与结果事件时持有事务锁，和 `claim_holdout` 一起留待事务切片。后续 PR 梳理 `register_artifact`、`get_holdout`、`claim_holdout` 与 `record_holdout_outcome` 的事务接口，先验证原领取合同时使用的连接与锁，再移除对完整 `DemoStore` 公共面的依赖。保留冻结时间窗、hash 计算和账户范围。
- **前置与验收** `R2` 已确定连接和事务边界。运行 `tests/test_research_registry_store.py`、`tests/test_research_two_stage_protocol.py`、`tests/test_research_two_stage_migration.py`、`tests/test_frozen_identity_gate.py`。以旧快照对照规范化结果、数据和策略身份、事件 ID、产物哈希。验证同身份重试、不同事实冲突、并发领取、提交失败和失败保留消费。`claim_holdout_v2` 在真实计算器和受信来源接通前继续返回拒绝结果。
- **回退与退役** 事务或存储切片在隔离库记录领取、尝试及结果事件的身份、状态、顺序和摘要。用拟回退版本复读同一证据，验证终态保留、已消费票据无法再次领取。旧读取封装在调用方迁完后删除。把 v2 研究能力接入可执行流程需另立任务并验证两阶段证据一致性。

### R4｜分开纯计算、交易事实和 Demo writer 生命周期

- **首个 PR** 独立解决已知强平断言的合同歧义。后续切片选择一条只计算不发单的调用链，例如 `LiquidationModel` 与 `tier_math` 的档位边界。用独立预期覆盖长短方向、档位端点、mark/trade、价格 tick 和精确金额。计算保持当前模块，只有调用方和目标模块已有清晰归属才移动代码。
- **下一 PR** 以 `core/demo/runtime/demo_writer_composition.py` 为显式组装入口，把 `DemoCommandStore` 的接受、领取、状态查询与 `DemoRunnerController` 的账户动作区分开。先让 `get/events` 等读取合同适配现有账本，再整理领取、回执、保护和交接的状态机。依赖包含只读账户来源、命令账本和 venue adapter。一个账户只保留一个能发命令的 writer，接线前证明旧进程的锁和归属。
- **前置与验收** 计算链可在 `R0` 后并行，账户持久化依赖 `R2`。运行 `tests/unit/execution/`、`tests/test_demo_command_store.py`、`tests/test_demo_writer.py`、`tests/test_demo_controller_handoff.py`、`tests/test_demo_native_protection.py` 与 `tests/test_demo_round_trip_costs.py`。用离线 adapter 和隔离库验收重复、未知提交、部分成交保护覆盖、确认新保护后撤旧、重启恢复、回执失败和风控暂停。组装验证无副作用，启动预检核对身份与旧进程状态，激活与每轮执行核验排他锁和写入权。读到未知状态时先查原请求和订单。
- **回退与退役** 通过单一组装入口恢复原读取与协调实现。切换 Demo writer 时暂停新增风险，盘点未领取、已领取和结果未知的命令，核对实际仓位、普通单和条件单。确认旧进程不再接收新执行、释放写入锁，再由接管方取得账户写入权。用命令 ID、状态和事件摘要验证回退版本可继续读取未决事实，保持风险锁、近期成交和有效原生保护。旧提交路径在相应账户的接管、恢复和审计验收后逐项移除。

### R5｜前端按业务归属接线

- **首个 PR** 选 `vben/apps/web-antd/src/views/preview/DeskPreview.vue` 的一块展示功能，明确固定样本归属和组件输入，复用现有展示组件及预览测试。公开 `DemoPreview.vue` 继续读取静态样本。后续真实只读页面采用认证路由和明确的数据来源，选择已在 `R1/R2` 核对的订单流统计作为首条业务链。沿用 `src/api/request.ts` 与 Freqtrade 客户端的各自序列化合同。
- **前置与验收** 预览拆分在 `R0` 后即可开始。真实接线须有已验证接口、身份、授权和响应样本。运行 Vitest、类型检查、构建，从真实 `dist` 跑 `e2e/demo-preview.spec.ts`、`e2e/legacy-removal.spec.ts` 和相关业务 fixture，确认公开预览无账户调用。真实用例覆盖空、未授权、错误、过期请求切换、账户隔离；截图为显示证据，合成 fixture 的范围单独记载。
- **回退与退役** 保持独立路由注册，切回既有预览和兼容别名。真实页面数据源和操作入口按功能逐项开启。旧前端目录和 API 客户端只在路由、菜单、外部入口与浏览器检查都确认无引用后移除。

### R6｜退役旧入口与复查依赖

- **首个 PR** 只选一个已迁移、已宣布替代路径且无剩余调用方的薄适配。代码、文档、脚本、前端路由、调度作业和外部已知客户端共同核实。查询和写入分别处理，已启用的生产写路径需有独立切换和恢复证明。
- **前置与验收** 在 PR 列出启用的新路径、涉及的支持版本、迁移公告或消费者确认、旧入口观察证据、历史数据和权限影响。重跑 `R0` 基线、相关调用链测试和最新 PR 检查。检查反向 import、并行实现、双写、前端直连和可清理的弃用标记。应用状态的成功回执以相应环境证据为准。
- **回退与退役** 保留可定位的提交和兼容恢复方法，必要时恢复薄适配指向同一实现。已经发生的交易和研究事实按账本追加规则处理，应用代码回退不倒回数据库。冻结身份、SQL 迁移历史、真实持仓和批次证据长期保留。

## 目录迁移和根层收口

根目录只保留 `run.py` 一个启动入口，其他受管服务脚本归入运行包。验证一键启动、按服务筛选、日志跟踪、后台启动及明确停止，并用当前工作区的真实路径和参数辨认进程。SQL 资源迁入各自存储域，核对原迁移字节、编号和归档。研究资源保留冻结身份，历史产物和规则回查固定提交。后续改动按[目录验收规则](REPOSITORY_LAYOUT.md#目录变更怎样交付)核对导入与归档。

## 每个 PR 的交付记录

记录变更前后调用链、业务归属、预期入口、依赖方向、实际文件范围、兼容期限或删除条件、验证环境与结果、回退动作。描述是否触及存储、运行进程、接口或策略身份。纯结构迁移用相同输入对照行为；行为变更写出原行为、新行为和兼容决定。发现存量失败时，引用对照基线，缺环境、跳过与失败分别标记。

本计划记录各阶段的目标和验收条件。每个切片的完成状态以合入提交、可复验的测试证据和适用的运行回执为准。代码合入、进程交接与旧入口退役分别记录。
