# 量化终端运行与恢复

这套运行配置用于新量化终端。默认行为是只读行情、禁止账户访问、禁止订单提交。本机 Demo 设置和执行验收步骤见[运行手册](../REBUILD_OPERATIONS.md)。

## 本地运行

```bash
./.venv/bin/python run.py config-check --config config.example.toml
./.venv/bin/python run.py api --host 127.0.0.1 --port 8892
./.venv/bin/python ops/runtime_check.py --mode health
./.venv/bin/python ops/runtime_check.py --mode readiness
./.venv/bin/python ops/runtime_check.py --mode metrics
```

`health` 检查 HTTP 进程是否响应。`readiness` 还要求上游行情已连接且运行状态允许交易。先读取交易池或信号刷新行情。Demo 处于 `standby` 且无其他故障时，健康接口可返回 `ok`，交易就绪检查仍为 `not_ready`。Binance 公共接口被地区限制、超时或数据质量门失败时，也不能进入交易决策状态。

## macOS 公开行情完整性巡检

运行包包含巡检工具，安装后需手动启动或自行配置定时任务。已配置的用户级 LaunchAgent `com.quant.candle-integrity` 登录后运行。它独立于 supervisor、API 和 R11 watchdog。工作目录为项目根目录，执行下面的命令。已加载服务时请直接查看状态，第二个公开行情 watcher 会因单实例锁退出。

```bash
./.venv/bin/python -u tools/check_candle_integrity.py \
  --watch --binance-public --interval 300 --window-bars 48 \
  --output logs/candle-integrity-public/report.json \
  --status-document logs/candle-integrity-public/status.json
```

每轮以同一个 Binance USD-M 交易所时间为准，按项目规则重新选取候选合约。默认取上市满 90 天、24 小时成交额排名前 50 的 USDT 永续合约。逐一检查 15 分钟、1 小时、4 小时、日线的成交价和标记价，各取最近 48 根已收盘 K 线。正常覆盖 400 组、19,200 根。检查项包括时间对齐、窗口首尾及内部缺失、重复、收盘新鲜度，以及成交价序列的成交额和成交笔数。该模式不验证本地入库、资金费率和旧库的订单流衍生字段，也不访问账户或自动补数据。

每轮重新读取 `auth/gates.json` 中 `integrity.monitor_enabled` 的 `current_value`。文件或该键缺省时沿用原默认值 true。显式关闭或无法解析时本轮失败，下一轮重查。公开行情还遵守 `QUANT_CONFIG_FILE` 或项目根目录 `config.toml` 的 `market_data.enabled`。公开源失败时记录故障并等待下一轮，不切换来源。省略 `--binance-public` 和 `--input` 会选择旧 PostgreSQL 模式，连接配置优先取环境变量，其次读取项目 `.env`。

```bash
launchctl print "gui/$(id -u)/com.quant.candle-integrity"
cat logs/candle-integrity-public/status.json
# 若已将标准输出重定向至 cycles.jsonl，可查看连续两轮
tail -n 2 logs/candle-integrity-public/cycles.jsonl
```

检查同一 PID 的 `cycles` 是否递增，进程重启后轮次从 1 开始。验证连续采集时，查看相邻两轮的 `source=binance_usdm_public`、`ok=true` 和递增的 `exchange_time_ms`。默认配置下每轮应有 400 组、19,200 根，且 `failed_dataset_count`、`missing_closed_rows`、`gap_count` 和 `duplicate_timestamp_count` 均为 0。连续两轮可能落在同一根 15 分钟 K 线内。

上游请求失败时，查看 `status.json` 的 `last_error` 和 `source_error`。后者记录错误码、HTTP 状态、接口路径和本次请求的尝试次数。若请求交易所时间时收到 HTTP 451，巡检会记录 `region_unavailable`、`exchange_time_ms=null` 和 `ok=false`。此时没有可供检查的数据，0 组、0 根和 0 个缺口不能证明行情完整。`last_success_at_utc` 保留同一来源上次成功的时间。若采集中途失败，可在 `report.json` 查看各组的 `read_error`、`errors` 和窗口范围。

巡检遇到连接重置、超时、不完整响应或部分 5xx 时，单次请求最多重试一次。遇到 HTTP 451（地区受限）、418（IP 封禁）、429（限流）或 TLS 证书错误时，停止发送本轮排队的请求。常驻进程会在下一轮重新检查同一来源，不需要另启进程。

要回滚常驻配置，只卸载该服务并将配置移出自动加载目录，保留报告和日志。恢复时将同一份 plist 移回并通过 `launchctl bootstrap` 加载。

```bash
agent="$HOME/Library/LaunchAgents/com.quant.candle-integrity.plist"
backup="$(mktemp -d "$HOME/quant-candle-rollback.XXXXXXXX")"
launchctl bootout "gui/$(id -u)/com.quant.candle-integrity" && mv "$agent" "$backup/"
```

## systemd

将 `ops/quant-api.service` 和 `ops/quant-supervisor.service` 复制到 `/etc/systemd/system/`，将配置复制到 `/etc/quant-terminal/config.toml`，并为运行用户创建 `/var/lib/quant-terminal` 和 `/var/log/quant-terminal`。服务文件使用 `127.0.0.1`，不会直接暴露公网。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now quant-api.service quant-supervisor.service
sudo systemctl status quant-api.service quant-supervisor.service
```

日志由 `ops/logrotate.quant-terminal` 管理。停机、升级和恢复操作都要先记录当前配置哈希和进程状态。

## Compose

`ops/compose.yaml` 是只读 API 的本地编排样例。它挂载源代码和只读配置，去掉容器能力，端口只绑定本机。

```bash
docker compose -f ops/compose.yaml up api
docker compose -f ops/compose.yaml run --rm readiness
```

Compose 配置不包含交易密钥，也不会自动启用 paper、Demo 或对账。

## 密钥注入

密钥不写进 Git、TOML、Compose 文件或日志。macOS 优先使用钥匙串，缺少已保存凭据时只读账户适配器可通过 `BINANCE_DEMO_API_KEY` 和 `BINANCE_DEMO_API_SECRET` 环境变量访问 Binance Demo。私有账户 API 还要求配置 `QUANT_API_READ_TOKEN`，调用方使用 Bearer token。没有凭据时，账户服务会报告 `demo_credentials_missing`。账户响应保留成交和资金费历史的截断标记，达到 Binance 单次查询上限时不能用于账实验收。

API 在开启账户读取后接入 Demo 执行服务、适配器和独立的 SQLite 工作流库。启动仅加载本地工作流，未完成或隔离订单会触发降级。详见[运行手册](../REBUILD_OPERATIONS.md#本机-demo-设置)。自动执行、保护单重建和完整账实对账仍未启用。TOML 不能启用订单提交。macOS 本机可以单独保存当前 Demo 账户的订单提交许可。该许可仅适用于 USDⓈ-M Demo 适配器，不能启动自动交易或实盘。

## 备份与恢复演练

paper SQLite 账本可用以下命令做非破坏性演练。恢复目标必须是不存在的新文件，脚本会运行两次 SQLite 完整性校验，不覆盖现有账本。

```bash
./.venv/bin/python ops/backup_restore.py backup \
  data/paper-ledger.sqlite3 /var/backups/quant/paper-ledger.$(date +%Y%m%d%H%M%S).sqlite3

./.venv/bin/python ops/backup_restore.py restore \
  /var/backups/quant/paper-ledger.<timestamp>.sqlite3 \
  /tmp/paper-ledger.restore.sqlite3
```

PostgreSQL 生产账本使用受控环境中的 `pg_dump --format=custom` 和 `pg_restore --exit-on-error`。恢复到隔离数据库后执行迁移版本检查、不可变触发器检查、事件数量核对和应用只读对账，再决定是否切换连接字符串。恢复演练记录应保留数据库版本、迁移版本、备份校验和、恢复耗时及校验结果。

## 交易开关

运行状态必须同时满足行情 readiness、账户对账通过、持仓与订单状态已恢复、保护单状态已知、风险门允许加仓和执行端显式启用。任一条件失败时禁止增加仓位，未知订单会冻结后续派单。Paper、Demo 自动交易和实盘都保持关闭。`config.example.toml`、`ops/config.readonly.toml` 和默认配置都保持交易关闭。
