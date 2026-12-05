"""discharge_risk 域配置（迁移版）。

- 评分常量逐字复制自旧 ``gylmodules/discharge_risk/config.py``，保证评分结果一致。
- 数据库连接串从 ``GYL_DR_DATABASE_URL`` 读取，未配置时为空字符串，
  由 database 层显式报错，不静默连库。
- Redis 不设域专属连接串：复用 ``gylapi.core.redis`` 全局底座（``GYL_REDIS_*``）。
  旧系统 DR 的 ``REDIS_URL`` 与全局 Redis 本就同为 127.0.0.1:6379/2（同一实例同一库），
  故灰度期新旧进程共享 ``lock:import`` 与 ``stat:daily:*``，恰好避免双写；
  另设独立客户端反而可能连到不同实例导致锁不互通。启用本域时须同时开启
  ``GYL_REDIS_ENABLED``，否则 redis_store 显式抛 RedisUnavailable。
"""

from __future__ import annotations

import os

# 数据库连接串必须外置，默认空（无硬编码口令）
DATABASE_URL = os.getenv("GYL_DR_DATABASE_URL", "").strip()

# ---- 以下为评分常量，与旧 config.py 逐字一致 ----
SCORE_VERSION = "v1.1-20261028"

RED_DIRECT_FIELDS = ["abandon_treatment", "auto_discharge"]
RED_DIRECT_LEAVE_MODE = "非医嘱离院"
ORANGE_DIRECT_FIELDS = ["patient_request_discharge"]

RISK_LOW = "低风险"
RISK_MEDIUM = "中风险"
RISK_HIGH = "高风险"
RISK_CRITICAL = "极高风险"

RISK_COLOR = {
    RISK_LOW: "绿色",
    RISK_MEDIUM: "黄色",
    RISK_HIGH: "橙色",
    RISK_CRITICAL: "红色",
}
RISK_RANK = {RISK_LOW: 0, RISK_MEDIUM: 1, RISK_HIGH: 2, RISK_CRITICAL: 3}
RISK_KEY = {RISK_LOW: "low", RISK_MEDIUM: "medium", RISK_HIGH: "high", RISK_CRITICAL: "critical"}
