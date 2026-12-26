"""康复排班持久化层：全部 SQL 走参数化，唯一的 DB 入口是 core.db.Database。

设计口径（用户确认）：
- 不设批次表与 batch_id：名单导入是一次性维护动作，后续在页面上直接改人员/排班。
- rehab_calendar 只存例外日（节假日、补班），普通工作日/周末由 weekday() 推导。
- 历史回填按「日期区间」重建：先删区间内生成行再插入，天然幂等；
  人工维护行 source=manual 不受影响。全部写操作在 Database.transaction() 内完成。
"""

from __future__ import annotations

import json
import re
from types import MappingProxyType
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from ....core.db import Database
from .. import config as cfg
from ..master import schema as form_schema
from .service import (
    CompCredit,
    RehabError,
    ScheduleRow,
    credit_window,
    make_manual_credit,
    manual_credit_key,
    parse_annual_leave_days,
    parse_date,
    plan_credit_consumption,
    validate_slot,
    validate_slot_type,
)

_SCHEDULE_COLUMNS = (
    "cal_date, slot, dept_code, staff_id, role, slot_type, season, "
    "time_range, holiday_name, credit_key, source"
)
_CREDIT_COLUMNS = (
    "credit_key, staff_id, dept_code, role, source_date, source_type, "
    "earned_half_days, remaining_half_days, valid_from, valid_until"
)
_LOG_COLUMNS = (
    "op_time, operator, action, target_type, target_key, summary, before_value, after_value"
)
# 周视图人员纵列所需字段（compact 模式剔除入职/离职/年假额度等编辑页字段）
_WEEK_STAFF_FIELDS = frozenset({
    "staff_id", "dept_code", "dept_name", "staff_name", "his_account", "role",
    "primary_staff_id", "roles", "staff_ids",
})
# 周视图排班格所需字段（compact 模式剔除 role/time_range/holiday_name/credit_key）
_WEEK_ROW_COLUMNS = "r.cal_date, r.slot, r.staff_id, r.slot_type, r.source"

# 审计日志的中文动作名；前端只做兜底映射，统一由后端给出避免两处口径漂移。
_LOG_ACTION_LABELS = MappingProxyType({
    cfg.LOG_SCHEDULE_UPSERT: "排班修改",
    cfg.LOG_SCHEDULE_DELETE: "排班删除",
    cfg.LOG_SCHEDULE_COPY: "排班复制",
    cfg.LOG_STAFF_IMPORT: "人员导入",
    cfg.LOG_STAFF_UPDATE: "人员修改",
    cfg.LOG_STAFF_DELETE: "人员删除",
    cfg.LOG_BACKFILL: "区间回填",
    cfg.LOG_ADMIN_ADD: "新增管理员",
    cfg.LOG_ADMIN_DELETE: "删除管理员",
    form_schema.LOG_TEMPLATE_SAVE: "新建文书模板",
    form_schema.LOG_TEMPLATE_UPDATE: "修改文书模板",
    form_schema.LOG_TEMPLATE_PUBLISH: "发布文书模板",
    form_schema.LOG_TEMPLATE_DEPRECATE: "停用文书模板",
    form_schema.LOG_TEMPLATE_DELETE: "删除文书模板",
    form_schema.LOG_TEMPLATE_RESTORE: "恢复文书模板",
    form_schema.LOG_RECORD_SAVE: "保存文书记录",
    form_schema.LOG_RECORD_SUBMIT: "提交文书记录",
    form_schema.LOG_RECORD_SIGN: "签署文书记录",
    form_schema.LOG_LOG_IMPORT: "导入历史文书",
    form_schema.LOG_LOG_STRUCTURE: "调整文书结构",
    form_schema.LOG_SESSION_CREATE: "新建填单会话",
    form_schema.LOG_PRESET_PREF_SAVE: "保存预设偏好",
})

# target_key → 业务名字。模板：{sheet_code}#v{version}；记录：record#{id}r{revision}。
_LOG_SHEET_TARGET = re.compile(r"^(.+)#v(\d+)$")
_LOG_RECORD_TARGET = re.compile(r"^record#(\d+)(?:r(\d+))?$")


class RehabStore:
    """只持有 Database 引用，不缓存任何业务数据。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    # ---- 读 ----

    def list_staff(
        self,
        dept_code: str | None = None,
        role: str | None = None,
        name: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if dept_code:
            where.append("dept_code = %s")
            params.append(dept_code)
        if role:
            where.append("role = %s")
            params.append(role)
        if name and str(name).strip():
            where.append("staff_name LIKE %s")
            params.append(f"%{str(name).strip()}%")
        clause = " WHERE " + " AND ".join(where) if where else ""
        params.append(max(1, min(int(limit), 2000)))
        return self._db.query_all(
            "SELECT staff_id, dept_code, dept_name, staff_name, his_account, role, hire_date, "
            "leave_date, annual_leave_days, source FROM rehab_staff" + clause +
            " ORDER BY dept_code, his_account, staff_id LIMIT %s",
            tuple(params),
        )

    def get_staff(self, staff_id: int) -> dict[str, Any] | None:
        return self._db.query_one(
            "SELECT staff_id, dept_code, dept_name, staff_name, his_account, role, hire_date, "
            "leave_date, annual_leave_days FROM rehab_staff WHERE staff_id = %s",
            (int(staff_id),),
        )

    def list_calendar(self, start_date: Any, end_date: Any) -> list[dict[str, Any]]:
        """返回区间内的例外日（节假日、补班）；普通日不入库。"""
        return self._db.query_all(
            "SELECT cal_date, day_type, holiday_name FROM rehab_calendar "
            "WHERE cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (parse_date(start_date, "start_date").isoformat(), parse_date(end_date, "end_date").isoformat()),
        )

    def list_schedule(
        self,
        start_date: Any,
        end_date: Any,
        *,
        dept_code: str | None = None,
        role: str | None = None,
        staff_id: int | None = None,
        slot_type: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        where = ["r.cal_date BETWEEN %s AND %s"]
        params: list[Any] = [
            parse_date(start_date, "start_date").isoformat(),
            parse_date(end_date, "end_date").isoformat(),
        ]
        if dept_code:
            where.append("r.dept_code = %s")
            params.append(dept_code)
        if role:
            where.append("r.role = %s")
            params.append(role)
        if staff_id is not None:
            where.append("r.staff_id = %s")
            params.append(int(staff_id))
        if slot_type:
            where.append("r.slot_type = %s")
            params.append(slot_type)
        params.append(max(1, min(int(limit), 20000)))
        return self._db.query_all(
            "SELECT r.cal_date, r.slot, r.dept_code, r.staff_id, "
            "COALESCE(s.staff_name, '') AS staff_name, COALESCE(s.his_account, '') AS his_account, "
            "r.role, r.slot_type, r.season, r.time_range, r.holiday_name, "
            "r.credit_key, r.source FROM rehab_schedule r "
            "LEFT JOIN rehab_staff s ON s.staff_id = r.staff_id "
            "WHERE " + " AND ".join(where) + " ORDER BY r.cal_date, r.slot, r.dept_code, r.staff_id LIMIT %s",
            tuple(params),
        )

    def duty_staff(
        self, cal_date: Any, slot: str, *, role: str | None = None,
        dept_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """某一日某一时段当班人员：排班 slot_type in (admin, duty)（调休/年假不算当班）。

        治疗师按排班过滤；**评估师不排班**（排班表无 assessor 行），按在册评估师返回，
        保证「分配评估师」可选到人。返回带岗位身份（role）与班次类型（slot_type）。
        """
        date_text = parse_date(cal_date, "cal_date").isoformat()
        slot_code = str(slot or "").strip().upper()
        if slot_code not in cfg.SLOTS:
            raise ValueError("时段只能是 AM 或 PM")
        if str(role or "") == cfg.ROLE_ASSESSOR:
            where = ["s.role = %s"]
            params: list[Any] = [cfg.ROLE_ASSESSOR]
            if dept_code:
                where.append("s.dept_code = %s")
                params.append(str(dept_code))
            return self._db.query_all(
                "SELECT s.staff_id, s.staff_name, s.role, s.dept_code, s.dept_name, "
                "'assessor' AS slot_type, '' AS time_range FROM rehab_staff s "
                "WHERE " + " AND ".join(where) + " ORDER BY s.dept_code, s.staff_name",
                tuple(params),
            )
        where = [
            "r.cal_date = %s", "r.slot = %s",
            "r.slot_type IN ('" + cfg.SLOT_TYPE_ADMIN + "','" + cfg.SLOT_TYPE_DUTY + "')",
        ]
        params = [date_text, slot_code]
        if role:
            where.append("s.role = %s")
            params.append(str(role))
        if dept_code:
            where.append("r.dept_code = %s")
            params.append(str(dept_code))
        return self._db.query_all(
            "SELECT r.staff_id, s.staff_name, s.role, s.dept_code, s.dept_name, "
            "r.slot_type, r.time_range FROM rehab_schedule r "
            "JOIN rehab_staff s ON s.staff_id = r.staff_id "
            "WHERE " + " AND ".join(where) + " ORDER BY s.dept_code, s.staff_name",
            tuple(params),
        )

    def week_board(
        self,
        start_date: Any,
        end_date: Any,
        *,
        dept_code: str | None = None,
        role: str | None = None,
        name: str | None = None,
        staff_limit: int = 300,
        compact: bool = False,
    ) -> dict[str, Any]:
        """按周返回「人员纵列 × 7 天 × AM/PM 横列」所需的三份原始数据。"""
        # 同人合并显示：同科室同姓名多条档案（兼岗）合并为**一行**，roles 列多个身份，
        # 岗位过滤按「任一身份命中」判断；排班只落在主档案（staff_id 最小）上。
        raw_staff = self.list_staff(dept_code=dept_code, name=name, limit=staff_limit)
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in raw_staff:
            pkey = f"{row.get('dept_code') or ''}|{row.get('staff_name') or ''}"
            groups.setdefault(pkey, []).append(row)
        staff_rows: list[dict[str, Any]] = []
        role_need = str(role or "").strip()
        for pkey, members in groups.items():
            members.sort(key=lambda r: int(r["staff_id"]))
            roles = [str(m.get("role") or "") for m in members]
            if role_need and role_need not in roles:
                continue
            main = members[0]
            merged = dict(main)
            merged["primary_staff_id"] = int(main["staff_id"])
            merged["roles"] = roles
            merged["staff_ids"] = [int(m["staff_id"]) for m in members]
            if compact:
                merged = {k: v for k, v in merged.items() if k in _WEEK_STAFF_FIELDS}
            staff_rows.append(merged)
        staff_ids = tuple(
            sid for row in staff_rows for sid in row.get("staff_ids") or [int(row["staff_id"])]
        )
        start = parse_date(start_date, "start_date")
        end = parse_date(end_date, "end_date")
        days: list[str] = []
        current = start
        while current <= end:
            days.append(current.isoformat())
            current += timedelta(days=1)
        # 区间内的例外日（节假日/补班）用于前端在表头标记，权威源是 rehab_calendar。
        exceptions = self.list_calendar(start, end)
        if not staff_ids:
            return {"staff": staff_rows, "days": days, "slots": list(cfg.SLOTS),
                    "rows": [], "exceptions": exceptions}
        collected: list[dict[str, Any]] = []
        for offset in range(0, len(staff_ids), 500):
            chunk = staff_ids[offset:offset + 500]
            placeholders = ", ".join(["%s"] * len(chunk))
            cols = _WEEK_ROW_COLUMNS if compact else (
                "r.cal_date, r.slot, r.staff_id, r.role, r.slot_type, "
                "r.time_range, r.holiday_name, r.credit_key, r.source"
            )
            collected.extend(self._db.query_all(
                f"SELECT {cols} FROM rehab_schedule r WHERE r.cal_date BETWEEN %s AND %s "
                f"AND r.staff_id IN ({placeholders}) ORDER BY r.staff_id, r.cal_date, r.slot",
                (start.isoformat(), end.isoformat(), *chunk),
            ))
        return {"staff": staff_rows, "days": days, "slots": list(cfg.SLOTS),
                "rows": collected, "exceptions": exceptions}

    def list_credits(self, staff_id: int | None = None, limit: int = 2000,
                     summary: bool = False) -> list[dict[str, Any]]:
        """调休台账；附 source_date 对应的节假日名（来源值班日），仅节假日来源有值。

        节假日名的权威源是 rehab_calendar，查询时关联补齐，不冗余存储、无需回填。
        summary=True 时按人聚合，供排班首屏统计与值班调休表使用（明细按需再查）。
        """
        if summary:
            where = ""
            agg_params: list[Any] = []
            if staff_id is not None:
                where = " WHERE c.staff_id = %s"
                agg_params.append(int(staff_id))
            agg_params.append(max(1, min(int(limit), 20000)))
            return self._db.query_all(
                "SELECT c.staff_id, c.dept_code, c.role, "
                "COALESCE(s.dept_name, '') AS dept_name, "
                "SUM(c.earned_half_days) AS earned_half_days, "
                "SUM(c.remaining_half_days) AS remaining_half_days, "
                "SUM(c.earned_half_days - c.remaining_half_days) AS used_half_days, "
                "SUM(CASE WHEN c.remaining_half_days > 0 THEN 1 ELSE 0 END) AS remaining_rows "
                "FROM rehab_comp_credit c "
                "LEFT JOIN rehab_staff s ON s.staff_id = c.staff_id"
                + where + " GROUP BY c.staff_id, c.dept_code, c.role, s.dept_name "
                "ORDER BY c.staff_id LIMIT %s",
                tuple(agg_params),
            )
        params: list[Any] = [cfg.DAY_HOLIDAY]
        where = ""
        if staff_id is not None:
            where = " WHERE c.staff_id = %s"
            params.append(int(staff_id))
        params.append(max(1, min(int(limit), 20000)))
        return self._db.query_all(
            "SELECT c.credit_key, c.staff_id, c.dept_code, c.role, c.source_date, c.source_type, "
            "c.earned_half_days, c.remaining_half_days, c.valid_from, c.valid_until, "
            "COALESCE(cal.holiday_name, '') AS holiday_name "
            "FROM rehab_comp_credit c "
            "LEFT JOIN rehab_calendar cal ON cal.cal_date = c.source_date AND cal.day_type = %s"
            + where + " ORDER BY c.staff_id, c.source_date LIMIT %s",
            tuple(params),
        )

    def list_change_logs(
        self,
        *,
        start_date: Any = None,
        end_date: Any = None,
        action: str | None = None,
        operator: str | None = None,
        keyword: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """按时间倒序查询数据修改记录；before/after 原样返回 JSON 文本供前端展开。"""
        where: list[str] = []
        params: list[Any] = []
        if start_date not in (None, ""):
            where.append("op_time >= %s")
            params.append(f"{parse_date(start_date, 'start_date').isoformat()} 00:00:00")
        if end_date not in (None, ""):
            where.append("op_time <= %s")
            params.append(f"{parse_date(end_date, 'end_date').isoformat()} 23:59:59")
        if action:
            where.append("action = %s")
            params.append(str(action))
        if operator:
            where.append("operator = %s")
            params.append(str(operator))
        if keyword and str(keyword).strip():
            where.append("(summary LIKE %s OR target_key LIKE %s)")
            like = f"%{str(keyword).strip()}%"
            params.extend([like, like])
        clause = " WHERE " + " AND ".join(where) if where else ""
        params.append(max(1, min(int(limit), 1000)))
        rows = self._db.query_all(
            "SELECT log_id, op_time, operator, action, target_type, target_key, summary, "
            "before_value, after_value FROM rehab_change_log" + clause +
            " ORDER BY log_id DESC LIMIT %s",
            tuple(params),
        )
        return self._decorate_change_logs(rows)

    def _decorate_change_logs(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """给审计行补中文动作名与对象文书名；原 target_key 保留供前端 tooltip/排查。

        两次批量回查（模板表 / 记录表），不为每条日志单独查库；查不到名字时
        回退展示原始 target_key，不伪造数据。查询失败按统一口径直接抛出。
        """
        if not rows:
            return rows
        sheet_codes: dict[str, str] = {}
        record_ids: dict[str, str] = {}
        for row in rows:
            action = str(row.get("action") or "")
            row["action_label"] = _LOG_ACTION_LABELS.get(action, action)
            row["target_label"] = ""
            key = str(row.get("target_key") or "")
            m = _LOG_SHEET_TARGET.match(key)
            if m:
                sheet_codes[m.group(1)] = ""
            m = _LOG_RECORD_TARGET.match(key)
            if m:
                record_ids[m.group(1)] = ""
        if sheet_codes:
            marks = ", ".join(["%s"] * len(sheet_codes))
            for item in self._db.query_all(
                "SELECT sheet_code, name FROM rehab_form_template "
                "WHERE sheet_code IN (" + marks + ")",
                tuple(sheet_codes),
            ):
                code = str(item.get("sheet_code") or "")
                if code in sheet_codes and item.get("name"):
                    sheet_codes[code] = str(item["name"])
        if record_ids:
            marks = ", ".join(["%s"] * len(record_ids))
            for item in self._db.query_all(
                "SELECT r.record_id, t.name AS name FROM rehab_form_record r "
                "LEFT JOIN rehab_form_template t ON t.template_id = r.template_id "
                "WHERE r.record_id IN (" + marks + ")",
                tuple(record_ids),
            ):
                rid = str(item.get("record_id") or "")
                if rid in record_ids and item.get("name"):
                    record_ids[rid] = str(item["name"])
        for row in rows:
            key = str(row.get("target_key") or "")
            m = _LOG_SHEET_TARGET.match(key)
            if m:
                name = sheet_codes.get(m.group(1)) or ""
                row["target_label"] = name + " · v" + m.group(2) if name else key
                continue
            m = _LOG_RECORD_TARGET.match(key)
            if m:
                name = record_ids.get(m.group(1)) or ""
                row["target_label"] = name + " · 记录 #" + m.group(1) if name else key
        return rows

    def list_admins(self) -> list[dict[str, Any]]:
        """管理员名单；超级管理员排前面。"""
        return self._db.query_all(
            "SELECT admin_id, admin_name, his_account, is_super, created_by, created_at "
            "FROM rehab_admin ORDER BY is_super DESC, admin_id",
            (),
        )

    @staticmethod
    def _is_special_admin(name: Any) -> bool:
        """admin 是 OA 通用账号，不入库但直接放行全部权限。"""
        return str(name or "").strip().lower() == cfg.SPECIAL_ADMIN

    def _is_admin_by_fields(
        self,
        name: Any,
        *,
        his_account: Any = "",
        oa_username: Any = "",
        emp_nub: Any = "",
        super_only: bool = False,
    ) -> bool:
        """按姓名/HIS账号/OA账号/工号任一匹配管理员；空值不参与匹配。

        OA 嵌入后登录人姓名可能不在 rehab_admin.admin_name 中，改用
        usernameHis(his_no)/username(登录账号)/emp_nub 任一命中即放行。
        单参数（仅传 name）时退化为原来的姓名匹配，老客户端行为不变。
        """
        if self._is_special_admin(name):
            return True
        # 每个字段独立判空，空串不进 SQL；同一字段多处命中用 OR。
        conditions: list[str] = []
        params: list[str] = []
        for column, value in (
            ("admin_name", name),
            ("his_account", his_account),
            ("oa_username", oa_username),
            ("emp_nub", emp_nub),
        ):
            v = str(value or "").strip()
            if not v:
                continue
            conditions.append(f"{column} = %s")
            params.append(v)
        if not conditions:
            return False
        where = " OR ".join(conditions)
        if super_only:
            where = f"({where}) AND is_super = 1"
        return self._db.query_one(
            f"SELECT admin_id FROM rehab_admin WHERE {where} LIMIT 1", tuple(params)
        ) is not None

    def is_admin(
        self,
        name: Any,
        *,
        his_account: Any = "",
        oa_username: Any = "",
        emp_nub: Any = "",
    ) -> bool:
        """operator 是否为管理员：所有写权限的大门。"""
        return self._is_admin_by_fields(
            name, his_account=his_account, oa_username=oa_username, emp_nub=emp_nub
        )

    def is_super_admin(
        self,
        name: Any,
        *,
        his_account: Any = "",
        oa_username: Any = "",
        emp_nub: Any = "",
    ) -> bool:
        """是否超级管理员：三位种子与特殊账号 admin 可新增/删除管理员。"""
        return self._is_admin_by_fields(
            name,
            his_account=his_account,
            oa_username=oa_username,
            emp_nub=emp_nub,
            super_only=True,
        )

    # ---- 写 ----

    def import_staff(self, rows: Iterable[Mapping[str, Any]], *,
                     operator: str = "") -> int:
        """导入/更新人员档案；同名同岗同科室视为同一人。"""
        items = list(rows)
        params = [
            (
                str(row["dept_code"]),
                str(row.get("dept_name") or cfg.DEPT_NAMES.get(str(row["dept_code"]), "")),
                str(row["staff_name"]),
                str(row.get("his_account") or ""), str(row["role"]),
                str(row["hire_date"]), row.get("leave_date") or None,
                int(row["annual_leave_days"]) if row.get("annual_leave_days") not in (None, "")
                else cfg.DEFAULT_ANNUAL_LEAVE_DAYS,
                str(row.get("source") or cfg.SOURCE_IMPORTED),
            )
            for row in items
        ]
        if not params:
            return 0
        with self._db.transaction() as cur:
            cur.executemany(
                "INSERT INTO rehab_staff "
                "(dept_code, dept_name, staff_name, his_account, role, hire_date, leave_date, "
                "annual_leave_days, source) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE dept_name=VALUES(dept_name), "
                "his_account=VALUES(his_account), "
                "hire_date=VALUES(hire_date), leave_date=VALUES(leave_date), "
                "annual_leave_days=VALUES(annual_leave_days), source=VALUES(source)",
                params,
            )
            names = [str(row["staff_name"]) for row in items]
            preview = ", ".join(names[:10]) + (f"…等 {len(names)} 人" if len(names) > 10 else "")
            self._log_change(
                cur, operator=operator, action=cfg.LOG_STAFF_IMPORT,
                target_type=cfg.LOG_TARGET_STAFF, target_key=f"import:{len(params)}",
                summary=f"导入/更新 {len(params)} 人：{preview}",
                after={"count": len(params), "names": names},
            )
        # MySQL ON DUPLICATE KEY UPDATE 每条影响 2 行， executemany 返回值不是导入条数。
        return len(params)

    def update_staff(
        self,
        staff_id: int,
        *,
        operator: str = "",
        staff_name: str | None = None,
        his_account: str | None = None,
        dept_code: str | None = None,
        role: str | None = None,
        hire_date: Any = None,
        leave_date: Any = None,
        annual_leave_days: Any = None,
    ) -> bool:
        """页面维护人员：只更新传入字段，空字符串表示清空可空字段。"""
        fields: list[str] = []
        params: list[Any] = []
        if staff_name is not None:
            fields.append("staff_name = %s")
            params.append(str(staff_name).strip())
        if his_account is not None:
            fields.append("his_account = %s")
            params.append(str(his_account).strip())
        if dept_code is not None:
            if dept_code not in cfg.DEPT_CODES:
                raise RehabError(f"未知科室: {dept_code}")
            fields.append("dept_code = %s")
            params.append(dept_code)
            fields.append("dept_name = %s")
            params.append(cfg.DEPT_NAMES.get(str(dept_code), ""))
        if role is not None:
            if role not in cfg.ROLES:
                raise RehabError(f"未知岗位: {role}")
            fields.append("role = %s")
            params.append(role)
        if hire_date is not None:
            fields.append("hire_date = %s")
            params.append(parse_date(hire_date, "hire_date").isoformat())
        if leave_date is not None:
            fields.append("leave_date = %s")
            params.append(parse_date(leave_date, "leave_date").isoformat() if str(leave_date).strip() else None)
        if annual_leave_days is not None:
            fields.append("annual_leave_days = %s")
            params.append(parse_annual_leave_days(annual_leave_days))
        if not fields:
            return False
        sid = int(staff_id)
        with self._db.transaction() as cur:
            old = self._cur_rows(cur,
                "SELECT staff_name, his_account, dept_code, dept_name, role, hire_date, leave_date, "
                "annual_leave_days FROM rehab_staff WHERE staff_id = %s",
                (sid,),
            )
            params.append(sid)
            affected = cur.execute(
                "UPDATE rehab_staff SET " + ", ".join(fields) + " WHERE staff_id = %s",
                tuple(params),
            )
            after: dict[str, Any] = {}
            for key, value in (
                ("staff_name", staff_name), ("his_account", his_account),
                ("dept_code", dept_code), ("role", role),
                ("hire_date", hire_date), ("leave_date", leave_date),
                ("annual_leave_days", annual_leave_days),
            ):
                if value is not None:
                    after[key] = int(value) if key == "annual_leave_days" else (str(value).strip() or None)
            who = after.get("staff_name") or (old[0]["staff_name"] if old else sid)
            self._log_change(
                cur, operator=operator, action=cfg.LOG_STAFF_UPDATE,
                target_type=cfg.LOG_TARGET_STAFF, target_key=f"staff:{sid}",
                summary=f"修改人员 {who}：{', '.join(after)}",
                before=old[0] if old else None, after=after,
            )
        return int(affected or 0) > 0

    def delete_staff(self, staff_id: int, *,
                     operator: str = "") -> bool:
        """删除人员档案及其排班/调休（人工确认后调用）。"""
        sid = int(staff_id)
        with self._db.transaction() as cur:
            old = self._cur_rows(cur,
                "SELECT staff_name, dept_code, role, his_account, hire_date, annual_leave_days "
                "FROM rehab_staff WHERE staff_id = %s",
                (sid,),
            )
            cur.execute("DELETE FROM rehab_schedule WHERE staff_id = %s", (sid,))
            cur.execute("DELETE FROM rehab_comp_credit WHERE staff_id = %s", (sid,))
            cur.execute("DELETE FROM rehab_staff WHERE staff_id = %s", (sid,))
            who = old[0]["staff_name"] if old else sid
            self._log_change(
                cur, operator=operator, action=cfg.LOG_STAFF_DELETE,
                target_type=cfg.LOG_TARGET_STAFF, target_key=f"staff:{sid}",
                summary=f"删除人员 {who}（含其排班与调休）",
                before=old[0] if old else None, after=None,
            )
        return True

    def add_admin(
        self, admin_name: Any, *, his_account: Any = "", operator: str
    ) -> bool:
        """新增普通管理员；调用方（router）必须已校验 operator 是超级管理员。"""
        name = str(admin_name or "").strip()
        if not name:
            raise RehabError("管理员姓名不能为空")
        if len(name) > 64:
            raise RehabError("管理员姓名过长")
        his = str(his_account or "").strip()[:32]
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_admin (admin_name, his_account, is_super, created_by) "
                "VALUES (%s, %s, %s, %s)",
                (name, his, 0, str(operator or "系统")[:64]),
            )
            who = f"{name}（{his}）" if his else name
            self._log_change(
                cur, operator=operator, action=cfg.LOG_ADMIN_ADD,
                target_type=cfg.LOG_TARGET_ADMIN, target_key=f"admin:{name}",
                summary=f"新增管理员 {who}（普通）",
                after={"admin_name": name, "his_account": his, "is_super": 0},
            )
        return True

    def delete_admin(self, admin_name: Any, *, operator: str) -> bool:
        """删除普通管理员；三位种子管理员不可删除。"""
        name = str(admin_name or "").strip()
        if not name:
            raise RehabError("管理员姓名不能为空")
        if name in cfg.SUPER_ADMINS:
            raise RehabError("种子超级管理员不可删除")
        with self._db.transaction() as cur:
            rows = self._cur_rows(
                cur, "SELECT his_account FROM rehab_admin WHERE admin_name = %s", (name,)
            )
            his = str(rows[0]["his_account"] or "") if rows else ""
            cur.execute(
                "DELETE FROM rehab_admin WHERE admin_name = %s AND is_super = 0", (name,)
            )
            who = f"{name}（{his}）" if his else name
            self._log_change(
                cur, operator=operator, action=cfg.LOG_ADMIN_DELETE,
                target_type=cfg.LOG_TARGET_ADMIN, target_key=f"admin:{name}",
                summary=f"删除管理员 {who}",
                before={"admin_name": name, "his_account": his, "is_super": 0}, after=None,
            )
        return True

    def replace_range(
        self,
        start: Any,
        end: Any,
        schedule_rows: Iterable[ScheduleRow],
        credit_rows: Iterable[CompCredit],
        calendar_rows: Iterable[Mapping[str, Any]],
        *,
        operator: str = "",
    ) -> dict[str, int]:
        """按日期区间重建排班/调休/例外日历，天然幂等；人工维护行不动。"""
        start_text = parse_date(start, "start_date").isoformat()
        end_text = parse_date(end, "end_date").isoformat()
        schedule_params = [row.as_params() for row in schedule_rows]
        credit_params = [row.as_params() for row in credit_rows]
        calendar_params = [
            (row["cal_date"], row["day_type"], row["holiday_name"])
            for row in calendar_rows
        ]
        with self._db.transaction() as cur:
            # 人工行必须原样保留：生成的排班与人工行同唯一键时，INSERT 的
            # ON DUPLICATE KEY UPDATE 会把 manual 覆盖成 generated，先排除同键。
            manual_rows = self._cur_rows(cur,
                "SELECT cal_date, slot, staff_id FROM rehab_schedule "
                "WHERE cal_date BETWEEN %s AND %s AND source = %s",
                (start_text, end_text, cfg.SOURCE_MANUAL),
            )
            manual_keys = {
                (parse_date(r["cal_date"], "cal_date").isoformat(), r["slot"], int(r["staff_id"]))
                for r in manual_rows
            }
            schedule_params = [
                p for p in schedule_params
                if (p[0], p[1], int(p[3])) not in manual_keys
            ]
            cur.execute(
                "DELETE FROM rehab_schedule WHERE cal_date BETWEEN %s AND %s AND source = %s",
                (start_text, end_text, cfg.SOURCE_GENERATED),
            )
            cur.execute(
                "DELETE FROM rehab_comp_credit WHERE source_date BETWEEN %s AND %s",
                (start_text, end_text),
            )
            cur.execute(
                "DELETE FROM rehab_calendar WHERE cal_date BETWEEN %s AND %s",
                (start_text, end_text),
            )
            if calendar_params:
                cur.executemany(
                    "INSERT INTO rehab_calendar (cal_date, day_type, holiday_name) "
                    "VALUES (%s, %s, %s)",
                    calendar_params,
                )
            if schedule_params:
                cur.executemany(
                    f"INSERT INTO rehab_schedule ({_SCHEDULE_COLUMNS}) "
                    f"VALUES ({', '.join(['%s'] * 11)}) "
                    "ON DUPLICATE KEY UPDATE slot_type=VALUES(slot_type), "
                    "role=VALUES(role), season=VALUES(season), time_range=VALUES(time_range), "
                    "holiday_name=VALUES(holiday_name), credit_key=VALUES(credit_key), source=VALUES(source)",
                    schedule_params,
                )
            if credit_params:
                cur.executemany(
                    f"INSERT INTO rehab_comp_credit ({_CREDIT_COLUMNS}) "
                    f"VALUES ({', '.join(['%s'] * 10)}) "
                    "ON DUPLICATE KEY UPDATE earned_half_days=VALUES(earned_half_days), "
                    "remaining_half_days=VALUES(remaining_half_days)",
                    credit_params,
                )
            self._log_change(
                cur, operator=operator, action=cfg.LOG_BACKFILL,
                target_type=cfg.LOG_TARGET_RANGE, target_key=f"{start_text}~{end_text}",
                summary=(f"回填 {start_text}~{end_text}：{len(schedule_params)} 条排班 / "
                         f"{len(credit_params)} 笔调休 / {len(calendar_params)} 条例外日"),
                before={"range": f"{start_text}~{end_text}", "mode": "rebuild_generated"},
                after={"schedule": len(schedule_params), "credit": len(credit_params),
                       "calendar": len(calendar_params)},
            )
        return {
            "schedule": len(schedule_params),
            "credit": len(credit_params),
            "calendar": len(calendar_params),
        }

    def set_schedule_cell(
        self,
        *,
        cal_date: Any,
        slot: Any,
        staff_id: int,
        slot_type: Any,
        dept_code: str,
        role: str,
        holiday_name: str = "",
        action: str = "upsert",
        operator: str = "",
    ) -> dict[str, Any]:
        """原子修改单个 (日期, 时段, 人员) 单元格，并联动该人当天的调休额度。

        action=delete 表示删除该格排班；upsert 表示写入/覆盖。所有写操作同事务，
        人工行 source=manual。值班半天数变化时回收旧额度、重建新额度并按窗口消费；
        删除调休格时把占用的半天退回来源值班的剩余额度。
        """
        day = parse_date(cal_date, "cal_date")
        slot_text = validate_slot(slot)
        if action not in ("upsert", "delete"):
            raise RehabError("action 只能是 upsert/delete")
        type_text = validate_slot_type(slot_type) if action == "upsert" else ""
        if dept_code not in cfg.DEPT_CODES:
            raise RehabError(f"未知科室: {dept_code}")
        if role not in cfg.ROLES:
            raise RehabError(f"未知岗位: {role}")
        sid = int(staff_id)
        from .service import season_of, time_range_of, day_info
        from . import calendar_data

        year = day.year
        day_type, inferred_holiday = day_info(
            day, calendar_data.holiday_map((year,)), calendar_data.makeup_set((year,))
        )
        holiday = str(holiday_name or inferred_holiday or "")
        season = season_of(day)
        time_range = time_range_of(day, slot_text)

        refunded = 0
        with self._db.transaction() as cur:
            existing = self._cur_rows(cur,
                "SELECT slot_type, source, credit_key FROM rehab_schedule "
                "WHERE cal_date = %s AND slot = %s AND staff_id = %s",
                (day.isoformat(), slot_text, sid),
            )
            before = existing[0] if existing else None
            # 审计记录要能看出「改了谁」：事务内补查姓名，和排班写在同一事务。
            person_rows = self._cur_rows(
                cur, "SELECT staff_name FROM rehab_staff WHERE staff_id = %s", (sid,)
            )
            who = str(person_rows[0]["staff_name"] or "") if person_rows else ""
            if action == "delete":
                # 删除调休格必须把占用的半天额度退回来源值班；
                # 否则额度凭空消失（值班记录仍在，但没有可用调休）。
                if (before and before["slot_type"] == cfg.SLOT_TYPE_COMP_LEAVE
                        and before.get("credit_key")):
                    cur.execute(
                        "UPDATE rehab_comp_credit SET remaining_half_days = "
                        "LEAST(earned_half_days, remaining_half_days + 1) WHERE credit_key = %s",
                        (before["credit_key"],),
                    )
                    refunded = 1
                cur.execute(
                    "DELETE FROM rehab_schedule WHERE cal_date = %s AND slot = %s AND staff_id = %s",
                    (day.isoformat(), slot_text, sid),
                )
            else:
                cur.execute(
                    "INSERT INTO rehab_schedule "
                    f"({_SCHEDULE_COLUMNS}) VALUES ({', '.join(['%s'] * 11)}) "
                    "ON DUPLICATE KEY UPDATE slot_type=VALUES(slot_type), "
                    "dept_code=VALUES(dept_code), role=VALUES(role), season=VALUES(season), "
                    "time_range=VALUES(time_range), holiday_name=VALUES(holiday_name), "
                    "credit_key='', source=VALUES(source)",
                    (
                        day.isoformat(), slot_text, dept_code, sid, role, type_text,
                        season, time_range, holiday, "", cfg.SOURCE_MANUAL,
                    ),
                )
            credit_info = self._resettle_day_credit(cur, sid, dept_code, role, day, day_type)
            when = f"{day.isoformat()} {'上午' if slot_text == cfg.SLOT_AM else '下午'}"
            who_text = f" · {who}" if who else ""
            if action == "delete":
                old_name = cfg.SLOT_TYPE_NAMES.get((before or {}).get("slot_type"), "排班")
                summary = f"删除排班 {when}{who_text}（原{old_name}）"
            else:
                summary = f"排班 {when}{who_text} → {cfg.SLOT_TYPE_NAMES[type_text]}（人工）"
            self._log_change(
                cur, operator=operator,
                action=cfg.LOG_SCHEDULE_DELETE if action == "delete" else cfg.LOG_SCHEDULE_UPSERT,
                target_type=cfg.LOG_TARGET_SCHEDULE,
                target_key=f"{day.isoformat()}|{slot_text}|{sid}" + (f"（{who}）" if who else ""),
                summary=summary,
                before=({**before, "staff_name": who} if before else None),
                after=None if action == "delete" else {
                    "slot_type": type_text, "source": cfg.SOURCE_MANUAL,
                    "dept_code": dept_code, "role": role, "staff_name": who,
                },
            )
        return {
            "cal_date": day.isoformat(),
            "slot": slot_text,
            "staff_id": sid,
            "slot_type": type_text or None,
            "action": action,
            "credit": credit_info,
            "refunded": refunded,
        }

    def copy_week(
        self,
        target_start: Any,
        *,
        operator: str = "",
        dept_code: str | None = None,
    ) -> dict[str, Any]:
        """把上一周班表复制到目标周，并按新值班重算调休。

        只复制行政班/值班/年假；目标周原有调休格保留（避免抹掉其他周值班的额度消费），
        与复制格冲突时跳过。复制产生的每个值班日走 _resettle_day_credit 重建额度并安排调休。
        """
        target = parse_date(target_start, "target_start")
        source = target - timedelta(days=7)
        source_end = source + timedelta(days=6)
        target_end = target + timedelta(days=6)

        from .service import day_info, season_of, time_range_of
        from . import calendar_data

        years = (source.year, target.year)
        holidays = calendar_data.holiday_map(years)
        makeup = calendar_data.makeup_set(years)

        sql = (
            "SELECT cal_date, slot, staff_id, dept_code, role, slot_type, holiday_name "
            "FROM rehab_schedule WHERE cal_date BETWEEN %s AND %s "
            "AND slot_type IN (%s, %s, %s)"
        )
        params: list[Any] = [
            source.isoformat(), source_end.isoformat(),
            cfg.SLOT_TYPE_ADMIN, cfg.SLOT_TYPE_DUTY, cfg.SLOT_TYPE_ANNUAL_LEAVE,
        ]
        if dept_code:
            sql += " AND dept_code = %s"
            params.append(str(dept_code))
        sql += " ORDER BY staff_id, cal_date, slot"

        copied = 0
        skipped = 0
        duty_days: set[tuple[int, str, str, Any, str]] = set()
        with self._db.transaction() as cur:
            source_rows = self._cur_rows(cur, sql, tuple(params))
            # 目标周现有调休格（对应其他周值班的额度）先取出键，复制时跳过保留。
            keep_sql = (
                "SELECT cal_date, slot, staff_id FROM rehab_schedule "
                "WHERE cal_date BETWEEN %s AND %s AND slot_type = %s"
            )
            keep_params: list[Any] = [
                target.isoformat(), target_end.isoformat(), cfg.SLOT_TYPE_COMP_LEAVE,
            ]
            if dept_code:
                keep_sql += " AND dept_code = %s"
                keep_params.append(str(dept_code))
            keep_keys = {
                (str(r["cal_date"]), str(r["slot"]), int(r["staff_id"]))
                for r in self._cur_rows(cur, keep_sql, tuple(keep_params))
            }
            # 目标周只清非调休格，保留调休格对应额度。
            del_sql = (
                "DELETE FROM rehab_schedule WHERE cal_date BETWEEN %s AND %s "
                "AND slot_type <> %s"
            )
            del_params: list[Any] = [
                target.isoformat(), target_end.isoformat(), cfg.SLOT_TYPE_COMP_LEAVE,
            ]
            if dept_code:
                del_sql += " AND dept_code = %s"
                del_params.append(str(dept_code))
            cur.execute(del_sql, tuple(del_params))

            # 一次性构造所有待插入行，executemany 批量写入，避免逐条 ON DUPLICATE KEY 冲突。
            insert_rows: list[tuple[Any, ...]] = []
            for row in source_rows:
                src_day = parse_date(row["cal_date"], "cal_date")
                tgt_day = src_day + timedelta(days=7)
                slot_text = validate_slot(row["slot"])
                sid = int(row["staff_id"])
                if (tgt_day.isoformat(), slot_text, sid) in keep_keys:
                    skipped += 1
                    continue
                day_type, inferred = day_info(tgt_day, holidays, makeup)
                holiday = str(row.get("holiday_name") or inferred or "")
                insert_rows.append((
                    tgt_day.isoformat(), slot_text, str(row["dept_code"]), sid,
                    str(row["role"]), str(row["slot_type"]), season_of(tgt_day),
                    time_range_of(tgt_day, slot_text), holiday, "", cfg.SOURCE_MANUAL,
                ))
                copied += 1
                if row["slot_type"] == cfg.SLOT_TYPE_DUTY:
                    duty_days.add((
                        sid, str(row["dept_code"]), str(row["role"]), tgt_day, day_type,
                    ))
            if insert_rows:
                cur.executemany(
                    f"INSERT INTO rehab_schedule ({_SCHEDULE_COLUMNS}) "
                    f"VALUES ({', '.join(['%s'] * 11)})",
                    insert_rows,
                )

            settled = 0
            for sid, dcode, role, day, dt in sorted(duty_days, key=lambda x: (x[0], x[3])):
                self._resettle_day_credit(cur, sid, dcode, role, day, dt)
                settled += 1

            self._log_change(
                cur, operator=operator, action=cfg.LOG_SCHEDULE_COPY,
                target_type=cfg.LOG_TARGET_SCHEDULE,
                target_key=f"{target.isoformat()}~{target_end.isoformat()}",
                summary=(f"从 {source.isoformat()} 拷贝班表到 {target.isoformat()}："
                         f"{copied} 格，重算 {settled} 天调休，保留调休格 {skipped} 格"),
                after={
                    "source_start": source.isoformat(), "target_start": target.isoformat(),
                    "copied": copied, "settled": settled, "skipped": skipped,
                    "source": cfg.SOURCE_MANUAL,
                },
            )
        return {
            "source_start": source.isoformat(),
            "target_start": target.isoformat(),
            "target_end": target_end.isoformat(),
            "copied": copied,
            "settled": settled,
            "skipped": skipped,
        }

    @staticmethod
    def _cur_rows(cur: Any, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        """事务游标内读取，确保看到同一事务尚未提交的写（不能用 Database.query_all）。

        core.db 的游标是 DictCursor，fetchall() 直接返回 dict 行。
        """
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    @staticmethod
    def _log_change(
        cur: Any,
        *,
        operator: str,
        action: str,
        target_type: str,
        target_key: str = "",
        summary: str = "",
        before: Any = None,
        after: Any = None,
    ) -> None:
        """在当前事务游标内写一条数据修改审计记录。

        与业务写共用 cur，业务提交才留痕、回滚则记录一起消失；
        before/after 用 JSON 文本保留变更前后的关键字段，不做脱敏（均为人员档案）。
        """
        def dump(value: Any) -> str | None:
            return None if value is None else json.dumps(value, ensure_ascii=False, default=str)

        cur.execute(
            f"INSERT INTO rehab_change_log ({_LOG_COLUMNS}) "
            f"VALUES ({', '.join(['%s'] * 8)})",
            (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                str(operator or "系统")[:64],
                action,
                target_type,
                str(target_key)[:128],
                str(summary)[:255],
                dump(before),
                dump(after),
            ),
        )

    def _resettle_day_credit(
        self,
        cur: Any,
        staff_id: int,
        dept_code: str,
        role: str,
        day: Any,
        day_type: str,
    ) -> dict[str, Any]:
        """重算某人某天的调休：回收旧额度、按新的值班半天数重建并消费。"""
        day_text = day.isoformat()
        old = self._cur_rows(cur,
            "SELECT credit_key, remaining_half_days, earned_half_days FROM rehab_comp_credit "
            "WHERE staff_id = %s AND source_date = %s",
            (staff_id, day_text),
        )
        # 旧额度被消费掉的行政班恢复为普通行政班。
        for row in old:
            cur.execute(
                "UPDATE rehab_schedule SET slot_type = %s, credit_key = '' "
                "WHERE credit_key = %s AND staff_id = %s",
                (cfg.SLOT_TYPE_ADMIN, row["credit_key"], staff_id),
            )
        cur.execute(
            "DELETE FROM rehab_comp_credit WHERE staff_id = %s AND source_date = %s",
            (staff_id, day_text),
        )
        duty_rows = self._cur_rows(cur,
            "SELECT slot FROM rehab_schedule WHERE staff_id = %s AND cal_date = %s AND slot_type = %s",
            (staff_id, day_text, cfg.SLOT_TYPE_DUTY),
        )
        duty_half_days = len(duty_rows)
        if duty_half_days == 0:
            return {"earned": 0, "consumed": len(old), "active": False}
        credit = make_manual_credit(staff_id, dept_code, role, day, day_type, duty_half_days)
        cur.execute(
            f"INSERT INTO rehab_comp_credit ({_CREDIT_COLUMNS}) "
            f"VALUES ({', '.join(['%s'] * 10)})",
            credit.as_params(),
        )
        valid_from, valid_until = credit_window(day)
        admin_rows = self._cur_rows(cur,
            "SELECT cal_date, slot FROM rehab_schedule "
            "WHERE staff_id = %s AND cal_date BETWEEN %s AND %s AND slot_type = %s "
            "ORDER BY cal_date, slot",
            (staff_id, valid_from.isoformat(), valid_until.isoformat(), cfg.SLOT_TYPE_ADMIN),
        )
        consumption = plan_credit_consumption(
            ((parse_date(r["cal_date"], "cal_date"), r["slot"]) for r in admin_rows),
            duty_half_days,
        )
        for use_day, use_slot in consumption:
            cur.execute(
                "UPDATE rehab_schedule SET slot_type = %s, credit_key = %s "
                "WHERE staff_id = %s AND cal_date = %s AND slot = %s AND slot_type = %s",
                (
                    cfg.SLOT_TYPE_COMP_LEAVE, credit.credit_key, staff_id,
                    use_day.isoformat(), use_slot, cfg.SLOT_TYPE_ADMIN,
                ),
            )
        remaining = duty_half_days - len(consumption)
        if remaining != duty_half_days:
            cur.execute(
                "UPDATE rehab_comp_credit SET remaining_half_days = %s WHERE credit_key = %s",
                (remaining, credit.credit_key),
            )
        return {
            "earned": duty_half_days,
            "consumed": len(consumption),
            "remaining": remaining,
            "credit_key": credit.credit_key,
            "active": True,
        }
