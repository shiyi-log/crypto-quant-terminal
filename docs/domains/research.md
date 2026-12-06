# 研究协议、账本与冻结证据

研究负责提出和检验候选，代码位于 `core/research/`。公开查询只展示已有事实；训练、回测和前向作业按各自配置运行。实验结果、代码发布、Demo 准入和实盘批准是独立结论。

## 从预注册到留出

1. 先冻结可重现的研究身份：数据来源与版本、规范指纹、可见时间、训练与验证窗口、交易成本、执行假设、候选和压力条件以及拒绝口径。逻辑变化使用新版本；旧策略 ID、内容哈希和已发布原证据不回改。
2. 按冻结窗口登记验证尝试并追加开始、失败、取消或完成事实。失败必须保留，不能暗改阈值、换币池或在数据不足时重新定义指标。留出只用于已选定且匹配的 base/stress 对。
3. 最终留出由持久研究注册表事务一次性领取。仅在首次提交后返回执行票据；同一认领的重试可以读原事实，不能再出票。失败或未知仍消费留出。纯协议函数或报告中生成的声明不能代替已提交票据。
4. 产物应绑定尝试、规范和 SHA-256。文件内容核验可以证明实际读取的字节和内部覆盖质量，不证明外部来源身份。缺少可信来源、数据条件或风险证据时，结果保留 `not_estimable`，不视为业务批准或入场许可。

## 账本、前向与使用边界

- `core/research/research_protocol.py` 定义协议与覆盖，`research_two_stage.py` 管理两阶段计划合同，`research_registry_store.py` 拥有持久登记与留出，`research_ledger.py` 记录追加事件。修订追加新事件，保留旧 ID、顺序与来源。时间与统计字段缺失时显式标记，不用近似值补齐。
- 纸面模拟按已收盘和可见的输入决策，明确执行时点、费用、滑点、延迟和保护模型。纸面退出价不能当作交易所真实成交，也不能把 Demo 或实盘事实回填为研究输入。
- `GET /api/locals/research-ledger`、`GET /api/locals/research-ledger-events`、`GET /api/locals/strategy-lab` 和 `GET /api/locals/r11-forward` 只读展示各自投影。R11 前向双轨状态由前向作业写入。认证服务与作业共用 `QUANT_R11_FORWARD_ROOT`；未设置时读写运行位置为 `database/runtime/r11_forward_paper_t032_20261025/`。仅在默认位置不存在且未显式配置时，认证接口回退到 `core/research/resources/r11/snapshot/` 的只读历史快照，响应 `artifact_source` 区分 `snapshot` 和 `runtime`。迁移时明确指定同一已验收账本，续跑状态缺失时先恢复，不以空目录重开。冻结规格位于 `core/research/resources/r11/specs/`。
- 进行资源路径或研究代码改动时，核对固定输入和策略身份门禁；更改登记、消费或恢复逻辑时，用隔离 PostgreSQL 核对重试、并发、一次性领用及旧账本兼容。原始证据有缺失或哈希差异时记录差异，保留原清单，不能重新计算覆盖。

历史细节见 [冻结研究协议](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/RESEARCH_PROTOCOL.md)、[研究注册表](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/RESEARCH_REGISTRY.md) 和 [产物本地核验](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/RESEARCH_ARTIFACT_VERIFIER.md)。
