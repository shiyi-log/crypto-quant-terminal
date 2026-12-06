# CI 测试流

仓库根目录的 `.github/workflows/ci.yml` 在每次推送、Pull Request 和手动触发时运行。后端、前端两个任务并发执行，同一 PR 或同一 ref 的新运行会取消同组内尚未结束的旧测试。工作流只有源码读取权限，不部署，也不调用交易所 API 或模型迭代脚本。

## 后端

- Python 使用 3.12，由 uv 管理；先检查 `uv.lock`，再按锁文件安装默认依赖和 `dev` 依赖组。
- 按工作流编译后端与测试源码、执行 Ruff 和冻结策略身份检查，并使用 pytest 收集和运行 `tests/`。
- 提供一次性 PostgreSQL 17 服务。`QUANT_TEST_DATABASE_URL` 只指向 CI 容器，公开测试账户不对应任何真实账户；集成测试使用独立随机 schema，结束后删除自身 schema。
- 数据库连接失败、未发现 `DataStoreIntegrationTests` 或集成测试被跳过都视为失败，避免数据库代码没有实际测试却通过 CI。
- 认证测试使用临时目录存放签名密钥，用户存储使用桩对象，不读取本机账户。覆盖用户要求保留的本机免密登录入口、令牌响应以及非本机请求拒绝。

本地检查命令：

```text
uv lock --check
uv sync --locked --group dev
uv run --frozen --group dev ruff check path/to/changed.py
uv run --frozen --group dev python -m pytest -q tests/
```

将 `path/to/changed.py` 换成实际 Python 文件路径。编译和 Ruff 的 CI 检查范围见实际工作流。没有 `QUANT_TEST_DATABASE_URL` 时，本地数据库集成测试会明确显示跳过。需要完整验证时，使用专用测试数据库的连接地址。CI 已提供此变量并强制执行集成测试。

## 前端

Node.js 版本取自 `vben/.node-version`，pnpm 版本取自 `vben/package.json` 的 `packageManager`，避免 CI 与项目声明不一致。依赖使用 `vben/pnpm-lock.yaml` 锁定；构建前将公开的 `.env.example` 复制为应用 `.env`。

```text
pnpm --dir vben install --frozen-lockfile
pnpm --dir vben run test:unit
pnpm --dir vben/apps/web-antd typecheck
pnpm --dir vben build:antd
pnpm --dir vben/apps/web-antd exec playwright install chromium
pnpm --dir vben/apps/web-antd run test:e2e
```

Playwright 使用工作流安装的 Chromium，读取生产构建产物并拦截请求。截图与失败证据即使测试失败也尝试上传。运行中的本机前端由 Python 管理入口发布。

## 依赖与工作流维护

GitHub Actions 固定到已核验的完整 commit SHA，并在旁边标明版本。升级 Python 或 Node 时同步更新项目版本声明与锁文件，再确认两个任务都通过。工作流安装方式参考 [Astral setup-uv](https://github.com/astral-sh/setup-uv)、[GitHub setup-node](https://github.com/actions/setup-node) 和 [pnpm action-setup](https://github.com/pnpm/action-setup) 的官方文档。

## CD 发布流

`.github/workflows/cd.yml` 负责构建可审计的发布归档。主分支 CI 成功后自动打包源码、提交 SHA、前端 `web-dist/` 和 SHA-256 校验文件，并将归档上传为 Actions artifact；工作流不连接数据库、不读取交易所凭据，也不直接部署本机服务。

正式发布按流程推送 `vX.Y.Z` 标签后，显式调度 `workflow_dispatch` 并传入 `ref=vX.Y.Z`。标签推送本身不会触发 CD。手动来源只支持 `main` 或版本标签。打包要求目标提交属于远端 `main` 历史且已有同 SHA 的成功 push CI。PR 检查用于合并前验收。归档产物的保留期为 30 天，正式发布须核对 GitHub Release 及其资产。见[项目规范](PROJECT_STANDARDS.md#5-pull-request-流程)和[发布流程](RELEASE_PROCESS.md)。
