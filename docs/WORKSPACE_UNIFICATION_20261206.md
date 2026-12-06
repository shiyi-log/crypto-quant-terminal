# 本地工作区统一记录（2026-12-06）

活动主目录：`/Users/shiyi/Documents/ChatGPT/量化`；活动分支：`main`。
本次整理基线：`e699d19d06a24428b9cf68c17b5dd573f0675091`。

## 未完成业务成果保全

以下 7 个文件的原样改动已存入 Git 快照
`353feb9a3867745289fba4d2903f2269dd3e435b`，并以本地分支
`codex/wip-execution-20261206` 固定保存；同时保留原 stash 记录。

- `core/execution/cost_model.py`
- `core/execution/slippage_estimator.py`
- `core/execution/liquidation_model.py`
- `core/execution/tier_math.py`
- `tests/unit/execution/test_cost_model.py`
- `tests/unit/execution/test_slippage_estimator.py`
- `tests/unit/execution/test_liquidation_model.py`

快照不是可发布提交。保全前执行模块测试为 278 passed / 1 failed：
`TestLiquidationModel.test_short_position_liquidation_by_trade_price`
仍预期近似值 3018，而实现返回约 3017.92828685。
恢复基线后测试为 229 passed / 2 failed，另一个失败为
`TestLiquidationModel.test_long_position_liquidation_by_mark_price`
仍预期 49700，而实现返回约 49698.79518072。此次未改写业务断言，
也未把以上测试状态描述为通过。

下一次处理该任务时，先确认主目录干净和文件独占权，再使用
`git stash apply 353feb9a3867745289fba4d2903f2269dd3e435b` 恢复；
不要用 `pop` 删除唯一线索。修复与审核须独立完成。

## 旧工作树

Claude 旧工作树 `.claude/worktrees/strange-sammet-153484` 在整理前
无未提交或未跟踪改动，分支相对于 main 无独有提交。保留目录与分支
作为历史只读参考，停止在其中开发。12 个失效的 `/private/tmp/quant-*`
工作树登记已按 Git dry-run 核对并通过 `git worktree prune` 清理，
对应分支历史全部保留。

## 持续规则

根目录 `AGENTS.md` 是所有助手的统一协作规则；Gemini 同时读取
`GEMINI.md`。保持主目录干净不等于删除草稿、日志或运行数据。
主线提交只包含通信配置、入口和协作规则；不会推送、部署或迁移数据库。
