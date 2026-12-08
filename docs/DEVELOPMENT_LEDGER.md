# 开发台账

需要接续开发、复核或交付的变更记录在这里。每条写明提交或运行身份、环境、证据和未覆盖范围；仅记录实际验证结果。

## 2026-12-08｜用官方 Vben 重建前端

- 来源为 [Vben v5.7.0 固定提交](https://github.com/vbenjs/vue-vben-admin/tree/63a38dce49ba109f61607994e21ba921d8e970e9)，保留 MIT 许可，删除旧应用、上游演示和其他 UI 模板。业务代码按会话和行情归位，沿用 `run.py` 构建与启动。
- Node 22.22.0 / pnpm 10.33.4 冻结安装，26 项单测、类型检查、生产构建和 3 项 Chromium 离线测试通过。浏览器用候选产物和本机现有认证/API 验证会话、Binance 快照及 PostgreSQL 归档；BTC/USDT 1 小时两个来源在该次浏览器验收各返回 80 根 K 线。记录数是当次观察；快照读取可能入库。
- 候选构建的验证未替换运行站点，未验证真实账号密码表单或交易链路。账户、订单流、研究和运行状态按[重构计划](REFACTOR_PLAN.md#r5前端按业务归属接线)分批恢复。

## 2026-12-07｜一键启动与资源重构

- 根目录以 `run.py` 为唯一入口。进程身份、端口、运行模式和风险门禁由运行域管理；查看日志与停止服务分别操作。
- 数据库资源按全局、Demo、Binance 凭据三个职责归位，原迁移编号及校验字节保持不变。工作区整理不更改真实数据库或后台研究进度。
- 现行文档按业务域归并，冻结输入与历史证据分开管理。旧记录和恢复路径见[历史索引](HISTORY.md)。
- 精确提交、CI、审查、发版和资产校验见 [PR #6](https://github.com/shiyi-log/crypto-quant-terminal/pull/6)及对应 Release 回执。代码交付、部署、实际交易与批准分别验收。

此前按日记录见[旧台账](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/DEVELOPMENT_LEDGER.md)。
