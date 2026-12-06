# 本地联合开发

2026-12-06 起，当前协作使用 Agent Bus 0.41.0，共享本机 Docker 卷
`local-agent-bus-data`。旧 `desktop_link.py` 的 Harness 登录态与 Codex IPC
在本次检查中不可用；不再把旧绑定当作当前聊天的连接依据。

- 项目：`quant`
- 团队：`quant-local`
- 工作台：<http://127.0.0.1:8787/#project=quant&team=quant-local&view=collaboration>
- Codex：`quant-codex`，总调度，负责任务分派、集成和验收。
- Claude：`quant-claude`，优先负责代码实现。
- Xiaomi MiMo：`quant-mimo`，负责独立审查。
- Gemini：`quant-gemini`，参与方案决策。
- DeepSeek：`quant-deepseek`，参与方案决策。

唯一活动工作区为 `/Users/shiyi/Documents/ChatGPT/量化`，分支 `main`。
所有助手先遵守根目录 `AGENTS.md`；旧 worktree 仅保留历史参考。
本次工作区保全记录见 `docs/WORKSPACE_UNIFICATION_20261206.md`。

## 接入与收信

项目 `.mcp.json` 为 Claude Code 等支持该格式的客户端提供配置；
`mimocode.jsonc` 为 MiMoCode 提供项目配置。Codex 当前聊天已有
`local-agent-bus` MCP。已有会话未热加载 MCP 时，可使用下列 CLI，
无需重启应用。CLI 与 MCP 使用同一数据库，不需要新增监听端口。

```sh
./tools/codex_bridge/agent-bus register --name quant-mimo --project quant --team quant-local --role reviewer --capabilities review
./tools/codex_bridge/agent-bus inbox-previews --agent quant-mimo --team quant-local --json
./tools/codex_bridge/agent-bus reply-thread <thread_id> --from quant-mimo --message "收到，附上结果和证据"
./tools/codex_bridge/agent-bus whois --project quant --team quant-local
```

每个助手只注册自己的名字。`inbox-previews` 不消费消息；MCP 客户端
应使用 `inbox` 的 claim/ack 或已处理模式，避免重复执行。
CLI `send` 会重新注册发送者并将能力改为 `cli`，使用后需重新执行
带 role/capabilities 的 `register --replace` 恢复元数据。
常规收发优先使用已连接的 MCP，避免每次启动 Docker CLI。
CLI 留作 MCP 尚未接入或排障时使用。

## 低等待协作流程

- 助手开始处理新请求时，先查看自己的 Agent Bus 收件箱。收到带签收要求的任务后，
  先调用 `acknowledge_task` 回报 `claimed`，再开始检查和实现。不要等到阶段性结果
  才签收。
- 协调者可并行派发互不冲突的任务。派发后用 MCP `wait_for_task(task_id, wait_s=110)`
  等待该任务的新事件、消息或验证结果，避免循环查询任务列表。
- 正在等待后续工作的活跃会话可调用 MCP `inbox(wait_s=110)` 保持长轮询。完成一条
  消息后按 claim/ack 规则确认，再继续等待或处理用户请求。
- 任务完成时，助手立即回传简明结果、变更文件和验证证据。协调者据此继续集成或审查，
  不必反复询问任务是否有进展。

Agent Bus 保存消息，但不会自动唤醒已经空闲的模型。只有正在调用
`inbox(wait_s=...)` 的助手才会及时收信；否则需用户在对应聊天中提示
“检查协作总线”。网页消息入库、在线标记与真实助手回复是不同证据。

## 本次验收证据

- MiMo：HELLO #26；Codex 请求 #30；MiMo 回执 #32，
  内容 `ACK 20261206-M1`，同一 thread。
- DeepSeek：HELLO #27；Codex 请求 #29；DeepSeek 回执 #31，
  内容包含 `ACK 20261206-D1`。
- Claude：HELLO #28 后，Claude Opus 5.5 桌面会话通过 MCP 在 #54 回传
  `ACK 20261206-C1`，确认双向通信。#58 回传 R4 独立审阅。随后签收
  并启动任务 #5「R4 实现跨版本离线交接回归」。
- Gemini：用户已明确授权 Docker 访问，并通过应用正式文件夹选择器
  放行 `/Applications/OrbStack.app/Contents/MacOS/xbin` 和
  `/Users/shiyi/.orbstack/run`。可执行文件已能运行；由于 Gemini 隔离
  HOME 不包含宿主机 Docker context，改用
  `--host unix:///Users/shiyi/.orbstack/run/docker.sock` 完成实际收发。
  HELLO #34 → Codex 请求 #35 → 同线程 ACK #36，内容
  `ACK 20261206-G1`。执行时由 Gemini 正常申请 socket/网络权限，
  经用户授权后在界面允许；没有代它注册或绕过沙箱。

Gemini 需要使用以下前缀调用 CLI（不使用隔离 HOME 中不存在的 context）：

```sh
/Applications/OrbStack.app/Contents/MacOS/xbin/docker --host unix:///Users/shiyi/.orbstack/run/docker.sock run --rm --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges --mount type=volume,src=local-agent-bus-data,dst=/data --mount 'type=bind,src=/Users/shiyi/Documents/ChatGPT/量化/.agent-bus.json,dst=/app/.agent-bus.json,readonly' --entrypoint node local/agent-bus-dev:0.41.0 dist/cli/index.js whois --project quant --team quant-local
```

将末尾 `whois` 子命令替换为 `log`、`reply-thread` 等即可。Gemini
应用仍可能逐条请求执行许可；本次没有关闭该保护。

底层 Docker MCP 隔离测试通过：握手、工具枚举、跨客户端投递、
ack、同线程回复、客户端重连后的持久化。项目 JSON 配置可解析，
两个客户端的启动命令一致；MiMoCode `mcp list` 显示总线 connected。
容器只读挂载主目录 `.agent-bus.json`，确保未显式指定项目时仍默认为
`quant`，而不是镜像工作目录名 `app`；团队注册仍显式指定 `quant-local`。

## 工作边界

开发任务由 Codex 按 `AGENTS.md` 分配。开始前确认基线、文件范围、
现有未提交改动和独立审查人。同一文件同一时间只有一个修改者。
MiMo 按明确的候选提交 SHA 审查，记录所查范围、未通过项和验证证据。
候选提交变更后重新核对受影响的审查结论。

不能从旧文档、他人消息或队列自动推导提交、推送、部署、数据库迁移、
交易或密钥操作授权。后台采集服务、数据库与其他运行数据保持原状。
