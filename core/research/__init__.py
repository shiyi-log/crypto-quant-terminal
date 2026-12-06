"""研究协议、统计和两阶段合同模块。

职责边界：
- research_protocol: 冻结研究证据、实验族冻结与候选评估（纯合同）
- research_statistics: 研究统计计算（B/M/index_draws）
- research_two_stage: 两阶段留出合同

登记仓（research_registry_store）和核验器（research_artifact_verifier）仍在根目录。
FrozenResearchEvidence 全项目唯一类对象，不保留重复实现。
"""
