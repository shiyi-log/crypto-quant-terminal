"""订单流查询与投影模块。

职责边界：
- orderflow_queries: 只读订单流查询（筛选、投影、统计），供 HTTP 路由共享
- orderflow_projection: 纯观察投影，从修订记录重建观察与有序历史

orderflow_detector（检测）、orderflow_maturity（成熟度）等仍在根目录，后续按闭包迁移。
"""
