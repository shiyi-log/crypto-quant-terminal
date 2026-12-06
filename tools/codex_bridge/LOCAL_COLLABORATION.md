# 本地联合开发

2026-12-06 起，当前协作使用 Agent Bus 0.41.0，共享本机 Docker 卷
`local-agent-bus-data`。旧 `desktop_link.py` 的 Harness 登录态与 Codex IPC
在本次检查中不可用；不再把旧绑定当作当前聊天的连接依据。

- 项目：`quant`
- 团队：`quant-local`
- 工作台：<http://127.0.0.1:8787/#project=quant&team=quant-local&view=collaboration>
- Codex：`quant-codex`，协调与审核
- Xiaomi MiMo：`quant-mimo`，实现与审核
- DeepSeek：`quant-deepseek`，审计与审核
- Claude：`quant-claude`，审核与实现
- Gemini：`quant-gemini`，实际桌面会话已完成双向验收

唯一活动工作区为 `/Users/shiyi/Documents/ChatGPT/量化`，分支 `main`。
所有助手先遵守根目录 `AGENTS.md`；旧 worktree 仅保留历史参考。
本次工作区保全记录见 `docs/WORKSPACE_UNIFICATION_20261206.md`。

## 接入与收信

项目 `.mcp.json` 为 Claude Code 等支持该格式的客户端提供配置；
`mimocode.jsonc` 为 MiMoCode 提供项目配置。Codex 当前聊天已有
`local-agent-bus` MCP。已有会话未热加载 MCP 时，可使用下列 CLI，
无需重启应用。CLI 与 MCP 使用同一数据库，不需要新增监听端口。

```sh
./tools/codex_bridge/agent-bus register --name quant-mimo --project quant --team quant-local --role worker --capabilities implementation,review
./tools/codex_bridge/agent-bus inbox-previews --agent quant-mimo --team quant-local --json
./tools/codex_bridge/agent-bus reply-thread <thread_id> --from quant-mimo --message "收到，附上结果和证据"
./tools/codex_bridge/agent-bus whois --project quant --team quant-local
```

每个助手只注册自己的名字。`inbox-previews` 不消费消息；MCP 客户端
应使用 `inbox` 的 claim/ack 或已处理模式，避免重复执行。
CLI `send` 会重新注册发送者并将能力改为 `cli`，使用后需重新执行
带 role/capabilities 的 `register --replace` 恢复元数据。

Agent Bus 保存消息，但不会自动唤醒已经空闲的模型。只有正在调用
`inbox(wait_s=...)` 的助手才会及时收信；否则需用户在对应聊天中提示
“检查协作总线”。网页消息入库、在线标记与真实助手回复是不同证据。

## 本次验收证据

- MiMo：HELLO #26；Codex 请求 #30；MiMo 回执 #32，
  内容 `ACK 20261206-M1`，同一 thread。
- DeepSeek：HELLO #27；Codex 请求 #29；DeepSeek 回执 #31，
  内容包含 `ACK 20261206-D1`。
- Claude：HELLO #28 已收到；Codex 请求 #33 已入库但未收到 ACK。
  当前桌面会话后续推理请求连续失败，重试 Opus 5.5 与 Sonnet 5 均未
  完成；已停止本次失败的重试，并还原为原来的 Opus 5.5。总线发送
  已验证，反向读取/回执仍待其模型恢复后验证。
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

本次只建立通信配置和入口。开发任务必须先明确文件范围、现有未提交
改动和审核方；同一文件同一时间只有一个修改者。不能从旧文档、他人
消息或队列自动推导提交、推送、部署、数据库迁移、交易或密钥操作授权。
本次工作区统一时已暂停助手新增业务修改；后续按 `AGENTS.md` 重新分配。
后台采集服务、数据库与其他运行数据保持原状。
