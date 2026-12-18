# 量化终端重构运行手册

本文档描述重构后的量化终端边界、启动方式和验收条件。它只覆盖
`apps/`、`packages/`、`migrations/`、`ops/` 和 `vben/apps/web-antd/` 组成的新运行面。
历史目录、历史研究结果和旧服务进程仍需单独盘点，不能因为新代码已提交就当作已经迁移。

## 当前运行面

新 API 默认监听 `127.0.0.1:8892`，前端开发服务默认监听 `127.0.0.1:5666`。

```text
http://127.0.0.1:5666/quant/overview
        │
        └── /api/v1/* ──> http://127.0.0.1:8892
                              │
                              └── Binance USDⓈ-M 公共只读接口
```

启动只读 API 时使用项目虚拟环境。

```bash
./.venv/bin/python run.py config-check
./.venv/bin/python run.py api --host 127.0.0.1 --port 8892
```

从仓库根目录启动前端开发服务。使用 `vben/package.json` 声明的 pnpm 11.16.0 安装依赖。

```bash
pnpm --dir vben install --frozen-lockfile
pnpm --dir vben --filter @vben/web-antd dev --host 127.0.0.1 --port 5666
```

### 本机 Demo 设置

在同一终端会话中为 API 和 Vite 设置相同的临时 `QUANT_API_READ_TOKEN`，并将
`QUANT_API_PORT` 设为 API 实际端口。下例仅设置进程环境，在启动两个服务前执行。

```bash
export QUANT_API_PORT=8892
export QUANT_API_READ_TOKEN="$(./.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(40))')"
```

本机开发代理只在明确指定 API 端口时为同源私有只读请求补充认证头。直接请求私有接口仍需
Bearer 认证。生产环境需单独配置同源服务端代理。不要将读取令牌放入 `VITE_*`、浏览器存储或仓库。

在 macOS 上打开 `/quant/settings`，保存 Binance USDⓈ-M Demo 凭据和账户读取设置，
验证连接后单独打开“允许提交 Demo 订单”并保存。本机钥匙串会将许可绑定到当前凭据。
开启请求必须携带最新设置中的 `settings_revision`，页面过期时请刷新并重新核对账户。
更换凭据、关闭账户读取或关闭提交开关都会撤销许可。回退旧版之前先关闭并保存提交许可，
旧版不会识别新版许可记录。

通过本机 `GET /api/v1/settings/demo` 和 `GET /api/v1/modes` 检查生效值。
`order_submission_enabled` 表示 Demo 订单适配器的本地许可，`execution_ready` 表示自动执行服务就绪。
本版本执行服务仍受阻，连接验证仅检查账户读取。保存设置不会下单、启动调度器或改变 Binance 端权限。
`run.py status` 只反映 TOML，本机订单许可不能通过 TOML 或仅靠环境变量开启。

## 数据边界

行情连接只读取 Binance USDⓈ-M 公共主网接口。系统会检查合约生命周期、成交额、
K 线闭合状态、时间新鲜度、缺口和波动率质量。公共接口不可用时，系统保留
`unavailable`、`unknown` 或 `blocked` 状态并停止增加风险。

当前环境若收到 Binance HTTP 451 `region_unavailable`，属于上游不可用。此时大屏会显示
市场数据不可用，交易池和信号为空。系统不会回退到 Spot、Testnet、合成行情、旧服务或历史
收益数字。

Binance Demo 私有账户读取需要开启读取开关。凭据优先从 macOS 钥匙串加载，缺失时可从
`BINANCE_DEMO_API_KEY` 和 `BINANCE_DEMO_API_SECRET` 加载只读凭据。私有接口还需要设置
`QUANT_API_READ_TOKEN`，调用账户 API 时使用 Bearer token。响应会显示持仓、开放订单、成交、
收入记录及历史是否触及接口上限。缺少日初权益、历史不完整或没有独立对账证据时，账户仍为
`partial`，风险门禁止加仓。

## 补全本地历史行情

在项目根目录运行。默认只预览候选合约、时间窗和应有根数，预览不会锁定名单或写库。
首次加上 `--apply` 时，以当次交易所时间和 24 小时成交额排名固定名单。默认选取上市
至少 90 天、正在交易的前 50 个 USDT 永续合约，覆盖波动率筛选前的整个候选池。

```bash
./.venv/bin/python run.py backfill
./.venv/bin/python run.py backfill --apply
./.venv/bin/python run.py backfill --resume --apply
```

默认目录为 `research_data/binance_usdm/`，已被 Git 忽略。已有批次用 `--resume`
沿用原名单、时间窗和天数。新批次可通过 `--directory` 指定新目录，首次运行可用
`--days` 调整默认的 30 天。窗口开始早于任一候选合约上市时间时会拒绝启动。

| 文件 | 用途 |
| --- | --- |
| `universe.json` | 固定交易所时间、合约名单、上市时间、成交额和行情时间戳 |
| `market.sqlite3` | `candles` 按合约、周期、价格类型、开盘毫秒唯一，`funding` 按合约和结算毫秒唯一 |
| `report.json` | 最近一次运行的逐合约覆盖、缺口、异常、资金费率复核名单和本次新增行数 |

成交价和标记价分别采用交易所原始 K 线。15 分钟、1 小时、4 小时和日线各自对齐到
最近一个已结束周期，时间范围为 UTC 毫秒左闭右开区间。资金费率沿用 15 分钟窗口，
按交易所返回的实际结算时间核对，间隔超过 8 小时加 1 分钟会告警。
`funding_verified_symbols` 表示与该次接口返回一致，无法单凭间隔推断较短结算周期有无遗漏。

每页写入独立事务。续传只请求缺失的 K 线，重新核对整个窗口内的资金费率。遇到相同主键的
冲突值会回滚该页并报告异常。HTTP 418、429、451 会停止后续远端请求，已写入的记录保留。
确认限流解除或接口恢复后运行续传命令。检查退出码为 0 且报告为 `complete`，并区分总量
`candles`、`funding_events` 与本次新增量 `inserted_candles`、`inserted_funding`。

该归档用于离线计算行情特征，实时 API 仍从主网获取新鲜数据。当前候选名单不能代表历史
各时点的交易池。盈利验收另需逐日权益、实际成交成本和独立的前向记录。

## 模式和权限

运行配置位于 `config.toml`，示例见 `config.example.toml`。安全默认值如下。

| 模式 | 默认值 | 允许的行为 |
| --- | --- | --- |
| 公共行情 | 开启 | 读取公开行情，不能读取账户 |
| 纸盘 | 关闭 | 只有在真实行情新鲜且显式启用后才记录纸盘成交 |
| Demo 账户读取 | 关闭 | 只有显式配置凭据后读取余额、持仓、订单和成交 |
| Demo 订单提交许可 | 关闭 | 仅授权本机 Demo 适配器，自动执行仍受恢复、对账、保护单和风险检查约束 |
| 实盘 | 关闭 | 当前版本没有实盘授权入口 |

自动执行的验收条件如下。

1. 使用独立的 Binance Demo API 密钥，密钥保存在钥匙串中，不得写入仓库、日志或前端。
2. 先启用账户只读权限，确认余额、持仓、订单、成交、手续费和资金费可以逐笔读取。
3. 通过订单、余额和持仓对账，确认账实状态为 `reconciled`。任何 `unknown`、过期或缺失都必须阻断开仓。
4. 验证限价单、撤单确认、撤单未知隔离、保护单创建和保护单重建。
5. 在纸盘与 Demo 并行观察至少 30 天，保留每个周期的行情、目标组合、订单意图、成交证据和费用。
6. 运行期间保持总名义价值、单币名义价值、日损和回撤限制不超过已冻结配置。

Demo 自动交易仍需独立配置审查和小额验收记录。客户端的提交许可不会跳过这些检查。

## 15 分钟周期

一个周期按以下顺序执行。

```text
读取行情
  → 检查新鲜度和完整性
  → 计算 15m / 1h / 4h / 1d 动量
  → 生成前 50 候选池
  → 多空排名和组合分配
  → 日损、回撤、对账和保护单风险门
  → 生成限价单意图
  → 超时撤单并确认结果
  → 对未知撤单进入隔离队列
  → 回读成交、手续费和资金费
  → 写入不可变账本和检查点
```

行情、账户、对账或保护单状态未知时，周期会禁止增加风险。SQLiteWorkflowStore 会保存执行工作流
状态和不可变快照，且执行启用时拒绝使用内存存储。订单请求发出前，编排器也会保存客户端订单
编号。注入持久化执行服务后，进程重启可恢复工作流并通过客户端订单编号向交易所回读状态；
持仓或订单未核对完成时会阻止后续加仓。主策略 Paper runtime 已接入本地 PaperEngine。它使用真实公开盘口、独立 SQLite 账本和本地成交模拟，不调用交易所下单接口。重启前会校验账本指纹、决策顺序、盘口深度和资金费历史。Demo runtime 仍需账户级对账和保护单验收，不能把本地 Paper 结果当作 Demo 或实盘证据。检查点不能用来推断缺失的成交或账户余额。

## 本地 Paper 运行

Paper 模式默认关闭。开启后只允许使用公开行情和本地账本，不会发送交易所订单。

```bash
./.venv/bin/python run.py paper --once --config config.toml
./.venv/bin/python run.py paper --watch --config config.toml
```

`--once` 在市场、时间戳、盘口深度、账本指纹或资金费历史不完整时返回阻断状态。`--watch` 使用对齐到固定周期的唤醒时间，单次异常会有限重试，进程重启会从账本检查点恢复。Paper 账本中的成交、手续费、资金费和标记价可以重放。Paper 运行的 `orders_sent` 永远为 `false`。

## R11 前向 Paper

新版双轨输出目录为 `artifacts/r11_forward_paper_t032_verified`。旧目录 `artifacts/r11_forward_paper_t032_20261025` 只读用于审计，旧报价存在跨日延迟，不能用于收益判断。

```bash
./.venv/bin/python tools/run_r11_forward_paper_t032.py \
  --output artifacts/r11_forward_paper_t032_verified \
  --daily --record-entry
./.venv/bin/python tools/audit_r11.py \
  artifacts/r11_forward_paper_t032_verified
```

R11 的条件轨和无条件轨共享一次公开 Deribit 行情快照，各自维护账本。入口在 UTC 00:00 后五分钟内执行，同一决策日重跑幂等。到期前最后一个仍可取得可执行卖一价的日度窗口模拟平仓，缺少报价或盘口深度时停止。该结果仍是 forward paper，不能作为自动交易盈利承诺。

## 运维检查

API 存活检查和交易就绪检查是两个不同状态。

```bash
./.venv/bin/python ops/runtime_check.py \
  --mode health \
  --url http://127.0.0.1:8892/api/v1/health

./.venv/bin/python ops/runtime_check.py \
  --mode readiness \
  --url http://127.0.0.1:8892/api/v1/health

./.venv/bin/python ops/runtime_check.py \
  --mode metrics \
  --url http://127.0.0.1:8892/api/v1/health
```

健康接口返回 HTTP 200 只表示 API 进程能够响应。`unavailable`、`unknown`、
`not_configured` 或 `connected=false` 都表示不能进入开仓路径。

纸盘 SQLite 数据的备份和恢复演练只能写入明确指定的目标文件。

```bash
./.venv/bin/python ops/backup_restore.py backup \
  data/paper-ledger.sqlite3 backups/paper-ledger.sqlite3

./.venv/bin/python ops/backup_restore.py restore \
  backups/paper-ledger.sqlite3 restore/paper-ledger.sqlite3
```

脚本通过 SQLite 快照保留已提交的 WAL 记录，并对源库和副本执行完整性检查。备份与恢复都需要新的目标文件名，目标目录所在文件系统需支持硬链接。

## 盈利验收

旧回测、旧账本和旧研究结果不能作为重构后的盈利证明。正式验收必须使用冻结策略身份和独立
数据清单，最近三年按前两年开发、后一年前向切分，并逐笔扣除手续费、价差、冲击和资金费。

必须同时满足以下条件。

- 前向组合净收益年化至少 8%。
- 校正后的单侧 95% 下界为正。
- 最大回撤不超过 10%。
- 数据连续性、成本压力、资金费压力和集中度检查均通过。
- 纸盘与 Demo 观察期内没有未解释的账实差异、未知保护单或未隔离订单。

缺少完整历史数据、前向数据、重采样证据或 30 天并行观察时，验收结论只能是
`insufficient_evidence`。系统不会用合成数据补齐证据，也不会把旧实验结果复制到新版本。

研究命令要求明确提供窗口终点、策略清单、候选清单、逐笔成本清单和候选数量。清单文件的哈希
会写入报告，缺少或无法对账时不会给出通过结论。

```bash
# 先设置为注册清单中的真实 UTC 时间和候选数量
./.venv/bin/python run.py research /path/to/three-year-archive.jsonl \
  --t0-ms "$T0_MS" \
  --strategy-manifest /path/to/frozen-strategy.json \
  --candidate-manifest /path/to/preregistered-candidates.json \
  --cost-manifest /path/to/fills-and-funding.json \
  --candidate-count "$CANDIDATE_COUNT"
```

## 端口迁移提示

旧的 `8888`、`8890` 和 `8891` 端口可能仍有历史服务监听。它们不属于新 API，访问旧端口可能
返回旧页面、旧接口或 404。切换服务前应先记录进程、日志和依赖，再按单独的停机授权执行，不能
为了让工作区看起来干净而直接结束进程。

## 当前交付边界

新版本已经提供领域规则、只读行情采集、组合与风险门、可重放 Paper 账本、Paper 自动周期、Demo 私有只读适配器、Demo 执行适配器、持久化订单状态机、重启后的只读订单和持仓对账、15 分钟编排器和运维检查脚本。Demo runtime 的真实账户对账、保护单状态和任何真实订单仍未完成验收，30 天观察和三年独立盈利证据也未产生。公共 API 可达性以当次检查为准。历史行情补全不代表账户或交易验收通过。
