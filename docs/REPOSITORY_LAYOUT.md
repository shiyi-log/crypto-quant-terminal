# 仓库目录说明

本仓库是加密资产量化终端（Crypto Quant Terminal），包含 Python 后端、Vue 前端、数据库迁移、研究工具和测试。目录按业务归属分列如下。

## 前端

| 目录 | 用途 |
| --- | --- |
| `vben/apps/web-antd/` | **唯一量化前端源码**，Vue 3 + AntD |
| `vben/apps/web-antd/dist/` | 构建输出（`pnpm build:antd` 生成，不入库） |
| `web/` | 运行时静态产物（`manage.py build` 从 dist 部署，含运行时 API 配置替换） |
| `web-dist/` | 发布归档产物（仅存在于 CD 打包产物中，不入库） |

Vben 共享包（`vben/packages/`：@core、stores、utils 等）是构建依赖。其他模板应用（`vben/apps/web-ele/`、`web-naive/`、`web-tdesign/` 等）不属于量化业务，不修改。

## 根目录运行入口

根目录仅保留启动入口和构建配置，业务模块不放根目录。

| 文件 | 用途 |
| --- | --- |
| `manage.py` | 服务生命周期、数据库、前端构建部署、截图 |
| `auth_service.py` | 认证、API 路由、Freqtrade 代理 |
| `serve_web.py` | 静态文件服务、反向代理 |
| `market_live.py` | 实时行情 WebSocket |
| `market_stream.py` | 行情采集与持久化 |
| `data_sync.py` | 历史数据同步 |
| `shot.py` | 浏览器截图 |
| `runtime_config.py` | 运行配置加载 |
| `service_supervision.py` | 服务监督 |
| `pyproject.toml` / `uv.lock` | Python 依赖配置 |
| `.gitignore` / `.gitattributes` | Git 配置 |

## 后端业务与存储

现有业务模块按文件名前缀归类（逐步收敛中）：

| 前缀/目录 | 业务域 |
| --- | --- |
| `core/execution/` | 执行模型（强平、成本、滑点、档位） |
| `orderflow_*` | 订单流检测、投影、查询、存储 |
| `demo_*` | Demo 账户、证据、命令、风险、验收 |
| `research_*` | 研究注册表、协议、统计 |
| `strategy_*` | 策略信号与模拟 |
| `data_store.py` / `candle_storage.py` | PostgreSQL 数据访问层 |
| `storage_values.py` / `evidence_redaction.py` | 共享值对象与脱敏 |
| `local_service_ports.py` / `gate_registry.py` | 端口管理与风险闸门 |

### 目标结构（迁移方向）

以下为计划中的域目录，尚未完成迁移，不代表现状：

```
core/
├── execution/    # 强平、成本、滑点（已有）
├── market/       # 行情采集、K 线、订单流
├── research/     # 研究注册表、协议、统计
├── demo/         # Demo 账户、证据、命令
└── shared/       # 共享值对象、脱敏、端口
```

迁移按依赖顺序执行，保持相容入口，确认调用方切换后再删除旧路径。

## 数据库

| 目录 | 用途 |
| --- | --- |
| `database/migrations/` | 主 schema 迁移 |
| `database/demo_migrations/` | Demo 业务迁移 |

## 测试

| 目录 | 用途 |
| --- | --- |
| `tests/` | Python 单元/集成/契约测试 |
| `tests/unit/execution/` | 执行模型单元测试 |

## 工具

| 目录 | 用途 |
| --- | --- |
| `tools/` | 数据库备份/恢复、完整性检查、发布工具 |
| `tools/codex_bridge/` | Agent Bus 通信工具 |

## 文档

| 目录 | 用途 |
| --- | --- |
| `docs/` | 项目规范、运维、架构、研究协议 |
| `research_multi_strategy/` | 多策略研究协议与模板 |
| `research_orderflow/` | 订单流研究 |

## 研究产物与生成物

| 目录 | 用途 | 入库状态 |
| --- | --- | --- |
| `artifacts/` | 研究产物（前向观测、回测报告） | 部分入库 |
| `output/` | Playwright 截图与测试输出 | 不入库 |
| `bot/` | Freqtrade 策略与模型（独立环境） | 策略入库，数据不入库 |

临时文件、测试产物、本地缓存不得进入仓库。业务数据与证据按各自运维流程管理（见 `DATABASE_BACKUP.md`）。

## 新增代码放哪

- **根目录**：仅放启动入口和构建配置，不放业务模块。
- **业务模块**：按业务域收进 `core/` 对应域目录（见上方目标结构）。
- **测试**：跟随被测模块放在 `tests/` 对应路径。
- **工具**：放 `tools/`，独立可执行。
- **文档**：放 `docs/`。

## 恢复与备份

公开远端仓库只能恢复公开必需的源码和配置。凭据（`.env`、API 密钥、签名密钥）、本机运行状态（数据库数据、认证库、服务 PID）和私有数据从安全备份恢复，不入库（见 `.gitignore` 排除规则）。

## 已清理的历史产物

以下类型已从 Git 移除并由 `.gitignore` 排除：

- `output/playwright/` — Playwright 历史截图、报告（133 项，CI 仍使用此输出路径）
- `vben/test-results/` — Playwright 测试结果
- `.playwright-cli/` — Playwright CLI 页面快照
- `.venv.broken-*/` — 损坏的虚拟环境
- `.build/` / `.turbo/` — 构建缓存
- `.idea/` / `.vscode/` — IDE 缓存
