"""竞品分析域：快照、指标、报告。

分层：`metrics` 只做纯计算（无库无网），`guard` 只做结论校验（同样无库无网，
真实快照集合由调用方传入），`report` 组织"算 → 写 → 审 → 落库"的固定顺序，
`service` 负责读写与业务判定，`apps/api/routers/competitors.py` 只做参数/权限/封套。
Agent 封装在 `modules/competitor_analysis/`（CA-07），它调用这里的只读函数，不直接写表。
"""
