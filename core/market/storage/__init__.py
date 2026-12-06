"""行情存储模块：K 线、订单流和共享值对象的 PostgreSQL 持久化。

本包包含从根目录迁移的存储层模块，职责边界：
- candle_storage: K 线数据的读写（COPY 批量暂存 + UPSERT）
- orderflow_storage: 订单流修订查询和统计
- storage_values: 共享值对象（数值校验、时间戳标准化、序列化）

DataStore 作为公开兼容门面，通过本包提供存储能力。
"""
