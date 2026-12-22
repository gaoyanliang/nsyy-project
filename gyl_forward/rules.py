"""已迁移路由精确白名单。

关键约束：shift_change 17 条已全部迁移，全部进入白名单。
若新增未迁移路由，必须先从白名单排除，否则会被转发到新服务得到 404。

白名单条目格式：(domain, method, 老系统路径正则)。
老系统所有业务路由挂在 ``/gyl`` 蓝图前缀下；新服务不带该前缀，
转发时由 proxy 层剥掉 ``/gyl``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

APP_VERSION = "APP_VERSION"
DISCHARGE_RISK = "DISCHARGE_RISK"
SHIFT_CHANGE = "SHIFT_CHANGE"
HOSPITAL_CLASS = "HOSPITAL_CLASS"
PRE_HOSPITAL_SYSTEM = "PRE_HOSPITAL_SYSTEM"
SIGNING = "SIGNING"
REHAB = "REHAB"


@dataclass(frozen=True)
class ForwardRule:
    domain: str
    method: str
    pattern: re.Pattern[str]


def _rule(domain: str, method: str, path: str) -> ForwardRule:
    return ForwardRule(domain, method, re.compile("^" + path + "$"))


# app_version：1 条，动态 type/detail
# discharge_risk：8 条，其中 patient_id 为整数
# shift_change：17 个路径（vip_list / query_patient_info / sign / refresh_shift_data 仅 POST，其余 POST/GET），共 30 条规则
# signing：7 条 POST，与老签名服务器签名路由一一对应（含云医签回调 /receive /receiver）
# rehab：2 条通配。康复是全新服务，老 Flask 中没有任何对应实现/路由，
#        因此无需逐条精确列出；/gyl/rehab/... 与 /gyl/rehab-* 全部转发到新服务，
#        剥掉 /gyl 后正好命中 gylapi 的 /rehab/... 路由。未命中时"回退老实现"
#        本身就是 404，不存在灰度保留旧逻辑的必要。
RULES: tuple[ForwardRule, ...] = (
    # ---------------- app_version（1 条）----------------
    _rule(APP_VERSION, "GET", r"/gyl/app_version/query_app_version/[^/]+/[^/]+"),
    _rule(APP_VERSION, "POST", r"/gyl/app_version/query_app_version/[^/]+/[^/]+"),
    # ---------------- discharge_risk（8 条）----------------
    _rule(DISCHARGE_RISK, "POST", r"/gyl/dr/patients/import"),
    _rule(DISCHARGE_RISK, "POST", r"/gyl/dr/patients/import-file"),
    _rule(DISCHARGE_RISK, "POST", r"/gyl/dr/patients/score"),
    _rule(DISCHARGE_RISK, "GET", r"/gyl/dr/patients"),
    _rule(DISCHARGE_RISK, "POST", r"/gyl/dr/patients/\d+/rescore"),
    _rule(DISCHARGE_RISK, "PUT", r"/gyl/dr/patients/\d+"),
    _rule(DISCHARGE_RISK, "GET", r"/gyl/dr/patients/\d+"),
    _rule(DISCHARGE_RISK, "GET", r"/gyl/dr/statistics/daily"),
    # ---------------- shift_change 已迁移（17 个路径 / 30 条）----------------
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/delete_shift_data"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/delete_shift_data"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/shift_data"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/shift_data"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/shift_data_by_key"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/shift_data_by_key"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/new_shift_data"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/new_shift_data"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/update_patient_count"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/update_patient_count"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/new_shift_bed_data"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/new_shift_bed_data"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/query_shift_config"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/query_shift_config"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/shift_config"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/shift_config"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/shift_info"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/shift_info"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/fourth_surgery"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/fourth_surgery"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/shift_change_report"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/shift_change_report"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/query_patient_info"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/fetch_doctor_title"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/fetch_doctor_title"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/dept_list"),
    _rule(SHIFT_CHANGE, "GET", r"/gyl/scs/dept_list"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/vip_list"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/sign"),
    _rule(SHIFT_CHANGE, "POST", r"/gyl/scs/refresh_shift_data"),
    # ---------------- hospital_class（1 条，type 字段分发 12 种操作）----------------
    _rule(HOSPITAL_CLASS, "POST", r"/gyl/hosp_class/v1"),
    # ---------------- pre_hospital_system（9 个路径 / 15 条）----------------
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/register"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/delete_register"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/update_patient_info"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/query_patient_info"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/query_patient_info"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/query_patient_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/query_patient_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/query_record_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/query_record_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/query_patient_record_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/query_patient_record_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/create_patient_record"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/create_patient_record"),
    _rule(PRE_HOSPITAL_SYSTEM, "POST", r"/gyl/phs/car_no_list"),
    _rule(PRE_HOSPITAL_SYSTEM, "GET", r"/gyl/phs/car_no_list"),
    # ---------------- signing（5 条，老签名服务器已下线，全部经 /gyl 同入口转发）----------------
    _rule(SIGNING, "POST", r"/gyl/signer/opera_sign"),
    _rule(SIGNING, "POST", r"/gyl/yun_signer/opera_sign"),
    _rule(SIGNING, "POST", r"/gyl/hand_signer/opera_sign"),
    _rule(SIGNING, "POST", r"/gyl/signer/store_pdf"),
    _rule(SIGNING, "POST", r"/gyl/receive"),
    _rule(SIGNING, "POST", r"/gyl/receiver"),
    _rule(SIGNING, "POST", r"/gyl/receiver/yunsign/verifySignData"),
    # ---------------- rehab（3 条通配）----------------
    # /gyl/rehab/... 接口（GET/POST）+ /gyl/rehab-* 后端托管静态页/JS。
    # 等号右侧必须是斜杠或连字符，避免误吞 /gyl/rehab 之外的未知路径。
    _rule(REHAB, "GET", r"/gyl/rehab[-/].*"),
    _rule(REHAB, "POST", r"/gyl/rehab[-/].*"),
    # OPTIONS：本地前端 6060 → 8080 跨域，POST(JSON) 触发预检；老 Flask 无 rehab
    # 路由会 404，故转交 gylapi 最外层 CORSMiddleware 应答（白名单含 localhost:6060）。
    _rule(REHAB, "OPTIONS", r"/gyl/rehab[-/].*"),
)

# shift_change 已全部迁移；保留空元组以兼容测试与文档自检。
SHIFT_CHANGE_NOT_MIGRATED: tuple[str, ...] = ()


def match_rule(method: str, path: str) -> ForwardRule | None:
    """按 method + path 精确匹配；未命中一律返回 None（继续走老实现）。"""
    upper = method.upper()
    for rule in RULES:
        if rule.method == upper and rule.pattern.fullmatch(path):
            return rule
    return None


def to_upstream_path(path: str) -> str:
    """剥掉老系统 ``/gyl`` 前缀，得到新服务路径。"""
    return path[len("/gyl") :] if path.startswith("/gyl/") else path


def count_by_domain() -> dict[str, int]:
    return {
        domain: sum(1 for rule in RULES if rule.domain == domain)
        for domain in dict.fromkeys(rule.domain for rule in RULES)
    }
