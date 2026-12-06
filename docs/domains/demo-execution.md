# Demo 风控、执行与取证

Demo 执行使用独立的 Binance Demo Trading 主机、密钥、会话与账本。启动项目或认证服务只使已配置能力可用；开启新的 Demo 入场须经单独动作和风险校验。Demo、纸面和实盘的交易事实及批准不能互用。

## 会话与风险

- 用户在认证界面配置专用 Demo 凭据。后端加密保存，主密钥独立于数据库和 Git；页面只看到配置与检查状态。适配器限制 Demo 主机，阻止请求流向实盘，不对未知结果自动重复下单。
- 开始、切换或附加会话之前，核对冻结策略、账户范围、环境、会话及研究风险门槛。缺失、未闭合、失败或不可估的风险门槛均不能启用入场。会话绑定持久身份，不能以另一个通过的门槛补绑旧会话。
- 每个账户范围由一个受控 writer 持有写权限。共享账户的各策略使用独立的会话记录；同一标的按归属防止会话互相覆盖。切换时保留原 namespace 和历史。
- 停止入场后继续核对订单、成交和保护；重启仅恢复必要的核对和保护，新入场保持暂停，等显式确认。未知提交结果应先查询并对账。清理或回滚代码不能抹去已发生的成交、风险占用、审批或保护状态。

## HTTP 与审计

已认证接口前缀为 `/api/locals/binance-demo`；修改状态的请求按认证、会话和参数合同执行，自动化任务不得借只读查询触发写操作。

| 用途 | 路径（相对前缀） |
| --- | --- |
| 查询账户、会话和会话核算 | `GET /accounts`、`GET /sessions`、`GET /strategies` |
| 查订单、成交、对照和证据 | `GET /orders`、`GET /fills`、`GET /comparisons`、`GET /evidence`；用 `session` 选择历史 namespace |
| 暂停会话的新入场 | `POST /stop-session`，要求明确 `session` |
| 显式启动或恢复已绑定的会话 | `POST /start` 或 `POST /start-session`；通过冻结身份校验后才可进入交易入口 |

订单提交回执、实际成交、实测佣金、资金费、归属持仓、交易所原生保护确认和账本对账分别记录。账户费率报价不等于实际成交手续费；保护请求成功不等于交易所已确认保护。日志不记录凭据、签名、连接串或完整异常正文。代码中的风险计算、仓位预占、外部访问与证据写入分别验收。

Demo 资源分别由 `core/demo/policy/`、`core/demo/runtime/`、`core/demo/evidence/`、`core/demo/storage/` 和 `core/demo/exchange/binance/` 负责。安装或更新数据库结构走[运维说明](../OPERATIONS.md)的显式流程。只读模拟账户预检可用 `uv run python -m core.demo.runtime.demo_execution_service --account <冻结纸面账户>`，不读取 Demo 密钥、连接交易所或下单。完整 Demo 验收仍需对应环境的独立证据；排除账户、数据或成本不明确的结果。冻结的旧记录参考 [Demo Trading 手册](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/BINANCE_DEMO_TRADING.md) 和 [外部 writer 合同](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/DEMO_EXTERNAL_WRITER.md)。
