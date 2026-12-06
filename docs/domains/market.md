# 行情、数据同步与质量

行情域负责公开行情采集、历史同步、质量检测和查询投影。实时推送、已入库数据和冻结研究输入分别验证；数据源、市场、标的、周期和时间必须随事实保留。

## 运行与配置

从仓库根目录使用统一入口。只排查行情时明确列出目标，避免启动或停止其他服务。

~~~sh
uv run python run.py start market market-live sync --detach
uv run python run.py status market market-live sync
uv run python run.py logs market market-live sync --follow
uv run python run.py sync --once --fast
~~~

| 服务 | 职责 |
| --- | --- |
| `market` | 默认采集 Binance BTC、ETH 的公开合约成交和盘口数据。 |
| `market-trx`、`market-spot` | 独立暂存和状态；分别补充 TRX 合约，以及 BTC、ETH、TRX 现货。 |
| `market-breadth` | 白名单剩余合约的行情侧车，默认关闭；启用前确认容量和回补方案。 |
| `market-live` | 共享图表订阅，推送交易所 K 线，并另行归档；不等待归档完成才更新图表。 |
| `sync` | 增量读取项目文件和 Freqtrade SQLite 快照，写入统一 PostgreSQL。 |
| `integrity`、`spot-basis` | 检查数据时间边界、缺口或为现货基差保留独立数据；遵循各自开关与状态。 |

连接串 `QUANT_DATABASE_URL` 留在本机私有配置。采集范围由 `QUANT_STREAM_ENABLED`、`QUANT_STREAM_MARKET`、`QUANT_STREAM_PAIRS` 和 `QUANT_STREAM_KLINE_INTERVALS` 等控制，受管的专用实例另有参数；不要修改多个实例为共用暂存目录。启用 `QUANT_BREADTH_STREAM_ENABLED` 不会回填已缺失的历史。实际端口通过 `run.py status` 核对，详见[运维说明](../OPERATIONS.md)。

## 读写与恢复合同

- 合约默认使用 `aggTrade`，保留聚合口径与原始 ID；原始成交模式用 `trade:<id>` 与聚合 ID 隔离。现货使用 `trade`。盘口是前 20 档快照；现货部分深度缺少交易所事件时间时标记为本机接收时间。采集读取公开数据，不使用交易密钥。
- 采集器先将批次落盘，再分组写 PostgreSQL。写入失败保留暂存并退避重播；唯一键去重，重播数不能当作新增行数。遇到 `storage_error`、损坏批次或磁盘容量告警，先检查日志与运行状态，不清除暂存、锁或隔离文件。主动停机尽量保存积压；异常中断仍可能丢失尚在内存的事件。
- 图表先读历史 K 线，随后合并同根更新或追加新根。重连补查实际历史；缺口不填造。行情版本检查避免旧 WS 或 REST 数据覆盖新事实。数据新鲜度、连接状态和归档状态分别展示。
- 同步器只读旧 SQLite（包含 WAL 的增量指纹），不写回交易库。公开行情、资金费率、预测、研究输出和交易快照分别映射入 PostgreSQL。文件校验失败时保留最近成功的指纹并重试；配置、密钥及任意外部 pickle 不导入。UTC 毫秒是数据时间口径。
- 订单流在线样本与历史回放分别标识。当前价格爆发观察基于连续、带采集标记的已收盘 5m K 线，结局按候选之后第 3 根收盘计算。基线、观测窗口或数据不足以支持结论时保持 `unknown` / `invalid`；不得把它们当作无爆发，也不得把该统计当作下单信号。

## 接口与核验

认证读取统一经 `/api/locals/`：`market-stream-info` 返回实时连接信息，`klines` 提供图表数据，`database/status`、`database/ticks`、`database/orderbooks` 提供入库状态与数据；`orderflow/surges`、`orderflow/surge-stats`、`orderflow/price-spikes` 提供在线事件与统计。前端按[开发接口规范](../DEVELOPMENT_INTERFACES.md)处理未知与错误。

改动行情路径时核对采集身份、来源标记、分市场隔离、写入和重放、时间边界以及授权读取。使用固定夹具和隔离 PostgreSQL，真实连接或查询结果的差异另记；不以进程存活推断数据完整。旧版详细配置和历史口径见 [行情采集](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/MARKET_STREAM.md)、[数据同步](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/DATA_SYNC.md)。
