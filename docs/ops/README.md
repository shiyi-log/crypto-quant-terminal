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

`health` 表示 HTTP 进程可响应。`readiness` 还要求上游行情已连接且运行状态允许交易。默认配置和当前未组装的 Paper、Demo 执行与对账服务都会令 readiness 失败。Binance 公共接口被地区限制、超时或数据质量门失败时，也不能进入交易决策状态。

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

私有账户读取适配器已经接入只读 API。执行工作流可以保存到 SQLite，执行启用时要求使用持久化存储。Paper 和 Demo runtime、持久化工作流注入、保护单重建及完整对账还没有接入常驻运行服务。TOML 不能启用订单提交。macOS 本机可以为已启用读取的当前 Demo 凭据单独保存订单提交许可。该许可仅适用于 USDⓈ-M Demo 适配器，不能开启实盘。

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
