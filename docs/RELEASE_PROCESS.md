# 代码归档、版本与发布

代码发布与交易批准分别验证。发布包不会创建策略上线、资金升级或异常恢复
批准，也不能解除账户风险锁。正式实盘仍遵循重构计划的人工批准。

## 发布顺序

1. 按变更范围完成测试、中文台账与独立中文提交。发布版本以 `pyproject.toml` 为准，
   同步 `uv.lock`，并更新 `docs/CHANGELOG.md`。版本必须为 X.Y.Z。
2. 通过[项目 PR 流程](PROJECT_STANDARDS.md#5-pull-request-流程)将候选变更合入远端 main。
3. 合并后重新核对远端 main 上本次发版的提交 SHA，等待该 SHA 的 push CI 成功。
   PR 检查只用于合并前验收。main 的 push CI 成功后自动产生源码和前端归档。
4. 在已通过的同一提交创建唯一的附注标签 `vX.Y.Z` 并推送。标签与项目版本
   必须完全相同；不能在同一提交增加多个发布标签。
5. 显式触发 CD 的 `workflow_dispatch`，输入 `ref=vX.Y.Z`。工作流只接受 main
   或版本标签，且提交必须属于 origin/main 历史，并有同 SHA 的成功 push CI。
6. CD 重新构建，在 build.json 记录 commit/version/package；归档与 SHA-256
   作为 Actions 产物。独立 Release job 重新核验远端标签、包名、校验和和
   build.json 身份，然后创建 GitHub Release。已有 Release 不覆盖。

按上述流程，自动归档发生在新增版本标签之前。标签推送本身不会触发 CD，
因此应执行第 5 步的标签发布调度。以实际 GitHub Release 和资产核验发布结果。

源码归档遵循受跟踪的 `.gitattributes`。历史 `.venv.broken-20261024`
通过 `export-ignore` 排除，保留工作区原文件；发布审计须检查真实归档成员，
不能只按工作区文件列表推断包内容。不得解引用包内本机绝对路径软链接。

## 完成证据

交付记录需包含版本、提交、标签、精确 SHA 的 CI、CD、Release 和归档校验和。
只有 CI/CD 结束并确认 Release 存在后才报告发布完成。数据库变更同时需独立
备份恢复证据；代码回滚保留新的成交、风险和审批事实。

当前 CI 包含隔离 PostgreSQL 17 全后端测试、冻结身份硬门禁、全前端
Vitest、TypeScript 类型检查、生产构建和锁定版本 Chromium 的 Playwright
流程。浏览器夹具读取真实 dist，拦截全部 API 和外部请求，覆盖四种视口、
读取失败、未知状态、迟到响应、认证恢复入口及环境栏滚动保持。截图与失败
证据作为 Actions 产物保存，不能替代真实账户、交易或审批验收。

2026-11-17 已核对提交 `7f36e395b066d6dd6b52cec6d0332d8081f0f9e0` 的
[CI](https://github.com/shiyi-log/crypto-quant-terminal/actions/runs/43940765567)
和 [main 归档 CD](https://github.com/shiyi-log/crypto-quant-terminal/actions/runs/43941792615)
成功。该提交仍为 0.2.1 之后的开发代码，没有新的版本标签；main 归档不构成
新的 GitHub Release。后续发布必须重新核对实际交付 SHA。
