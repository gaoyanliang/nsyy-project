"""pre_hospital_system（院前急救）业务逻辑。

对应旧 ``gylmodules/pre_hospital_system/phs_server.py``。迁移要点：
- 老 ``DbUtil`` → 全局 ``Database``，写操作失败抛错，不再静默返回 -1；
- 所有 SQL 从 f-string 拼接改为 ``%s`` 参数化（含 LIKE、SET 列名经正则校验）；
- 硬编码人员/车牌名单外置到 :mod:`.config`，均为不可变常量，统计 dict 每次请求重建；
- 9 条路由的业务语义与老实现逐项对齐，包括登记操作人限制、病历字段派生、
  急救表单 upsert 与统计口径。

同步 I/O 规范：Database 是同步依赖，本模块全部为同步函数，由 FastAPI
把路由放进线程池执行；不在 async 路由里直接调这些函数。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ...core.db import Database, DatabaseError
from ...core.logging import get_logger
from .config import (
    CAR_NO_LIST,
    DISPATCH_NAMES,
    DOCTOR_NAMES,
    DRIVER_NAMES,
    NURSE_NAMES,
    REGISTRATION_OPERATORS,
)

logger = get_logger("gylapi.pre_hospital_system")

# 列名来自请求 body 并拼进 INSERT / UPDATE，必须校验格式，否则可注入。
_SAFE_COLUMN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class PreHospitalError(Exception):
    """业务错误：携带旧契约的失败文案。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _safe_columns(keys: Any) -> tuple[str, ...]:
    cols = tuple(str(key) for key in keys)
    for col in cols:
        if not _SAFE_COLUMN.fullmatch(col):
            raise PreHospitalError(f"非法字段名: {col}")
    return cols


def _require(payload: dict[str, Any], *names: str) -> None:
    """模拟老 validate_params：缺参抛 KeyError，文案逐字对齐。"""
    missing = [name for name in names if name not in payload]
    if missing:
        raise KeyError(f"Missing params: {', '.join(missing)}")


# ---------------------------------------------------------------------------
# 登记 / 更新
# ---------------------------------------------------------------------------

def patient_registration(db: Database, json_data: dict[str, Any]) -> None:
    """登记急救患者信息（旧 patient_registration）。"""
    data = dict(json_data)
    operater = data.pop("operater", "")
    data.pop("operater_id", "")  # 老实现 pop 后未使用，不外泄到 DB
    if not operater or operater not in REGISTRATION_OPERATORS:
        logger.info("phs_registration_rejected operater=%s params=%s", operater, data)
        raise PreHospitalError("操作用户不存在! 急救登记仅允许调度人员操作")

    # 空串 / NaN 时间字段直接丢弃，避免写库时被严格模式拒绝。
    for field in ("laidiansj", "paichesj"):
        if field in data and (not data[field] or "NaN" in str(data[field])):
            data.pop(field)

    data["create_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cols = _safe_columns(data.keys())
    sql = (
        f"INSERT INTO nsyy_gyl.phs_patient_registration ({', '.join(cols)}) "
        f"VALUES ({', '.join(['%s'] * len(cols))})"
    )
    try:
        affected = db.execute(sql, tuple(data[col] for col in cols))
    except DatabaseError as exc:
        logger.error("phs_registration_failed reason=%s sql=%s", type(exc).__name__, sql)
        raise PreHospitalError(f"急诊患者登记失败: {exc}") from exc
    if affected <= 0:
        raise PreHospitalError("急诊患者登记失败")


def delete_patient_registration(db: Database, register_id: Any) -> None:
    """撤销登记：status 置 0（旧 delete_patient_registration）。"""
    db.execute(
        "UPDATE nsyy_gyl.phs_patient_registration SET status = %s WHERE register_id = %s",
        (0, register_id),
    )


def update_patient_info(db: Database, json_data: dict[str, Any], register_id: Any) -> None:
    """更新急救患者信息（旧 update_patient_info）。"""
    data = dict(json_data)
    for field in (
        "laidiansj", "paichesj", "liyuansj", "hushishangchesj", "daoyuansj",
        "create_at", "update_at", "zk_time", "xindianjianhu", "enter_hospital",
    ):
        if field in data and not data[field]:
            data.pop(field)

    cols = _safe_columns(data.keys())
    set_clause = ", ".join(f"{col} = %s" for col in cols)
    sql = f"UPDATE nsyy_gyl.phs_patient_registration SET {set_clause} WHERE register_id = %s"
    db.execute(sql, tuple(data[col] for col in cols) + (register_id,))


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def query_patient_info(db: Database, register_id: Any, record_id: Any = None) -> list[dict[str, Any]]:
    """查询患者登记信息或某份病历详情（旧 query_patient_info）。"""
    rid = int(register_id)  # 老实现显式 int()，非法值由上层转 code=50000
    if record_id:
        return db.query_all(
            "SELECT * FROM nsyy_gyl.phs_record_data WHERE register_id = %s AND record_id = %s",
            (rid, int(record_id)),
        )
    return db.query_all(
        "SELECT * FROM nsyy_gyl.phs_patient_registration WHERE register_id = %s",
        (rid,),
    )


def _statistical_data(data: list[dict[str, Any]]) -> dict[str, Any]:
    """按老 query_patient_list 的口径汇总，键顺序与旧响应一致。"""
    counts = dict.fromkeys(
        (
            "心电监护", "已做心电图", "未做心电图", "当地已做心电图",
            "气管插管-带入", "气管插管-成功", "气管插管-失败",
            "静脉通道-带入", "静脉通道-成功", "静脉通道-失败",
            "胸痛中心", "卒中中心", "创伤中心",
        ), 0,
    )
    doctor_count = dict.fromkeys(DOCTOR_NAMES, 0)
    nurse_count = dict.fromkeys(NURSE_NAMES, 0)
    driver_count = dict.fromkeys(DRIVER_NAMES, 0)
    diaodu_count = dict.fromkeys(DISPATCH_NAMES, 0)

    for item in data:
        if item.get("xindianjianhu") == 1:
            counts["心电监护"] += 1
        if item.get("xindiantuz") == "已做":
            counts["已做心电图"] += 1
        if item.get("xindiantuz") == "未做":
            counts["未做心电图"] += 1
        if item.get("xindiantuz") == "当地已做":
            counts["当地已做心电图"] += 1
        if item.get("qiguanchaguan") == "带入":
            counts["气管插管-带入"] += 1
        if item.get("qiguanchaguan") == "成功":
            counts["气管插管-成功"] += 1
        if item.get("qiguanchaguan") == "失败":
            counts["气管插管-失败"] += 1
        if item.get("jingmaitd") == "带入":
            counts["静脉通道-带入"] += 1
        if item.get("jingmaitd") == "成功":
            counts["静脉通道-成功"] += 1
        if item.get("jingmaitd") == "失败":
            counts["静脉通道-失败"] += 1

        sandazx = item.get("sandazx") or ""
        if "胸痛" in sandazx:
            counts["胸痛中心"] += 1
        if "卒中" in sandazx:
            counts["卒中中心"] += 1
        if "创伤" in sandazx:
            counts["创伤中心"] += 1

        for field, target in (
            ("yisheng", doctor_count), ("hushi", nurse_count),
            ("siji", driver_count), ("dispatch_personnel", diaodu_count),
        ):
            raw = item.get(field)
            if raw:
                for name in str(raw).replace(" ", "").split(","):
                    if name in target:
                        target[name] += 1

    return {
        "心电监护": counts["心电监护"],
        "已做心电图": counts["已做心电图"],
        "未做心电图": counts["未做心电图"],
        "当地已做心电图": counts["当地已做心电图"],
        "气管插管-带入": counts["气管插管-带入"],
        "气管插管-成功": counts["气管插管-成功"],
        "气管插管-失败": counts["气管插管-失败"],
        "静脉通道-带入": counts["静脉通道-带入"],
        "静脉通道-成功": counts["静脉通道-成功"],
        "静脉通道-失败": counts["静脉通道-失败"],
        "静脉通道-建立": counts["静脉通道-失败"] + counts["静脉通道-带入"] + counts["静脉通道-成功"],
        "胸痛中心": counts["胸痛中心"],
        "卒中中心": counts["卒中中心"],
        "创伤中心": counts["创伤中心"],
        "医生工作量": doctor_count,
        "护士工作量": nurse_count,
        "司机工作量": driver_count,
        "调度人员工作量": diaodu_count,
    }


def query_patient_list(
    db: Database,
    key: Any,
    start_date: Any,
    end_date: Any,
    page_number: Any = None,
    page_size: Any = None,
) -> dict[str, Any]:
    """查询急救患者列表 + 统计（旧 query_patient_list）。"""
    conditions = ["a.create_at BETWEEN %s AND %s"]
    params: list[Any] = [start_date, end_date]
    if key:
        conditions.append("(a.patient_name LIKE %s OR a.yisheng LIKE %s OR a.hushi LIKE %s)")
        like = f"%{key}%"
        params.extend((like, like, like))

    sql = f"""
        SELECT a.*,
               CASE WHEN b.register_id IS NULL THEN 0 ELSE 1 END AS bingli1,
               CASE WHEN c.register_id IS NULL THEN 0 ELSE 1 END AS bingli2
        FROM nsyy_gyl.phs_patient_registration a
        LEFT JOIN (SELECT DISTINCT register_id FROM nsyy_gyl.phs_record_data WHERE record_id = 1) b
               ON a.register_id = b.register_id
        LEFT JOIN (SELECT DISTINCT register_id FROM nsyy_gyl.phs_record_data WHERE record_id = 2) c
               ON a.register_id = c.register_id
        WHERE {' AND '.join(conditions)} AND a.status = 1
        ORDER BY a.create_at DESC
    """
    data = db.query_all(sql, tuple(params))

    # 出诊类型=治愈 / 未入院：不强制补写病历标记（与旧逻辑一致）。
    for item in data:
        if item.get("bingli1") == 0 and (
            item.get("chuzhen_type", 0) == 4 or item.get("enter_hospital") == 2
        ):
            item["bingli1"] = 2
        if item.get("bingli2") == 0 and (
            item.get("chuzhen_type", 0) == 4 or item.get("enter_hospital") in (0, 2)
        ):
            item["bingli2"] = 2

    # 老实现对全量数据做统计，分页只影响 list 字段。
    total = len(data)
    statistical_data = _statistical_data(data)
    if page_number and page_size:
        start_index = (int(page_number) - 1) * int(page_size)
        data = data[start_index:start_index + int(page_size)]

    return {"list": data, "total": total, "statistical_data": statistical_data}


def query_record_list(db: Database) -> list[dict[str, Any]]:
    """查询急救表单模板列表（旧 query_record_list）。"""
    return db.query_all("SELECT * FROM nsyy_gyl.phs_record")


def query_patient_record_list(db: Database, register_id: Any) -> list[dict[str, Any]]:
    """查询某患者已创建的表单（旧 query_patient_record_list）。"""
    return db.query_all(
        "SELECT DISTINCT r.id, r.record_name, r.record_type "
        "FROM nsyy_gyl.phs_record r "
        "JOIN nsyy_gyl.phs_record_data rd ON r.id = rd.record_id "
        "WHERE rd.register_id = %s",
        (register_id,),
    )


# ---------------------------------------------------------------------------
# 急救表单写入
# ---------------------------------------------------------------------------

def create_patient_record(
    db: Database,
    register_id: Any,
    record_id: Any,
    record_data: list[dict[str, Any]],
) -> None:
    """创建/更新患者急救表单（旧 create_patient_record）。"""
    rid = int(register_id)
    rec_id = int(record_id)
    register_record = db.query_one(
        "SELECT * FROM nsyy_gyl.phs_patient_registration WHERE register_id = %s",
        (rid,),
    )
    if not register_record:
        raise PreHospitalError("未找到该患者的登记信息")

    updates: list[tuple[str, Any]] = []
    values: list[tuple[Any, ...]] = []

    for item in record_data:
        field = item.get("field_name")
        value = item.get("field_value")

        if field in ("patient_name", "patient_sex", "patient_age") and value:
            updates.append((field, value))

        if rec_id == 2 and field in (
            "temperature", "anjiahuansuan", "pulse", "respiration", "blood_pressure",
        ) and value:
            updates.append((field, value))

        if rec_id == 2 and field == "treatments" and value:
            xindiantu = "未做"
            if "心电图-当地已做" in value:
                xindiantu = "当地已做"
            elif "心电图" in value:
                xindiantu = "已做"
            updates.append(("xindiantu", xindiantu))
            if "颈椎固定" in value:
                updates.append(("jingzhui", 1))
            if "骨盆带固定" in value:
                updates.append(("gupendai", 1))
            if "心电监护" in value:
                updates.append(("xindianjianhu", 1))
            last_part = [part.strip() for part in value.split(",")][-1]
            if last_part.replace(".", "", 1).isdigit():
                updates.append(("xuetang", last_part))

        if rec_id == 2 and field == "condition" and value:
            condition_mapping = {"III级": 3, "IV级": 4, "II级": 2, "I级": 1}
            updates.append(("bingqing_level", condition_mapping.get(value, 0)))

        if rec_id == 2 and field == "venous_treatment" and value:
            results = ""
            for part in value.split(","):
                if "外周静脉留置针-" in part:
                    results += part.partition("-")[2]
                if "中心静脉导管" in part or "PICC" in part:
                    results += "带入"
                if "头皮针" in part:
                    results += "头皮针"
            if ("中心静脉导管" in value or "PICC" in value) and "带入" not in results:
                results += "带入"
            updates.append(("jingmaitd", results))

        if rec_id == 2 and field == "oxygen_method" and value:
            results = ""
            for part in value.split(","):
                if "气管插管-" in part:
                    results += part.partition("-")[2]
            updates.append(("qiguanchaguan", results))

        if rec_id == 2 and field == "major_centers" and value:
            updates.append(("sandazx", value))

        time_field = (rec_id == 2 and field == "time") or (rec_id == 1 and field == "return_time")

        if rec_id in (1, 2) and field == "preliminary_diagnosis" and value:
            # 初步诊断以第一次写入为准：同步回写两张表单的记录行（顺序与老实现一致）。
            db.execute(
                "UPDATE nsyy_gyl.phs_record_data SET field_value = %s "
                "WHERE register_id = %s AND record_id IN (1, 2) "
                "AND field_name = 'preliminary_diagnosis'",
                (value, rid),
            )
            updates.append(("chubuzd", value))

        if time_field and value:
            db.execute(
                "UPDATE nsyy_gyl.phs_record_data SET field_value = %s "
                "WHERE register_id = %s AND record_id = 1 AND field_name = 'return_time'",
                (value, rid),
            )
            db.execute(
                "UPDATE nsyy_gyl.phs_record_data SET field_value = %s "
                "WHERE register_id = %s AND record_id = 2 AND field_name = 'time'",
                (value, rid),
            )
            updates.append(("daoyuansj", value))

        if register_record.get("daoyuansj") and time_field and not value:
            # 老实现在此处就地改 item，随后写入 values；保持该语义。
            value = register_record["daoyuansj"].strftime("%Y-%m-%d %H:%M:%S")

        values.append((rid, rec_id, field, value, item.get("field_type")))

    if updates:
        cols = _safe_columns(col for col, _ in updates)
        set_clause = ", ".join(f"{col} = %s" for col in cols)
        db.execute(
            f"UPDATE nsyy_gyl.phs_patient_registration SET {set_clause} WHERE register_id = %s",
            tuple(value for _, value in updates) + (rid,),
        )

    if values:
        insert_sql = (
            "INSERT INTO nsyy_gyl.phs_record_data "
            "(register_id, record_id, field_name, field_value, field_type) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE field_value = VALUES(field_value), field_type = VALUES(field_type)"
        )
        try:
            db.execute_many(insert_sql, values)
        except DatabaseError as exc:
            logger.error("phs_record_data_failed reason=%s sql=%s", type(exc).__name__, insert_sql)
            raise PreHospitalError("急救表单入库失败!") from exc


def car_no_list() -> tuple[str, ...]:
    """急救车牌列表（旧 phs_config.car_no_list）。"""
    return CAR_NO_LIST
