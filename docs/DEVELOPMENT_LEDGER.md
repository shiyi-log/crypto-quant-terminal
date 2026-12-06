# 开发台账

需要接续开发、复核或交付的变更记录在这里。每条写明提交或运行身份、环境、证据和未覆盖范围；仅记录实际验证结果。

## 2026-12-07｜一键启动与资源重构

- 根目录以 `run.py` 为唯一入口。进程身份、端口、运行模式和风险门禁由运行域管理；查看日志与停止服务分别操作。
- 数据库资源按全局、Demo、Binance 凭据三个职责归位，原迁移编号及校验字节保持不变。工作区整理不更改真实数据库或后台研究进度。
- 现行文档按业务域归并，冻结输入与历史证据分开管理。旧记录和恢复路径见[历史索引](HISTORY.md)。
- 精确提交、CI、审查、发版和资产校验见 [PR #6](https://github.com/shiyi-log/crypto-quant-terminal/pull/6)及对应 Release 回执。代码交付、部署、实际交易与批准分别验收。

此前按日记录见[旧台账](https://github.com/shiyi-log/crypto-quant-terminal/blob/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs/DEVELOPMENT_LEDGER.md)。
