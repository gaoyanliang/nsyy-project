"""康复排班域的固定规则常量。

所有常量均为不可变对象（tuple / frozenset / MappingProxyType）：gunicorn 多 worker
下每个 worker 持有相同副本，任何请求都不得修改这些对象。

规则口径（用户确认）：
- 排班最小单位：半天（AM / PM）。
- 行政班：周一至周五 AM+PM、周六 AM，共 5.5 天。
- 夏季固定为 5-10 月：AM 08:30-12:00，PM 14:30-18:00；
  冬季固定为 11-4 月：AM 08:00-11:30，PM 14:00-17:30。
- 两部（康复治疗一部、康复治疗二部）人员各自独立排班。
- 节假日按内置国务院通知常量认定；调休补班日按正常工作日排行政班。
- 治疗师：周六 PM、周日 AM/PM、节假日 AM/PM 每半天 2 人值班。
- 评估师：周六 PM、周日不上班；节假日每半天 1 人值班。
- 值班产生调休额度（半天为单位），值班人的调休只能在其下一周使用。
"""

from __future__ import annotations

from types import MappingProxyType

# 院内真实科室 ID（HIS dept_id），作为 rehab 域的 dept_code。
DEPT_CODES = ("12496", "12497")
DEPT_NAMES = MappingProxyType({"12496": "康复治疗一部", "12497": "康复治疗二部"})

ROLE_THERAPIST = "therapist"
ROLE_ASSESSOR = "assessor"
ROLES = (ROLE_THERAPIST, ROLE_ASSESSOR)

SLOT_AM = "AM"
SLOT_PM = "PM"
SLOTS = (SLOT_AM, SLOT_PM)

SUMMER_MONTHS = frozenset({5, 6, 7, 8, 9, 10})
SEASON_SUMMER = "summer"
SEASON_WINTER = "winter"
TIME_RANGES = MappingProxyType({
    SEASON_SUMMER: MappingProxyType({SLOT_AM: "08:30-12:00", SLOT_PM: "14:30-18:00"}),
    SEASON_WINTER: MappingProxyType({SLOT_AM: "08:00-11:30", SLOT_PM: "14:00-17:30"}),
})

DAY_WORKDAY = "workday"
DAY_MAKEUP = "makeup_workday"
DAY_SATURDAY = "saturday"
DAY_SUNDAY = "sunday"
DAY_HOLIDAY = "holiday"

SLOT_TYPE_ADMIN = "admin"
SLOT_TYPE_DUTY = "duty"
SLOT_TYPE_COMP_LEAVE = "comp_leave"
SLOT_TYPE_ANNUAL_LEAVE = "annual_leave"
SLOT_TYPES = (SLOT_TYPE_ADMIN, SLOT_TYPE_DUTY, SLOT_TYPE_COMP_LEAVE, SLOT_TYPE_ANNUAL_LEAVE)
SLOT_TYPE_NAMES = MappingProxyType({
    SLOT_TYPE_ADMIN: "行政班", SLOT_TYPE_DUTY: "值班", SLOT_TYPE_COMP_LEAVE: "调休",
    SLOT_TYPE_ANNUAL_LEAVE: "年假",
})

# 年假：默认每人每年 5 天（10 个半天），可由 rehab_staff.annual_leave_days 单人覆盖。
# 历史数据按全年均匀分散生成；将来管理员在页面上自行排年假。
DEFAULT_ANNUAL_LEAVE_DAYS = 5
MAX_ANNUAL_LEAVE_DAYS = 30

THERAPIST_DUTY_PER_SLOT = 2
ASSESSOR_DUTY_PER_SLOT = 1

# 调休有效期：值班次日起 1 个自然月，且不超过当年 12/31（跨年清零，不累积）。
COMP_TIME_VALID_MONTHS = 1

SOURCE_GENERATED = "generated"
SOURCE_IMPORTED = "imported"
SOURCE_MANUAL = "manual"

# 操作记录：操作人取当前登录人（请求体 operator/operator_user_name/name，OA 会话注入）；
# 均未传时记「系统」，不再用固定人名兜底（历史遗留的固定账号会把审计冒记到个人头上）。
DEFAULT_OPERATOR = "系统"

# 三位种子超级管理员：只有他们能新增/删除管理员；新增的管理员均为普通管理员。
SUPER_ADMINS = ("王辉", "刘春敏", "崔世阳")
# 不入库的特殊操作人（OA 通用账号）：名字为 admin 时拥有全部权限。
SPECIAL_ADMIN = "admin"

LOG_STAFF_IMPORT = "staff_import"
LOG_STAFF_UPDATE = "staff_update"
LOG_STAFF_DELETE = "staff_delete"
LOG_SCHEDULE_UPSERT = "schedule_upsert"
LOG_SCHEDULE_DELETE = "schedule_delete"
LOG_SCHEDULE_COPY = "schedule_copy"
LOG_BACKFILL = "backfill"
LOG_ADMIN_ADD = "admin_add"
LOG_ADMIN_DELETE = "admin_delete"

LOG_TARGET_STAFF = "staff"
LOG_TARGET_SCHEDULE = "schedule"
LOG_TARGET_RANGE = "range"
LOG_TARGET_ADMIN = "admin"
