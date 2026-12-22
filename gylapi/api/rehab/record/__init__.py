"""康复临床业务域（Phase 0-4，设计基线 data/REHAB_SYSTEM_DESIGN.md v2.1）。

职责分层：
- rules.py      纯函数业务规则（特殊命中、科室+诊断映射、分期判定、确定性随机、频次解析）
- store.py      ClinicalStore：仅持 Database 引用，全部临床表持久化，多 worker 安全
- service.py    业务编排（医嘱同步、计划生成、评定生成、分配、治疗记录、待办、签名）
- router.py     /rehab/clinical/* 接口（compact 契约、confirm=true、操作人入参）
- sync_job.py   HIS 医嘱抓取 cron 入口（python -m）
- comparison.py 历次评估对比（R17，跨住院）

所有写操作复用 rehab_change_log 审计，与业务数据同事务；响应沿用 compact 契约。
"""
