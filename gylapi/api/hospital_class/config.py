"""hospital_class（院内讲座）域配置与常量。

对应旧 ``gylmodules/hospital_class/hosp_class_server.py`` 中的硬编码值：
- 管理员人员 ID、审批人名单、签到中心点/半径 → 收敛为常量（业务规则，非凭据）。
- OA 库连接（旧 class_report 第 409 行硬编码）→ 复用统一配置的 OA 库参数，
  未配置时 class_report 的 sign_in 分支明确失败，不回退到硬编码口令。
"""

from __future__ import annotations

from ...core.config import get_settings

# 管理员：申请时若为管理员且状态=1，直接置为 2（已批复），与旧逻辑一致。
ADMIN_PERSON_IDS: frozenset[int] = frozenset({11171, 10711, 10014, 111146})

# 新讲座待审批的通知对象（旧 class_apply 硬编码）。
APPROVERS: tuple[dict[str, object], ...] = (
    {"user_id": 11171, "user_name": "黄满利"},
    {"user_id": 10711, "user_name": "郭鑫"},
    {"user_id": 10014, "user_name": "彭巍"},
)

# 签到地理位置：中心点 (lat, lng) 与半径（米），与旧 verify_location 一致。
CHECKIN_CENTER_LAT = 32.993527
CHECKIN_CENTER_LNG = 112.489355
CHECKIN_RADIUS_METERS = 350.0

# 消息通知类型与发送者（旧 app_notify 硬编码）。
NOTIFY_TYPE = 111
NOTIFY_TITLE = "新讲座通知"
NOTIFY_SENDER_ID = 1
NOTIFY_SENDER_PERS_ID = 110100
NOTIFY_SENDER_NAME = "admin"


def oa_db_kwargs() -> dict[str, object]:
    """OA 库连接参数，来自统一配置（医生同步共用同一 OA 库凭据）。

    旧实现把 host/user/password/database 直接写在 class_report 里，
    迁移后一律走配置；未配置时返回空 host，调用方据此明确失败。
    """
    settings = get_settings()
    if not settings.doctor_sync_db_host:
        return {}
    return settings.doctor_sync_db_connect_kwargs()
