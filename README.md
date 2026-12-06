# Crypto Quant Terminal

基于 Freqtrade 和 Vue Vben Admin 的量化终端，提供实时行情、交易与风险状态、回测和研究证据查询。

## 一键启动

初始化后，在仓库根目录执行：

```sh
uv run --locked --extra trading python run.py
```

`run.py` 是项目唯一的启动与运维入口。它启动当前工作区配置和门禁允许的前端、后端、交易和其他托管服务，并按服务打印日志。`Ctrl+C` 结束日志查看，服务继续运行；停止服务使用 `run.py stop`。需要在启动后直接返回时使用 `run.py start --detach`。

首次使用按[运维说明](docs/OPERATIONS.md)安装依赖、初始化模拟盘配置和数据库、构建前端。源码不包含交易凭据、用户库、行情库、运行数据或模型权重。

## 文档导航

| 要做的事 | 文档 |
| --- | --- |
| 启停、端口、日志与状态 | [运维说明](docs/OPERATIONS.md) |
| 迁移、备份与恢复 | [数据运维](docs/operations/data.md) |
| 查目录、业务边界与接口 | [目录规范](docs/REPOSITORY_LAYOUT.md)、[业务分区](docs/ARCHITECTURE.md)、[开发接口](docs/DEVELOPMENT_INTERFACES.md) |
| 开发、PR 和发布 | [项目规范](docs/PROJECT_STANDARDS.md)、[代码规范](docs/CODE_STANDARDS.md)、[发布流程](docs/RELEASE_PROCESS.md) |
| 修改业务 | [行情](docs/domains/market.md)、[Demo 与执行](docs/domains/demo-execution.md)、[研究](docs/domains/research.md)、[前端](docs/domains/frontend.md) |
| 查重构、版本和历史证据 | [重构计划](docs/REFACTOR_PLAN.md)、[开发台账](docs/DEVELOPMENT_LEDGER.md)、[版本记录](docs/CHANGELOG.md)、[历史索引](docs/HISTORY.md) |

项目使用 Python 3.15 与 uv，前端的 Node.js 与 pnpm 版本由 `vben/` 锁定。许可证见 [LICENSE](LICENSE)，上游来源见[第三方声明](THIRD_PARTY_NOTICES.md)。
