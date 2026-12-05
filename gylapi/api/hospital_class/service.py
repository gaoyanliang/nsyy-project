"""hospital_class（院内讲座）域业务逻辑。

对应旧 ``gylmodules/hospital_class/hosp_class_server.py``。迁移要点：
- 所有 SQL 从 f-string 拼接改为参数化（``%s`` + params），消除注入风险；
- 用全局 ``db``（Database）替代老 ``DbUtil``，失败抛 DatabaseError 而非静默 -1；
- 12 种 type 与旧实现一一对应，字段与文案逐字保持（前端契约不变）；
- OA 跨库查询（旧 class_report 硬编码 oa_test 连接）改为独立 Database 实例 +
  配置外置，未配置 OA 凭据时明确失败；
- 通知保持 fire-and-forget：复用公共层 socket_push，异常不影响主流程；
- 删除老代码里的死数据（all_pers_id 巨型列表）。

同步 I/O 规范：Database 是同步依赖，本模块全部为同步函数，由 FastAPI
把路由放进线程池执行；不在 async 路由里直接调这些函数。
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from ...core.config import Settings, get_settings
from ...core.db import Database, DatabaseError
from ...core.logging import get_logger
from .config import (
    ADMIN_PERSON_IDS,
    APPROVERS,
    CHECKIN_CENTER_LAT,
    CHECKIN_CENTER_LNG,
    CHECKIN_RADIUS_METERS,
    NOTIFY_SENDER_ID,
    NOTIFY_SENDER_NAME,
    NOTIFY_SENDER_PERS_ID,
    NOTIFY_TITLE,
    NOTIFY_TYPE,
    oa_db_kwargs,
)

logger = get_logger("gylapi.hospital_class")

# 列名来自请求 body，拼进 UPDATE SET / INSERT 前必须校验格式（只允许标识符字符），
# 否则可注入。用格式校验而非固定白名单，避免漏掉实际存在的列导致合法请求被拦。
_SAFE_COLUMN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_columns(keys) -> tuple[str, ...]:
    cols = tuple(str(key) for key in keys)
    for col in cols:
        if not _SAFE_COLUMN.fullmatch(col):
            raise HospitalClassError(f"非法字段名: {col}")
    return cols


class HospitalClassError(Exception):
    """业务错误：携带旧契约的失败文案。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _parse_att(value: Any) -> Any:
    """class_att / qu_answer 等 JSON 文本列，按老逻辑解析为对象。"""
    if value and isinstance(value, str):
        return json.loads(value)
    return value


def _wgs84_to_gcj02(lng: float, lat: float) -> tuple[float, float]:
    """WGS84 → GCJ02，逐字搬自 gylmodules/utils/location.py（纯数学，无状态）。"""
    pi = 3.1415926535897932384626
    ee = 0.00669342162296594323
    a = 6378245.0

    def out_of_china(lng_: float, lat_: float) -> bool:
        return not (73.66 < lng_ < 135.05 and 3.86 < lat_ < 53.55)

    def transform_lat(x: float, y: float) -> float:
        ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * pi) + 20.0 * math.sin(2.0 * x * pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(y * pi) + 40.0 * math.sin(y / 3.0 * pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(y / 12.0 * pi) + 320 * math.sin(y * pi / 30.0)) * 2.0 / 3.0
        return ret

    def transform_lng(x: float, y: float) -> float:
        ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * pi) + 20.0 * math.sin(2.0 * x * pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(x * pi) + 40.0 * math.sin(x / 3.0 * pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(x / 12.0 * pi) + 300.0 * math.sin(x / 30.0 * pi)) * 2.0 / 3.0
        return ret

    if out_of_china(lng, lat):
        return lng, lat
    d_lat = transform_lat(lng - 105.0, lat - 35.0)
    d_lng = transform_lng(lng - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * pi
    magic = math.sin(rad_lat)
    magic = 1 - ee * magic * magic
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((a * (1 - ee)) / (magic * sqrt_magic) * pi)
    d_lng = (d_lng * 180.0) / (a / sqrt_magic * math.cos(rad_lat) * pi)
    return lng + d_lng, lat + d_lat


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点球面距离（米），逐字搬自老 haversine。"""
    radius = 6371000
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    h = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def _verify_location(lng: Any, lat: Any) -> bool:
    gcj_lng, gcj_lat = _wgs84_to_gcj02(float(lng), float(lat))
    return _haversine(CHECKIN_CENTER_LAT, CHECKIN_CENTER_LNG, gcj_lat, gcj_lng) <= CHECKIN_RADIUS_METERS


def _notify(pers_list: list[dict[str, Any]], context: str) -> None:
    """异步通知，fire-and-forget；失败只记日志，不影响业务主流程。

    老实现用 global_tools.start_thread(app_notify, ...) →
    message_server.batch_send_notification_message → socket/Redis 推送。
    这里复用公共层 socket_push，保持"通知不阻塞请求"的语义。
    """
    if not pers_list:
        return
    try:
        from ...common.global_tools import socket_push

        msg = {
            "type": NOTIFY_TYPE,
            "title": NOTIFY_TITLE,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "description": context,
        }
        socket_push("院内讲座通知", {
            "socketd": ["m_app", "m_user"],
            "type": NOTIFY_TYPE,
            "pers_id": [item.get("user_id") for item in pers_list],
            "receiver_name": ",".join(str(item.get("user_name", "")) for item in pers_list),
            "timer": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "socket_data": msg,
        })
    except Exception as exc:  # noqa: BLE001 - 通知是旁路
        logger.warning("hospital_class_notify_failed reason=%s", type(exc).__name__)


def _oa_database() -> Database:
    """OA 库独立连接（class_report 跨库查询），未配置则明确失败。"""
    kwargs = oa_db_kwargs()
    if not kwargs.get("host"):
        raise HospitalClassError("统计报表未配置 OA 库连接（GYL_DOCTOR_SYNC_DB_HOST 等）")
    base = get_settings()
    oa_settings = base.model_copy(update={
        "db_enabled": True,
        "db_host": str(kwargs["host"]),
        "db_user": str(kwargs["user"]),
        "db_password": kwargs["password"],
        "db_name": str(kwargs["database"]),
    })
    oa_db = Database(oa_settings)
    try:
        oa_db.configure()
    except Exception as exc:  # noqa: BLE001
        raise HospitalClassError(f"OA 库连接失败：{type(exc).__name__}") from exc
    return oa_db


# ---------------------------------------------------------------------------
# 12 种业务操作
# ---------------------------------------------------------------------------

def class_dtl(database: Database, class_id: int, pers_id: int) -> dict[str, Any]:
    """讲座明细。"""
    detail = database.query_one(
        "SELECT c.*, COALESCE(p.pers_id, 0) AS pers_id, COALESCE(p.pers_name, '') AS pers_name, "
        "COALESCE(p.pers_status, -1) AS pers_status "
        "FROM hosp_class c LEFT JOIN hosp_class_pers p "
        "ON c.class_id = p.class_id AND p.pers_id = %s WHERE c.class_id = %s",
        (pers_id, class_id),
    )
    if detail and detail.get("class_att"):
        detail["class_att"] = _parse_att(detail["class_att"])

    pers_rows = database.query_all(
        "SELECT pers_id, pers_name, pers_status FROM hosp_class_pers WHERE class_id = %s",
        (class_id,),
    )
    detail = detail or {}
    detail["pers_list"] = pers_rows
    detail["num_of_appoint"] = sum(1 for row in pers_rows if row["pers_status"] >= 1)
    detail["num_of_sign_in"] = sum(1 for row in pers_rows if row["pers_status"] >= 2)
    return {"res": "讲座明细查询成功", "data": detail}


def class_apply(database: Database, apply_data: dict[str, Any]) -> dict[str, Any]:
    """讲座申请/更新。"""
    data = dict(apply_data)
    class_id = data.pop("class_id", None)
    new_start = data.get("class_start")
    new_end = data.get("class_end")

    if not data.get("appt_deadline", ""):
        data["appt_deadline"] = new_end
    if "class_att" in data and not data["class_att"]:
        data.pop("class_att")
    if data.get("class_att"):
        data["class_att"] = json.dumps(data["class_att"], ensure_ascii=False)
    if "class_status" not in data and not class_id:
        data["class_status"] = 1
    if data.get("applicant") in ADMIN_PERSON_IDS and data.get("class_status") == 1:
        data["class_status"] = 2

    try:
        new_start_dt = datetime.strptime(new_start, "%Y-%m-%d %H:%M:%S")
        new_end_dt = datetime.strptime(new_end, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        raise HospitalClassError('输入的时间格式不正确，应为 "YYYY-MM-DD HH:MM:SS"')
    if new_start_dt >= new_end_dt:
        raise HospitalClassError("新课程的开始时间必须早于结束时间")

    new_date = new_start_dt.date().isoformat()
    addr = data.get("class_addr")
    conflict_sql = (
        "SELECT COUNT(*) > 0 AS has_conflict FROM hosp_class WHERE class_status = 2 "
        "AND DATE(class_start) = %s AND (%s < class_end AND %s > class_start) "
        "AND class_addr = %s"
    )
    conflict_params: list[Any] = [new_date, new_start, new_end, addr]
    if class_id:
        conflict_sql += " AND class_id != %s"
        conflict_params.append(int(class_id))

    conflict = database.query_one(conflict_sql, tuple(conflict_params))
    if conflict and conflict.get("has_conflict"):
        raise HospitalClassError("新课程与已批复课程存在时间存在冲突或讲座地址冲突")

    data["create_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    safe_cols = _safe_columns(data.keys())
    if class_id:
        set_clause = ", ".join(f"{col} = %s" for col in safe_cols)
        params = tuple(data.values()) + (int(class_id),)
        database.execute(f"UPDATE hosp_class SET {set_clause} WHERE class_id = %s", params)
    else:
        cols = ", ".join(safe_cols)
        placeholders = ", ".join(["%s"] * len(data))
        affected = database.execute(
            f"INSERT INTO hosp_class ({cols}) VALUES ({placeholders})", tuple(data.values())
        )
        if affected <= 0:
            raise HospitalClassError("新增讲座申请失败")

    _notify(list(APPROVERS), "有新讲座待审批")
    return {"res": "讲座申请/更新成功"}


def class_apply_list(database: Database, query_type: Any, page_no: Any, page_size: Any) -> dict[str, Any]:
    """待批复讲座清单。"""
    try:
        page_no_i, page_size_i = int(page_no), int(page_size)
        query_type_i = int(query_type)
    except (ValueError, TypeError):
        raise HospitalClassError("分页参数不合法")
    if page_no_i < 1 or page_size_i < 1:
        raise HospitalClassError("分页参数不合法")
    offset = (page_no_i - 1) * page_size_i
    condition = "class_status >= %s" if query_type_i == 2 else "class_status = %s"

    total_row = database.query_one(f"SELECT COUNT(*) AS cnt FROM hosp_class WHERE {condition}", (query_type_i,))
    total = total_row["cnt"] if total_row else 0
    rows = database.query_all(
        f"SELECT * FROM hosp_class WHERE {condition} LIMIT %s OFFSET %s",
        (query_type_i, page_size_i, offset),
    )
    return {"res": "待批复讲座清单查询成功", "data": rows, "total": total}


def class_appr(database: Database, class_id: Any, approver_pers_id: Any,
               approver_name: Any, class_status: Any) -> dict[str, Any]:
    """讲座批复。"""
    class_data = database.query_one("SELECT * FROM hosp_class WHERE class_id = %s", (int(class_id),))
    if not class_data:
        raise HospitalClassError("该讲座不存在")
    approval_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    database.execute(
        "UPDATE hosp_class SET class_status = %s, approver_name = %s, "
        "approver_pers_id = %s, approval_time = %s WHERE class_id = %s",
        (class_status, approver_name, approver_pers_id, approval_time, int(class_id)),
    )
    _notify(
        [{"user_id": class_data.get("applicant"), "user_name": class_data.get("applicant_name")}],
        "讲座已批复",
    )
    return {"res": "讲座批复成功"}


def class_list(database: Database, date_str: Any, period: Any) -> dict[str, Any]:
    """已批复讲座清单。"""
    start_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    end_date = start_date + timedelta(days=int(period))
    rows = database.query_all(
        "SELECT * FROM hosp_class WHERE class_status = 2 AND class_start >= %s AND class_start < %s",
        (start_date, end_date),
    )
    for row in rows:
        if row.get("class_att"):
            row["class_att"] = _parse_att(row["class_att"])
    return {"res": "已批复讲座清单查询成功", "data": rows}


def class_join(database: Database, pers_id: Any, pers_name: Any, pers_status: Any,
               class_id: Any) -> dict[str, Any]:
    """参与/取消讲座。"""
    target = database.query_one("SELECT * FROM hosp_class WHERE class_id = %s", (int(class_id),))
    if not target:
        raise HospitalClassError("该讲座不存在")
    now = datetime.now()
    if target.get("class_end") and target["class_end"] < now:
        raise HospitalClassError("该讲座已结束")
    if target.get("class_start") and target["class_start"] < now:
        raise HospitalClassError("该讲座已经开始")
    deadline = target.get("appt_deadline")
    if str(pers_status) == "1" and deadline and deadline < now:
        raise HospitalClassError("您预约的太晚了, 该讲座已停止预约, 下次请提前预约")

    affected = database.execute(
        "INSERT INTO hosp_class_pers (cp_key, pers_id, pers_name, pers_status, class_id) "
        "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE cp_key = VALUES(cp_key), "
        "pers_id = VALUES(pers_id), pers_name = VALUES(pers_name), "
        "pers_status = VALUES(pers_status), class_id = VALUES(class_id)",
        (f"{class_id}_{pers_id}", pers_id, pers_name, pers_status, class_id),
    )
    if affected <= 0:
        raise HospitalClassError("报名/取消异常")
    return {"res": "报名/取消成功"}


def class_checkin(database: Database, json_data: dict[str, Any]) -> dict[str, Any]:
    """签到（含位置与时间窗口校验）。"""
    cp_key = json_data.get("cp_key")
    class_start = json_data.get("class_start")
    old = database.query_one("SELECT * FROM hosp_class_pers WHERE cp_key = %s", (cp_key,))
    if not old:
        raise HospitalClassError("签到失败，请先报名")
    if old.get("pers_status") == 2:
        raise HospitalClassError("签到失败，你已经签过到了")

    target_time = datetime.strptime(class_start, "%Y-%m-%d %H:%M:%S")
    if not (target_time - timedelta(minutes=10) <= datetime.now() <= target_time + timedelta(minutes=10)):
        raise HospitalClassError("仅允许在讲座开始时间前后10分钟内签到")
    if not _verify_location(json_data.get("lng"), json_data.get("lat")):
        raise HospitalClassError("您不在医院范围内, 无法完成签到")

    database.execute(
        "UPDATE hosp_class_pers SET pers_status = 2, check_in_time = %s WHERE cp_key = %s",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cp_key),
    )
    return {"res": "签到成功"}


def class_comment_questions(database: Database, class_id: Any, pers_id: Any) -> dict[str, Any]:
    """满意度调查问题列表。"""
    cp_key = f"{class_id}_{pers_id}"
    rows = database.query_all(
        "SELECT q.id AS qu_id, q.qu_title, q.qu_note, q.qu_type, q.qu_answer, "
        "q.qu_default_value, q.step_size, q.visibility, r.qu_answer AS answer "
        "FROM hosp_class_rate_questions q "
        "LEFT JOIN hosp_class_rate r ON q.id = r.qu_id AND r.cp_key = %s "
        "WHERE q.visibility = 1",
        (cp_key,),
    )
    for item in rows:
        if item.get("qu_answer"):
            item["qu_answer"] = _parse_att(item["qu_answer"])
        if item.get("answer") and "[" in str(item["answer"]):
            item["answer"] = _parse_att(item["answer"])
        if item.get("qu_type") == 7 and item.get("answer"):
            item["answer"] = int(item["answer"])
    return {"res": "满意度调查问题列表查询成功", "data": rows}


def class_comments(database: Database, class_id: Any, pers_id: Any,
                   answer_list: list[dict[str, Any]]) -> dict[str, Any]:
    """评价。"""
    cp_key = f"{class_id}_{pers_id}"
    old = database.query_one("SELECT * FROM hosp_class_pers WHERE cp_key = %s", (cp_key,))
    if not old or old.get("pers_status") == 0:
        raise HospitalClassError("评价失败，请先报名")
    if old.get("pers_status") == 1:
        raise HospitalClassError("评价失败，请先签过")

    values: list[tuple[Any, ...]] = []
    for item in answer_list:
        answer = item["qu_answer"]
        if answer and isinstance(answer, list):
            answer = json.dumps(answer, ensure_ascii=False)
        values.append((cp_key, item["qu_id"], answer or "", item.get("other_answer", "")))
    database.execute_many(
        "INSERT INTO hosp_class_rate (cp_key, qu_id, qu_answer, other_answer) "
        "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE qu_answer = VALUES(qu_answer), "
        "other_answer = VALUES(other_answer)",
        values,
    )
    database.execute("UPDATE hosp_class_pers SET pers_status = 3 WHERE cp_key = %s", (cp_key,))
    return {"res": "评价成功"}


def class_his(database: Database, pers_id: Any, his_type: Any, page_no: Any,
              page_size: Any, start_d: Any, end_d: Any) -> dict[str, Any]:
    """开讲记录：his_type 1=主讲，2=参与。"""
    condition_sql = ""
    params: list[Any] = []
    if start_d and end_d:
        condition_sql = "AND DATE(class_start) BETWEEN %s AND %s "
        params.extend([start_d, end_d])

    if int(his_type) == 1:
        query = f"SELECT * FROM hosp_class WHERE owner = %s {condition_sql} ORDER BY class_id DESC"
        params.insert(0, pers_id)
    elif int(his_type) == 2:
        query = (
            f"SELECT * FROM hosp_class WHERE class_id IN "
            f"(SELECT class_id FROM hosp_class_pers WHERE pers_id = %s) {condition_sql} ORDER BY class_id DESC"
        )
        params.insert(0, pers_id)
    else:
        raise HospitalClassError(f"查询异常 his_type = {his_type} is illegal")

    rows = database.query_all(query, tuple(params))
    total = len(rows)
    if page_no and page_size:
        start_index = (int(page_no) - 1) * int(page_size)
        rows = rows[start_index:start_index + int(page_size)]
    return {"res": "查询成功", "data": rows, "total": total}


def class_report(database: Database, json_data: dict[str, Any]) -> dict[str, Any]:
    """统计报表：report_type=class 讲座报表 / sign_in 签到报表。"""
    report_type = json_data.get("report_type")
    if report_type == "class":
        start_time = json_data.get("start_time")
        end_time = json_data.get("end_time")
        if not start_time or not end_time:
            raise HospitalClassError("请选择时间范围")
        rows = database.query_all(
            "SELECT * FROM hosp_class WHERE class_start >= %s AND class_start <= %s",
            (start_time, end_time),
        )
        return {"res": "报表导出成功", "data": rows}

    if report_type == "sign_in":
        class_id = json_data.get("class_id")
        if not class_id:
            raise HospitalClassError("请选择讲座")
        target = database.query_one("SELECT * FROM hosp_class WHERE class_id = %s", (class_id,))
        if not target:
            raise HospitalClassError("讲座不存在")

        conditions = ""
        cond_params: list[Any] = []
        for field, column in (
            ("must_attend_dept", "c.dept_name"),
            ("must_attend_title", "a.pro_gen_lvl"),
            ("must_attend_job", "b.work_sub_categ"),
        ):
            values = target.get(field)
            if values:
                placeholders = ", ".join(["%s"] * len(values))
                conditions += f" AND {column} IN ({placeholders}) "
                cond_params.extend(values)

        query = f"""
            SELECT a.pers_id, a.pers_name, MIN(c.dept_id) AS dept_id,
            MIN(c.dept_name) AS dept_name, COALESCE(p.pers_status, 0) AS pers_status,
            CASE
                WHEN p.pers_status IS NULL THEN '未预约'
                WHEN p.pers_status = 0 THEN '未预约'
                WHEN p.pers_status = 1 THEN '已报名未签到'
                WHEN p.pers_status = 2 THEN '已签到未评价'
                WHEN p.pers_status = 3 THEN '已评价'
                ELSE '未知状态'
            END AS status_desc
            FROM oa_test.hr_pers_main a
            LEFT JOIN oa_test.hr_pers_dept b ON a.pers_id = b.pers_id
            LEFT JOIN oa_test.hr_dept c ON b.dept_id = c.dept_id
            LEFT JOIN nsyy_gyl.hosp_class_pers p ON p.pers_id = a.pers_id
            WHERE a.pers_active IN (1, 2) AND p.class_id = %s {conditions}
            GROUP BY a.pers_id, a.pers_name, p.pers_status
        """
        oa_db = _oa_database()
        try:
            rows = oa_db.query_all(query, tuple([class_id] + cond_params))
        finally:
            oa_db.close()
        return {"res": "报表导出成功", "data": rows}

    raise HospitalClassError("报表导出失败，仅支持 讲座报表 class 和 签到报表 sign_in")


def class_help_checkin(database: Database, json_data: dict[str, Any]) -> dict[str, Any]:
    """帮忙签到。"""
    class_id = json_data.get("class_id")
    pers_names = json_data.get("pers_names")
    if not pers_names or not class_id:
        raise HospitalClassError("请输入要帮忙签到的人员名单")

    placeholders = ", ".join(["%s"] * len(pers_names))
    old = database.query_all(
        f"SELECT * FROM hosp_class_pers WHERE class_id = %s AND pers_name IN ({placeholders})",
        tuple([class_id] + list(pers_names)),
    )
    if not old:
        raise HospitalClassError(f"{pers_names} 没有预约当前讲座, 无法签到")
    pending = [row["cp_key"] for row in old if row.get("pers_status", 0) < 2]
    if not pending:
        return {"res": "签到成功"}

    cp_placeholders = ", ".join(["%s"] * len(pending))
    database.execute(
        f"UPDATE hosp_class_pers SET pers_status = 2, check_in_time = %s "
        f"WHERE cp_key IN ({cp_placeholders})",
        tuple([datetime.now().strftime("%Y-%m-%d %H:%M:%S")] + pending),
    )
    return {"res": "签到成功"}


# ---------------------------------------------------------------------------
# type 分发
# ---------------------------------------------------------------------------

_DISPATCH = MappingProxyType({
    "class_apply": lambda db, d: class_apply(db, d),
    "class_apply_list": lambda db, d: class_apply_list(
        db, d.get("query_type"), d.get("page_no"), d.get("page_size")
    ),
    "class_appr": lambda db, d: class_appr(
        db, d.get("class_id"), d.get("approver_pers_id"),
        d.get("approver_name"), d.get("class_status")
    ),
    "class_list": lambda db, d: class_list(db, d.get("date_str"), d.get("period")),
    "class_join": lambda db, d: class_join(
        db, d.get("pers_id"), d.get("pers_name"), d.get("pers_status"), d.get("class_id")
    ),
    "class_checkin": lambda db, d: class_checkin(db, d),
    "class_comment_questions": lambda db, d: class_comment_questions(
        db, d.get("class_id"), d.get("pers_id")
    ),
    "class_comments": lambda db, d: class_comments(
        db, d.get("class_id"), d.get("pers_id"), d.get("answer_list") or []
    ),
    "class_his": lambda db, d: class_his(
        db, d.get("pers_id"), d.get("his_type"), d.get("page_no"),
        d.get("page_size"), d.get("start_d"), d.get("end_d")
    ),
    "class_report": lambda db, d: class_report(db, d),
    "class_help_checkin": lambda db, d: class_help_checkin(db, d),
})


def hosp_class(database: Database, json_data: dict[str, Any]) -> dict[str, Any]:
    """按 type 分发到 12 种操作，返回 ``{res, data?, total?}``。

    ``data`` / ``total`` 是否存在由各操作决定，路由层据此构造旧契约响应。
    """
    data = dict(json_data)
    func_type = data.pop("type", None)
    if func_type == "class_dtl":
        return class_dtl(database, int(data["class_id"]), int(data["pers_id"]))
    handler = _DISPATCH.get(func_type)
    if handler is None:
        raise HospitalClassError("type is illegal")
    return handler(database, data)
