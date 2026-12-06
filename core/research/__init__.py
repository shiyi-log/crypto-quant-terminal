"""研究协议、统计、两阶段合同、登记仓与核验器模块。

职责边界：
- research_protocol: 冻结研究证据、实验族冻结与候选评估（纯合同）
- research_statistics: 研究统计计算（B/M/index_draws）
- research_two_stage: 两阶段留出合同
- research_registry_store: 研究族持久登记、失败留痕和留出消费
- research_artifact_verifier: 离线核验研究文件字节与闭盘质量

FrozenResearchEvidence 全项目唯一类对象，不保留重复实现。
"""
