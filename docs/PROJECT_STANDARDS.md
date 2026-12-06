# 量化项目规范

适用于 Crypto Quant Terminal 的开发、研究、审查和交付。版本号、工具链和检查命令以当前提交的项目配置和工作流为准。实验和交易门槛以该轮绑定的冻结协议及对应阶段的验收规则为准。历史台账记录当时的结果，引用时注明日期、版本和适用范围。

| 开发时要确定的问题 | 参考 |
| --- | --- |
| 功能归哪个业务域，由谁读写状态，依赖哪些模块 | [业务分区与模块边界](ARCHITECTURE.md) |
| 怎样新增或变更 HTTP、WebSocket、CLI、存储与交易接口 | [开发接口规范](DEVELOPMENT_INTERFACES.md) |
| Python、Vue 和 TypeScript 如何实现与验证 | [代码规范](CODE_STANDARDS.md) |
| 怎样拆分当前代码，兼容期怎样结束 | [工程重构计划](REFACTOR_PLAN.md) |

## 1. 开发与协作

- 开工前确认目录、分支、HEAD 和工作区状态。先约定目标、验收条件和文件范围，再开始写入。同一文件由一名负责人修改。可并行安排只读调查、独立复算和审查。
- 量化联合开发由 Codex 总调度及整合 Git。实现由 Claude 优先承担，MiMo 可分担；MiMo 和 DeepSeek 独立审查，DeepSeek 与 Gemini 参与方案决议。代理未返回结论或认证不可用时记录实际情况，由调度方安排替代审查。实施人不为自己的改动充当独立审查者。
- 在团队的交接记录中写明负责人、文件范围、基线和预期证据。交接时列出实际变更、验证命令、通过、失败或跳过情况，以及未解决的问题。维护者根据实际收到的交付证据安排复验。
- 每次变更保持范围可审查。发现并发改动时先核对归属。暂存时逐项选定本次文件，提交后检查工作区。未验收的有用改动保存在命名的本地分支或快照，记录恢复方式。数据库、WAL、采集数据、凭据和日志按各自的运维流程管理。
- 在[开发台账](DEVELOPMENT_LEDGER.md)记录涉及行为、研究裁定、数据库、发布流程或其他需要交接的变更。记录应能定位到提交、运行身份或产物，并注明环境、时间、验证范围和限制。

## 2. 工程与测试

| 范围 | 实施要求 | 验证方式 |
| --- | --- | --- |
| Python 与依赖 | 使用 Python 3.15 和 uv。改变依赖时同步 `pyproject.toml` 与 `uv.lock`，维持服务、交易和训练依赖边界。新接口和外部输入明确类型、单位和失败行为，在边界校验后交给领域逻辑。 | 拓展或修改运行行为时验证相关 pytest 用例，对改动的 Python 文件执行适用的 Ruff 检查。依赖改动执行 `uv lock --check`。 |
| 金额和风险 | 金额、费率、数量及交易所精度边界按所属接口使用有限十进制值、精确比例或整数单位。先验证来源、单位和有效范围，在协议规定的位置舍入。新增风险、订单和账本接口的精确金额与数量用十进制字符串，旧接口按当前合同兼容。页面舍入只用于显示。 | 风险阈值、tick、档位端点和精确账本金额使用独立预期值。仅在算法明确给出误差边界时使用有依据的容差。涉及身份、序列化或跨层转换时复用契约测试模式，验证正常输入和拒绝边界。 |
| 前端和 API | Node、pnpm 和依赖以 `vben/.node-version`、`vben/package.json` 和锁文件为准。现行应用入口位于 `vben/apps/web-antd/`，沿用 TypeScript 类型、请求层和各接口响应合同。区分空数据、未知、读取失败和真实零值。切换账户、环境或任务时，旧请求的迟到响应不得覆盖新选择。 | 运行受影响的 Vitest、类型检查和生产构建。涉及路由、交互或状态时，按需验证从真实 `dist` 加载的 Playwright 流程。固定演示和请求桩仅证明其覆盖的页面行为。 |
| 数据库与运维 | 服务初始化只检查 schema。通过显式迁移入口变更数据库，按所属迁移域提交新版本并保留既有迁移和校验和。接管旧 schema 按运维流程提供备份校验及隔离恢复回执。 | 使用专用测试数据库与隔离 schema 验证新装、升级或接管、失败回滚及重放。核对身份、行数和关键业务事实。CI 使用 PostgreSQL 17，并强制发现和实际运行 DataStore 集成测试。 |

常用检查从仓库根目录按需执行。示例路径需换成本次文件及相关测试路径。

```sh
uv lock --check
uv sync --locked --group dev
uv run --frozen --group dev ruff check path/to/changed.py
uv run --frozen --group dev python -m pytest -q path/to/test_changed.py
pnpm --dir vben install --frozen-lockfile
pnpm --dir vben run test:unit
pnpm --dir vben/apps/web-antd typecheck
pnpm --dir vben build:antd
pnpm --dir vben/apps/web-antd exec playwright install chromium
pnpm --dir vben/apps/web-antd run test:e2e
git diff --check
```

文档变更检查链接、命令示例和 diff。涉及共享逻辑时扩大回归范围。CI 的编译、Ruff、冻结策略身份检查和 PostgreSQL 集成范围以[实际工作流](../.github/workflows/ci.yml)为准。Ruff 定向检查显式传入文件路径。交接时说明实际覆盖范围和存量失败。迁移和恢复细节见[全局数据库显式迁移](operations/data.md)和[备份与隔离恢复](operations/data.md)。应用服务和独立 launchd 研究作业各自核验状态，见[本机服务监督](OPERATIONS.md)。

凭据、签名密钥、账户快照、本地数据以及带令牌的 URL 放在各自的私有配置或证据目录。日志和 PR 可记录环境、状态、稳定原因码、计数和耗时，发布前检查 diff 与真实归档内容。

## 3. 行情、回测与研究

- **数据就绪。** 明确数据源、交易所、合约、数据类型、周期、区间、截止时间及输入指纹。分别报告最近观察和最后一根可用闭盘 K 线，核验所需字段、闭盘、时间对齐、缺口、重复和可用时间。时间计算按所属协议统一为 UTC，交易日按验收协议保存实际边界。真实零量和缺失分别处理，数据不足时保留原因和范围。本地归档校验器可核对格式、覆盖及内容指纹，来源认证另有证据要求。见[K 线完整性核验](domains/market.md)、[数据接入](domains/market.md)和[研究产物验证](domains/research.md)。
- **预注册与统计。** 看结果前冻结假设、币池、周期、规则、代码和数据指纹、成本与风险模型、评价窗口、样本单位、主要指标和裁定方法。记录完整尝试历史，包括失败、取消和不可估计。训练、验证、最终留出和前向阶段分别归档。验证阶段按所用协议处理时序依赖、purge、embargo 和完整实验族校正。最终留出通过所属协议的持久化入口一次性领取，先取得事务提交的执行票据，再运行留出。失败也保留消费记录。见[研究协议](domains/research.md)、[研究注册表](domains/research.md)和[验证统计](domains/research.md)。
- **门槛按版本执行。** 新盈利候选按[可盈利策略研究模板](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/research_multi_strategy/PROFITABLE_STRATEGY_RESEARCH_TEMPLATE.md)报告唯一入场时刻、`n_required`、最小可检测效应和校正结果。旧实验的 `N_min=100` 只适用于其[历史冻结协议](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/research_multi_strategy/PREREGISTRATION.md)。独立的 P2 Demo 预检和 Demo 验收各核对自己的往返笔数、成本场景和窗口条件。多份规则同时适用时逐项记录结果和证据。
- **回测可复算。** 使用唯一 `run_id`。记录可定位的代码、配置与数据指纹、运行参数、有效模型身份、原始结果和归档清单。复用前核对运行身份和内容哈希。子进程退出成功后仍须验证本轮产物，记录运行成功、样本不足、结果无效或执行失败。见[回测运行与结果证据](domains/research.md)与[前向纸面规则](domains/research.md)。
- **账本可追溯。** 记录事实来源、运行版本、稳定事件 ID 和内容指纹。精确重放幂等，修正追加事件并引用原记录。数据库保护与应用行为分别验证。SHA-256 证明所核对的内容身份，来源真实性与授权由对应证据独立核验。研究裁定由实施者提交，独立审查者复算关键数字并说明争议。见[研究账本保护](domains/research.md)。

## 4. 执行成本、风控与阶段准入

- 模拟结果区分手续费、价差及滑点、资金费和适用的其他费用。基准与压力场景在预注册中固定。Maker 假设须有适用的撮合依据，账户实际费率、成交角色和成交价以对应归档为准。实际成交价已包含真实滑点，净收益对账时只按账本计一次。缺失成本保留未知状态并按所属协议裁定。见[Demo 完整往返成本](domains/demo-execution.md)。
- 强平计算明确保证金模式、标记价与成交价口径、实际杠杆、账户适用档位和合约精度。执行预检需核对快照与原始交易所响应的绑定和适用范围。数据、账户或保护情况未知时，按阶段风控关闭新增风险入口，并保留对账和已授权的保护路径。见[强平与档位实现](../core/execution/liquidation_model.py)和[账户风险预检](domains/demo-execution.md)。
- 回测、纸面、Binance Demo 和实盘按各自环境与冻结版本归档。策略晋级、交易 writer 启用、实盘资金升级和异常恢复按阶段所需证据与人工批准执行。同一账户由唯一 writer 管理。未知订单先按原命令和订单身份核对交易所事实，部分成交按实际仓位核验保护，确认新保护有效后再撤旧。按[实盘重构计划](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/REFACTOR_PLAN_LIVE_TRADING_20261116.md)识别阶段门槛，按代码、运行证据和审批记录确认当前完成状态。

## 5. Pull Request 流程

1. **确认基线。** 执行 `git fetch origin`，核对远端目标分支和本地 HEAD，确认本次应提交的文件和提交。普通 PR 以最新 `origin/main` 为基线，任务另有目标时跟随任务指定分支。本地 `main` 分叉时，先核对两边独有提交，从确认的远端基线建立主题分支，只移入本次改动。共享主工作区保留在 `main`。需要隔离时，按任务约定使用独立 worktree。
2. **提交并验证。** 默认用 `codex/<主题>` 命名 Codex 创建的分支。提交前检查 `git status --short` 和暂存差异，运行与改动相符的检查。创建 PR 前核对与目标分支的提交范围及三点差异，例如 `git log --oneline origin/main..HEAD` 和 `git diff --stat origin/main...HEAD`。
3. **开 Draft PR。** 任务涉及提 PR 时，由任务指定的交付负责人推送主题分支并默认开 Draft，目标分支通常为 `main`。用[PR 模板](../.github/pull_request_template.md)写明问题、行为变化、域和接口边界、验证及相关兼容和回退条件。已有失败或未跑项注明证据。关联已有 issue、台账或研究记录。
4. **独立审查和 CI。** 作者处理有证据的审查意见。风险、执行、冻结研究或迁移变更由未参与该处实现的审查者复核相应边界。需要集成环境时提供实测回执。PR 检查可针对 GitHub 生成的合并候选提交，核对其所用的 head 和 base。新推送、合并候选更新或解决冲突后，重新核对受影响的检查和审查。历史成功不能填补当前的缺失或失败检查。
5. **转为就绪并合并。** 范围和证据齐备后转为 Ready，核对 GitHub 上的分支规则、必需检查、审批和未解决讨论。执行合并属于单独的交付步骤，由任务范围或仓库维护者决定。采用仓库允许的合并方式，合并后核对 PR 状态、合并提交和远端目标分支。若需发布，另按下一节核对合入后的 `main` 提交和发布证据。

## 6. 版本、发布与交付

项目版本以 `pyproject.toml` 为准，变更版本时同步 `uv.lock` 和[版本记录](CHANGELOG.md)。合并后重取远端，确认本次发版的提交 SHA 和所属 `origin/main` 历史。发布门槛使用该 SHA 在主分支上的成功 push CI，PR 事件的检查只用于 PR 验收。按[发布流程](RELEASE_PROCESS.md)创建同版本附注标签 `vX.Y.Z` 后手动调度 CD。核对实际归档的 `build.json`、SHA-256、标签和 GitHub Release 资产。自动归档、Release、部署和交易批准各记录自己的状态与证据。
