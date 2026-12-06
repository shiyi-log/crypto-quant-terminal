# 数据库、存储与恢复

系统的日常启动、构建和日志统一从 [运维入口](../OPERATIONS.md) 执行。本文只描述数据侧的前置条件和独立维护操作。从仓库根目录运行示例。连接串和恢复目标通过私有环境配置；命令、日志和审查记录中只使用环境变量名，不写明文凭据。

## 数据和结构归属

| 资源 | 位置和职责 |
| --- | --- |
| 全局业务库 | `core/storage/sql/migrations/`；`0001_global_baseline.sql` 是唯一的全局基线，行情、研究等业务仓库使用已安装的全局结构。 |
| Demo 业务库 | `core/demo/storage/sql/demo_schema.sql` 和 `core/demo/storage/sql/migrations/`；按 Demo 域独立管理版本与校验和。 |
| Binance Demo 凭据表 | `core/demo/exchange/binance/sql/demo_credentials_schema.sql`；仅由专用凭据组件初始化和访问。 |
| 本机数据库和文件 | 数据与源代码分离；`database/runtime/`、忽略的 `.env`、日志、归档、交易 SQLite/WAL、模型和备份不随代码发布。 |

迁移目录归位只变路径。发布检查按旧路径与新路径一一核对迁移文件内容；文件编号、SQL 字节、已部署版本和校验和不因移动而改变。冻结 SQL 不就地修改或重复保存。新增迁移要单独评审、验证首次安装与存量兼容，并补齐对应的结构锚点。

## 显式迁移和只读预检

已有的 PostgreSQL 连接由 `QUANT_DATABASE_URL` 指定。仅在需要新建本机专用集群时执行 `uv run python run.py db init`；它创建角色和数据库并保存私有配置，但不安装业务结构。已有本机集群如未启动，可用 `uv run python run.py db start`；远程库或独立容器由其原部署方式管理。

```sh
uv run python run.py db check
uv run python run.py db migrate
uv run python run.py db check
```

首次检查或迁移前检查可能报告未安装、版本不符或结构漂移。`db check` 使用独立连接和只读事务，检查版本、校验和、历史保护和现有结构。`db migrate` 在迁移锁与事务内显式安装基线；失败回滚本次事务，不启动数据库或其他应用服务。历史订单流导入作为该事务的显式操作，保留旧表并按导入标记保持幂等。正常连接不触发 DDL 或旧数据导入。

启动与重启批次只要包含依赖 PostgreSQL 的服务，就在启动任何子进程、写入运行意图或停止旧进程前完成结构预检。数据库不可达、未迁移或漂移时报告 `service_schema_preflight_failed`，先用 `db check` 获取脱敏诊断。`web`、Freqtrade `api` 和 `webserver` 自身不连本项目 PostgreSQL；它们仅在作为数据库依赖批次的一部分时共享该预检。停止不依赖数据库。监督器只检查需自动补启的数据库服务，不重启人工暂停或已经运行的服务。

已有业务表但没有迁移历史时，普通迁移会拒绝。先完成独立恢复演练，再用可信本地回执接管：

```sh
uv run python run.py db migrate --adopt --backup-receipt /trusted/restore-verified.json
uv run python run.py db check
```

回执要求 `business_validation: "passed"`、64 位小写十六进制 `archive_sha256` 和可追溯的 `reference`。仅归档可解包或恢复命令成功的回执不足以接管。旧基线接管时可在独立演练的 `verify` 阶段使用 `--allow-legacy-baseline`，仍须通过物理基线、已知连续迁移前缀和恢复业务比对；接管后重新执行严格验证。接管不会重放冻结基线来覆盖旧对象，也不授权修复非兼容结构。

## 备份与隔离恢复

日常逻辑备份和恢复入口：

```sh
uv run python run.py db backup --output /trusted/new-backup
uv run python run.py db restore --backup /trusted/new-backup --target-dsn-env QUANT_RESTORE_DATABASE_URL
```

备份要求全新目录；使用 custom-format `pg_dump`，完成 `pg_restore --list`、字节数和 SHA-256 检查后才发布 `manifest.json`。客户端版本兼容时可直接运行；Docker 部署可通过 `--container <已有数据库容器>` 复用容器客户端，不创建第二套实例。恢复先验证清单与归档，只允许本机全新、以 `quant_restore_` 开头的库，不覆盖已有库，不使用 `--clean`，采用单事务恢复。失败清单或没有验证清单的目录不得作为恢复源。在线文件拷贝或直接复制活动数据目录不能替代 PostgreSQL 一致性备份。

格式恢复和业务验收分开。用独立工具的 `backup → restore → verify` 为同一归档记录业务指纹：

```sh
uv run python -m tools.database_restore_verification backup --schema quant \
  --backup-dir /trusted/new-business-backup --output /trusted/new-backup.json
uv run python -m tools.database_restore_verification restore \
  --backup-dir /trusted/new-business-backup --output /trusted/new-restore.json
uv run python -m tools.database_restore_verification verify --schema quant \
  --backup-dir /trusted/new-business-backup --receipt /trusted/new-restore.json \
  --output /trusted/new-verification.json
```

源与恢复目标分别使用 `QUANT_DATABASE_URL` 和 `QUANT_RESTORE_DATABASE_URL`。核对指定 schema 的业务行指纹、计数、迁移历史、约束、有效索引、保护触发器和序列状态。序列不受 MVCC 快照保护，转储期间发现推进时应拒绝成功回执；即使前后观测相同，仍须比对隔离恢复值。验收只覆盖所指定的 schema，不代表整个归档均做过业务校验。记录耗时、归档与清单哈希，并保留独立介质副本。

## 工作区和外盘切换

`QUANT_DATA_ROOT` 指定外部数据根，`QUANT_DATA_MOUNT` 与 `QUANT_DATA_VOLUME_UUID` 验证挂载身份。未配置时保留原路径；不满足挂载、身份、可写性或空间要求时，不应创建同名本地替代目录。先查清单并预览：

```sh
uv run python run.py storage inventory
uv run python run.py storage precopy
# 核对源、目标和容量后，才显式写入预复制；不切换服务路径。
uv run python run.py storage precopy --apply
```

预复制成功不代表已切换。分服务协调最终增量、暂停对应写入方、验证实际进程和文件路径，保留旧副本与切换前后清单。SQLite 使用在线备份并检查完整性，不混用不同时间的主库、WAL 或 SHM；生产回退须携带切换后产生的事实。测试数据库独立使用 PostgreSQL 测试库及随机 schema；CI 与本机代码测试不授权生产迁移或恢复。

旧专项运维记录与演练回执见[重构前的文档快照](https://github.com/shiyi-log/crypto-quant-terminal/tree/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs)。
