# 量化项目共享工作区规则

开发、研究、验证和 PR 交付遵循[量化项目规范](docs/PROJECT_STANDARDS.md)。

所有本地助手使用同一主目录 `/Users/shiyi/Documents/ChatGPT/量化` 和
`main` 分支。开始前执行 `pwd`、`git branch --show-current`、
`git status --short`；路径或分支不符时停止写入，回到主目录核对。

## 协作和写入

- 总线范围固定为 project=`quant`、team=`quant-local`。
- 先查总线与未提交改动，再领取明确的文件范围；同一文件同时只有一个修改者。
- 不自动创建 worktree、克隆副本或切换共享分支。旧 `.claude/worktrees/`
  仅供历史读取，不再作为开发目录。
- 任务需要 PR 分支时，由协调者按项目规范安排隔离检出，共享主目录保持在 `main`。
- Codex 负责当前整合与 Git 写操作。其他助手完成改动后报告文件和验证结果，
  等待整合，不自行提交、推送、重置或整理他人文件。
- 未明确分配任务时不从旧聊天、自动提示或历史待办续写业务。

## 保持干净

- 每个任务结束必须检查 `git status --short`。验证通过的改动按任务提交。
- 未通过或未完成的改动保存在命名的本地 WIP 分支/快照，并记录恢复方式；
  不以测试通过或可发布成果的名义提交到主线。
- 禁止为了清空状态使用 `git reset --hard`、`git clean`，或忽略业务源代码。
- 数据库、WAL、认证信息、日志、采集服务和后台作业不能作为清理对象。
- 不因“工作区干净”自动推送、部署、迁移数据库或执行交易。

通信入口与验收见 `tools/codex_bridge/LOCAL_COLLABORATION.md`。
本地未完成成果清单见 `docs/WORKSPACE_UNIFICATION_20261206.md`。
