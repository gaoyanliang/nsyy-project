"""康复临床业务持久化层：唯一 DB 入口 core.db.Database，全部 SQL 参数化。

只持有 Database 引用，不缓存业务数据、无模块级可变状态，gunicorn 4 worker 安全。
所有写操作与 rehab_change_log 审计在同一事务内完成（复用 RehabStore._log_change）。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from ....core.db import Database
from ..schedule.store import RehabStore
from .. import clinical_config as cfg


class ClinicalError(RuntimeError):
    """临床业务错误。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, default=str)


def _load(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class ClinicalStore:
    """康复临床业务数据访问对象（无状态，多 worker 安全）。"""

    def __init__(self, database: Database) -> None:
        self._db = database
        # 作废登记表首用时自举：进程内每 worker 只建一次，保证全局过滤 SQL 不因缺表报错。
        if not getattr(ClinicalStore, "_void_schema_ready", False):
            try:
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS rehab_order_void ("
                    "void_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT, "
                    "his_order_id VARCHAR(64) NOT NULL, patient_id VARCHAR(64) NOT NULL DEFAULT '', "
                    "visit_no VARCHAR(64) NOT NULL DEFAULT '', item_code VARCHAR(64) NOT NULL DEFAULT '', "
                    "item_name VARCHAR(128) NOT NULL DEFAULT '', reason VARCHAR(255) NOT NULL DEFAULT '', "
                    "operator VARCHAR(64) NOT NULL DEFAULT '', "
                    "voided_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "PRIMARY KEY (void_id), UNIQUE KEY uk_rehab_order_void (his_order_id), "
                    "KEY idx_rehab_order_void_patient (patient_id), "
                    "KEY idx_rehab_order_void_visit (visit_no)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                )
                ClinicalStore._void_schema_ready = True
            except Exception:  # 只读/无 DDL 权限时静默降级，查询层仍可工作于已建表环境
                pass

    # ==================================================================
    # 审计（复用排班审计方法，action 枚举扩展）
    # ==================================================================
    @staticmethod
    def _log(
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
        RehabStore._log_change(
            cur,
            operator=operator,
            action=action,
            target_type=target_type,
            target_key=target_key,
            summary=summary,
            before=before,
            after=after,
        )

    # ==================================================================
    # 住院就诊 rehab_visit
    # ==================================================================
    def upsert_visit(
        self,
        *,
        patient_id: str,
        visit_no: str,
        visit_seq: int = 0,
        patient_name: str = "",
        gender: str = "",
        age: str = "",
        bed_no: str = "",
        ward_name: str = "",
        dept_code: str = "",
        dept_name: str = "",
        diagnosis_admit: str = "",
        diagnosis_discharge: str = "",
        admit_date: Any = None,
        discharge_date: Any = None,
    ) -> int:
        """按 visit_no（病人住院id）幂等 upsert 住院记录，返回 visit_id。"""
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT visit_id FROM rehab_visit WHERE visit_no = %s LIMIT 1",
                (str(visit_no),),
            )
            row = cur.fetchone()
            if row:
                visit_id = int(row["visit_id"])
                # 空值不覆盖：真实医嘱行可能没有性别/年龄/入院时间等字段，
                # 这些列可能由其他资料回填过，不能因为一次同步就清空。
                cur.execute(
                    "UPDATE rehab_visit SET patient_id=%s, visit_seq=%s, "
                    "patient_name=IFNULL(NULLIF(%s,''), patient_name), "
                    "gender=IFNULL(NULLIF(%s,''), gender), age=IFNULL(NULLIF(%s,''), age), "
                    "bed_no=IFNULL(NULLIF(%s,''), bed_no), ward_name=IFNULL(NULLIF(%s,''), ward_name), "
                    "dept_code=IFNULL(NULLIF(%s,''), dept_code), "
                    "dept_name=IFNULL(NULLIF(%s,''), dept_name), "
                    "diagnosis_admit=IFNULL(NULLIF(%s,''), diagnosis_admit), "
                    "diagnosis_discharge=IFNULL(NULLIF(%s,''), diagnosis_discharge), "
                    "admit_date=COALESCE(%s, admit_date), discharge_date=COALESCE(%s, discharge_date) "
                    "WHERE visit_id=%s",
                    (
                        str(patient_id), _as_int(visit_seq), str(patient_name),
                        str(gender), str(age), str(bed_no), str(ward_name),
                        str(dept_code), str(dept_name), str(diagnosis_admit),
                        str(diagnosis_discharge), admit_date, discharge_date, visit_id,
                    ),
                )
            else:
                cur.execute(
                    "INSERT INTO rehab_visit (patient_id, visit_no, visit_seq, patient_name, "
                    "gender, age, bed_no, ward_name, dept_code, dept_name, "
                    "diagnosis_admit, diagnosis_discharge, admit_date, discharge_date) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        str(patient_id), str(visit_no), _as_int(visit_seq), str(patient_name),
                        str(gender), str(age), str(bed_no), str(ward_name),
                        str(dept_code), str(dept_name), str(diagnosis_admit),
                        str(diagnosis_discharge), admit_date, discharge_date,
                    ),
                )
                visit_id = int(cur.lastrowid)
        return visit_id

    def list_visits(
        self,
        *,
        patient_id: str | None = None,
        visit_no: str | None = None,
        keyword: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if patient_id:
            where.append("patient_id = %s")
            params.append(str(patient_id))
        if visit_no:
            where.append("visit_no = %s")
            params.append(str(visit_no))
        if keyword:
            where.append("(patient_name LIKE %s OR patient_id LIKE %s)")
            kw = f"%{keyword}%"
            params.extend([kw, kw])
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 200), 500))
        return self._db.query_all(
            "SELECT visit_id, patient_id, visit_no, visit_seq, patient_name, dept_code, dept_name, "
            "diagnosis_admit, diagnosis_discharge, admit_date, discharge_date "
            "FROM rehab_visit" + clause + " ORDER BY patient_id, visit_seq, visit_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    def get_visit(self, visit_no: str) -> dict[str, Any] | None:
        return self._db.query_one(
            "SELECT * FROM rehab_visit WHERE visit_no = %s LIMIT 1", (str(visit_no),)
        )

    def get_patient_summary(self, patient_id: str) -> dict[str, Any]:
        """患者主信息摘要（姓名/性别/年龄/科室），供详情标题展示。

        同一 patient_id 跨多次住院信息应一致；优先取有入院日期、
        visit_seq 最大的一条真实就诊，避免演示/脏行覆盖主信息。
        """
        row = self._db.query_one(
            "SELECT patient_id, patient_name, gender, age, dept_name, ward_name, bed_no "
            "FROM rehab_visit WHERE patient_id = %s "
            "ORDER BY (admit_date IS NULL) ASC, visit_seq DESC, visit_id DESC LIMIT 1",
            (str(patient_id),),
        )
        return dict(row) if row else {"patient_id": str(patient_id)}

    # ==================================================================
    # 医嘱 rehab_order
    # ==================================================================
    def upsert_order(self, item: Mapping[str, Any]) -> tuple[int, bool]:
        """按 (his_order_id, his_version) 幂等 upsert，返回 (order_id, is_new)。"""
        his_id = str(item.get("his_order_id") or "")
        version = str(item.get("his_version") or "1")
        if not his_id:
            raise ClinicalError("his_order_id 不能为空")
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT order_id FROM rehab_order WHERE his_order_id=%s AND his_version=%s LIMIT 1",
                (his_id, version),
            )
            row = cur.fetchone()
            values = (
                str(item.get("patient_id") or ""), str(item.get("visit_no") or ""),
                str(item.get("order_type") or cfg.ORDER_LONG), str(item.get("item_code") or ""),
                str(item.get("item_name") or ""), item.get("start_at"), item.get("end_at"),
                str(item.get("frequency_text") or ""), _as_int(item.get("frequency_per_day"), 1),
                str(item.get("status") or "synced"), str(item.get("dept_code") or ""),
                str(item.get("dept_name") or ""), str(item.get("diagnosis") or ""),
                _dump(item.get("raw_json")),
            )
            if row:
                order_id = int(row["order_id"])
                cur.execute(
                    "UPDATE rehab_order SET patient_id=%s, visit_no=%s, order_type=%s, item_code=%s, "
                    "item_name=%s, start_at=%s, end_at=%s, frequency_text=%s, frequency_per_day=%s, "
                    "status=%s, dept_code=%s, dept_name=%s, diagnosis=%s, raw_json=%s "
                    "WHERE order_id=%s",
                    values + (order_id,),
                )
                return order_id, False
            cur.execute(
                "INSERT INTO rehab_order (patient_id, visit_no, order_type, item_code, item_name, "
                "start_at, end_at, frequency_text, frequency_per_day, status, dept_code, dept_name, "
                "diagnosis, raw_json, his_order_id, his_version) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                values + (his_id, version),
            )
            return int(cur.lastrowid), True

    def list_orders(
        self,
        *,
        visit_no: str | None = None,
        patient_id: str | None = None,
        order_type: str | None = None,
        status: str | None = None,
        limit: int = 500,
        include_voided: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for field, value in (("visit_no", visit_no), ("patient_id", patient_id),
                             ("order_type", order_type), ("status", status)):
            if value:
                where.append(f"{field} = %s")
                params.append(str(value))
        if not include_voided:
            where.append(self.void_filter_sql())
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 500), 2000))
        return self._db.query_all(
            "SELECT order_id, his_order_id, his_version, patient_id, visit_no, order_type, "
            "item_code, item_name, start_at, end_at, frequency_text, frequency_per_day, status, "
            "anomaly_flags, dept_code, dept_name, diagnosis, created_at, updated_at "
            "FROM rehab_order" + clause + " ORDER BY start_at DESC, order_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    # ==================================================================
    # 抓取游标 rehab_sync_state
    # ==================================================================
    def get_sync_state(self, sync_key: str) -> str:
        row = self._db.query_one(
            "SELECT `last_value` FROM rehab_sync_state WHERE sync_key=%s", (str(sync_key),)
        )
        return str((row or {}).get("last_value") or "")

    def set_sync_state(self, sync_key: str, last_value: str) -> None:
        self._db.execute(
            "INSERT INTO rehab_sync_state (sync_key, `last_value`) VALUES (%s,%s) "
            "ON DUPLICATE KEY UPDATE `last_value`=VALUES(`last_value`)",
            (str(sync_key), str(last_value)),
        )

    # ==================================================================
    # 治疗计划 rehab_care_plan
    # ==================================================================
    def upsert_plan(self, item: Mapping[str, Any], *, operator: str) -> tuple[int, bool]:
        """按 his_order_id 幂等建计划；返回 (plan_id, is_new)。"""
        his_id = str(item.get("his_order_id") or "")
        if not his_id:
            raise ClinicalError("his_order_id 不能为空")
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT plan_id FROM rehab_care_plan WHERE his_order_id=%s LIMIT 1", (his_id,)
            )
            row = cur.fetchone()
            if row:
                plan_id = int(row["plan_id"])
                # 已存在的计划：更新状态/结束时间（停止医嘱回填），不动累计次数
                cur.execute(
                    "UPDATE rehab_care_plan SET end_at=%s, status=%s, done_sessions=%s, "
                    "done_days=%s WHERE plan_id=%s",
                    (
                        item.get("end_at"), str(item.get("status") or "active"),
                        _as_int(item.get("done_sessions")), _as_int(item.get("done_days")),
                        plan_id,
                    ),
                )
                return plan_id, False
            cur.execute(
                "INSERT INTO rehab_care_plan (patient_id, visit_no, his_order_id, order_type, "
                "item_code, item_name, start_at, end_at, is_first, special_type, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    str(item.get("patient_id") or ""), str(item.get("visit_no") or ""),
                    his_id, str(item.get("order_type") or cfg.ORDER_LONG),
                    str(item.get("item_code") or ""), str(item.get("item_name") or ""),
                    item.get("start_at"), item.get("end_at"),
                    1 if item.get("is_first") else 0, str(item.get("special_type") or ""),
                    str(item.get("status") or "active"),
                ),
            )
            plan_id = int(cur.lastrowid)
            self._log(
                cur, operator=operator, action=cfg.ACTION_PLAN_CREATE,
                target_type="care_plan", target_key=str(plan_id),
                summary=f"建治疗计划 {item.get('item_name','')}（{item.get('order_type','')}）",
                after={"plan_id": plan_id, "his_order_id": his_id},
            )
            return plan_id, True

    def get_plan(self, plan_id: int) -> dict[str, Any] | None:
        return self._db.query_one(
            "SELECT * FROM rehab_care_plan WHERE plan_id=%s", (int(plan_id),)
        )

    def list_plans(
        self,
        *,
        visit_no: str | None = None,
        patient_id: str | None = None,
        status: str | None = None,
        limit: int = 500,
        include_voided: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for field, value in (("visit_no", visit_no), ("patient_id", patient_id), ("status", status)):
            if value:
                where.append(f"{field} = %s")
                params.append(str(value))
        if not include_voided:
            where.append(self.void_filter_sql())
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 500), 2000))
        return self._db.query_all(
            "SELECT * FROM rehab_care_plan" + clause +
            " ORDER BY start_at DESC, plan_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    def finish_plan(self, plan_id: int, *, operator: str, end_at: Any = None) -> dict[str, Any]:
        """结束治疗：计划转 completed，按 R16 关闭未到期阶段待办。"""
        plan = self.get_plan(plan_id)
        if not plan:
            raise ClinicalError("治疗计划不存在")
        now = _now()
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_care_plan SET status='completed', end_at=COALESCE(%s, end_at) "
                "WHERE plan_id=%s",
                (end_at or now, int(plan_id)),
            )
            # 关闭关联待办（来源 plan）
            cur.execute(
                "UPDATE rehab_task SET status='cancelled', finished_at=%s "
                "WHERE source_type='plan' AND source_id=%s AND status IN ('todo','doing')",
                (now, str(plan_id)),
            )
            self._log(
                cur, operator=operator, action="plan_finish", target_type="care_plan",
                target_key=str(plan_id), summary="结束治疗",
                before={"status": plan.get("status")}, after={"status": "completed"},
            )
        return self.get_plan(plan_id) or {}

    # ==================================================================
    # 配置种子 rehab_assess_mapping
    # 特殊项目（吞咽/言语/认知）已改为 clinical_config 常量，不再建表/写表。
    # ==================================================================
    def seed_config(self, *, operator: str) -> dict[str, int]:
        """幂等写入通用映射种子（doc_name 锚点；sheet_code 待导入回填）。

        特殊项目判定固定用 SPECIAL_KEYWORDS/SPECIAL_PRIORITY/SPECIAL_CANDIDATES 常量，
        无 DB 配置，返回结果保留 special_items=3 仅用于兼容旧调用方展示。
        """
        mapping_count = 0
        with self._db.transaction() as cur:
            for doc_name, group, icd, diag, dept, priority in cfg.GENERAL_ASSESS_MAPPINGS:
                cur.execute(
                    "INSERT INTO rehab_assess_mapping "
                    "(sheet_code, sheet_name, clinical_group, icd_prefixes, diag_keywords, dept_keywords, priority) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE sheet_name=VALUES(sheet_name), clinical_group=VALUES(clinical_group), "
                    "icd_prefixes=VALUES(icd_prefixes), diag_keywords=VALUES(diag_keywords), "
                    "dept_keywords=VALUES(dept_keywords), priority=VALUES(priority)",
                    (doc_name, doc_name, group, icd, diag, dept, priority),
                )
                mapping_count += 1
            self._log(
                cur, operator=operator, action="config_seed", target_type="config",
                target_key="clinical", summary=f"写入映射种子 {mapping_count}（特殊项目走常量）",
                after={"mappings": mapping_count, "special_items": len(cfg.SPECIAL_TYPES)},
            )
        return {"mappings": mapping_count, "special_items": len(cfg.SPECIAL_TYPES)}

    def list_mappings(self) -> list[dict[str, Any]]:
        return self._db.query_all(
            "SELECT mapping_id, sheet_code, sheet_name, clinical_group, icd_prefixes, "
            "diag_keywords, dept_keywords, priority, enabled FROM rehab_assess_mapping "
            "ORDER BY clinical_group, priority, mapping_id"
        )

    def backfill_sheet_codes(self, name_to_code: Mapping[str, str], *, operator: str) -> int:
        """导入模板后，把 doc_name 锚点的 sheet_code 回填为真实模板 code。

        name_to_code: {中文单据名: 真实 sheet_code}
        """
        changed = 0
        with self._db.transaction() as cur:
            for name, code in name_to_code.items():
                if not name or not code:
                    continue
                cur.execute(
                    "UPDATE rehab_assess_mapping SET sheet_code=%s WHERE sheet_name=%s AND sheet_code=%s",
                    (str(code), str(name), str(name)),
                )
                changed += cur.rowcount
            if changed:
                self._log(
                    cur, operator=operator, action="config_backfill_codes", target_type="config",
                    target_key="clinical", summary=f"回填模板 sheet_code {changed} 处",
                    after={"changed": changed},
                )
        return changed

    # ---- 映射/特殊项目编辑（康复主数据页「评定单映射」管理）----
    @staticmethod
    def _clip(value: Any, limit: int) -> str:
        # 列宽兜底：超长直接截断，避免 1406 Data too long 打断管理操作。
        return str(value or "")[:limit]

    def save_mapping(self, mapping_id: int, item: Mapping[str, Any], *, operator: str) -> dict[str, Any]:
        """新增/编辑通用评定单映射；mapping_id>0 更新，否则按 sheet_code 幂等新增。"""
        code = self._clip(item.get("sheet_code"), 64).strip()
        if not code:
            raise ClinicalError("sheet_code 不能为空")
        fields = {
            "sheet_code": code,
            "sheet_name": self._clip(item.get("sheet_name") or code, 128),
            "clinical_group": self._clip(item.get("clinical_group"), 32),
            "icd_prefixes": self._clip(item.get("icd_prefixes"), 512),
            "diag_keywords": self._clip(item.get("diag_keywords"), 255),
            "dept_keywords": self._clip(item.get("dept_keywords"), 255),
            "priority": _as_int(item.get("priority"), 100),
            "enabled": 1 if _as_int(item.get("enabled"), 1) else 0,
        }
        if not fields["clinical_group"]:
            raise ClinicalError("clinical_group 不能为空")
        cols = ("sheet_code", "sheet_name", "clinical_group", "icd_prefixes",
                "diag_keywords", "dept_keywords", "priority", "enabled")
        vals = tuple(fields[c] for c in cols)
        with self._db.transaction() as cur:
            if mapping_id > 0:
                cur.execute("SELECT * FROM rehab_assess_mapping WHERE mapping_id=%s", (mapping_id,))
                old = cur.fetchone()
                if not old:
                    raise ClinicalError("映射不存在")
                before = {c: old.get(c) for c in cols}
                cur.execute(
                    "UPDATE rehab_assess_mapping SET " + ", ".join(f"{c}=%s" for c in cols) +
                    " WHERE mapping_id=%s", vals + (mapping_id,),
                )
                target = mapping_id
                action = "mapping_update"
            else:
                cur.execute("SELECT mapping_id FROM rehab_assess_mapping WHERE sheet_code=%s", (code,))
                row = cur.fetchone()
                if row:
                    raise ClinicalError("sheet_code 已存在，请编辑现有映射")
                cur.execute(
                    "INSERT INTO rehab_assess_mapping (" + ", ".join(cols) + ") VALUES (" +
                    ", ".join(["%s"] * len(cols)) + ")", vals,
                )
                target = int(cur.lastrowid)
                before = None
                action = "mapping_add"
            self._log(
                cur, operator=operator, action=action, target_type="config",
                target_key=str(target), summary=f"{'新增' if action=='mapping_add' else '编辑'}评定单映射 {code}",
                before=before, after=fields,
            )
        return {"mapping_id": int(target)}

    def toggle_mapping(self, mapping_id: int, *, enabled: Any, operator: str) -> dict[str, Any]:
        flag = 1 if _as_int(enabled, 0) else 0
        with self._db.transaction() as cur:
            cur.execute("SELECT sheet_code, enabled FROM rehab_assess_mapping WHERE mapping_id=%s", (mapping_id,))
            old = cur.fetchone()
            if not old:
                raise ClinicalError("映射不存在")
            cur.execute("UPDATE rehab_assess_mapping SET enabled=%s WHERE mapping_id=%s", (flag, mapping_id))
            self._log(
                cur, operator=operator, action="mapping_toggle", target_type="config",
                target_key=str(mapping_id), summary=f"{'启用' if flag else '停用'}映射 {old.get('sheet_code')}",
                before={"enabled": old.get("enabled")}, after={"enabled": flag},
            )
        return {"mapping_id": int(mapping_id), "enabled": flag}

    # ==================================================================
    # 执行记录 rehab_treatment_log
    # ==================================================================
    def add_treatment_log(self, item: Mapping[str, Any], *, operator: str, source: str) -> dict[str, Any]:
        """新增一条治疗记录（历史导入或手动），幂等键由调用方保证；同步累计计划次数。"""
        visit_no = str(item.get("visit_no") or "")
        his_order_id = str(item.get("his_order_id") or "")
        treat_date = item.get("treat_date")
        biller = str(item.get("biller") or "")
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT log_id FROM rehab_treatment_log WHERE visit_no=%s AND his_order_id=%s "
                "AND treat_date=%s AND biller=%s LIMIT 1",
                (visit_no, his_order_id, treat_date, biller),
            )
            if cur.fetchone():
                return {"duplicated": 1}
            cur.execute(
                "INSERT INTO rehab_treatment_log (cycle_id, visit_no, his_order_id, patient_id, "
                "treat_date, staff_id, content_json, source, charge_item, biller, charge_date) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    _as_int(item.get("cycle_id")) or None, visit_no, his_order_id,
                    str(item.get("patient_id") or ""), treat_date,
                    _as_int(item.get("staff_id")) or None, _dump(item.get("content_json")),
                    str(source), str(item.get("charge_item") or ""), biller,
                    item.get("charge_date"),
                ),
            )
            log_id = int(cur.lastrowid)
            # 同步累计 done_sessions / done_days
            if his_order_id:
                cur.execute(
                    "UPDATE rehab_care_plan SET "
                    "done_sessions=(SELECT COUNT(*) FROM rehab_treatment_log WHERE his_order_id=%s), "
                    "done_days=(SELECT COUNT(DISTINCT treat_date) FROM rehab_treatment_log WHERE his_order_id=%s) "
                    "WHERE his_order_id=%s",
                    (his_order_id, his_order_id, his_order_id),
                )
            action = cfg.ACTION_EXECUTION_IMPORT if source == "history_import" else cfg.ACTION_EXECUTION_ADD
            self._log(
                cur, operator=operator, action=action, target_type="treatment_log",
                target_key=str(log_id), summary=f"{'导入' if source=='history_import' else '新增'}治疗记录 {treat_date}",
                after={"log_id": log_id, "visit_no": visit_no, "treat_date": str(treat_date)},
            )
        return {"log_id": log_id, "duplicated": 0}

    def list_treatment_logs(
        self, *, visit_no: str | None = None, plan_order_id: str | None = None,
        patient_id: str | None = None, limit: int = 500, include_voided: bool = False
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if visit_no:
            where.append("visit_no = %s")
            params.append(str(visit_no))
        if plan_order_id:
            where.append("his_order_id = %s")
            params.append(str(plan_order_id))
        if patient_id:
            where.append("patient_id = %s")
            params.append(str(patient_id))
        if not include_voided:
            where.append(self.void_filter_sql())
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 500), 2000))
        return self._db.query_all(
            "SELECT log_id, cycle_id, visit_no, his_order_id, patient_id, treat_date, staff_id, "
            "content_json, source, charge_item, exec_dept, biller, charge_qty, charge_unit, "
            "charge_date, status "
            "FROM rehab_treatment_log" + clause + " ORDER BY treat_date DESC, log_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    # ==================================================================
    # 评定单 rehab_assessment
    # ==================================================================
    def create_assessment(self, item: Mapping[str, Any], *, operator: str) -> int:
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_assessment (patient_id, visit_no, plan_id, kind, special_type, "
                "template_code, template_candidates, phase_count, pick_mode, guardrail_group, "
                "reason, need_review, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    str(item.get("patient_id") or ""), str(item.get("visit_no") or ""),
                    _as_int(item.get("plan_id")) or None, str(item.get("kind") or "general"),
                    str(item.get("special_type") or ""), str(item.get("template_code") or ""),
                    str(item.get("template_candidates") or ""), _as_int(item.get("phase_count"), 1),
                    str(item.get("pick_mode") or "auto"), str(item.get("guardrail_group") or ""),
                    str(item.get("reason") or ""), 1 if item.get("need_review") else 0,
                    str(item.get("status") or "pending"),
                ),
            )
            aid = int(cur.lastrowid)
            phase_count = _as_int(item.get("phase_count"), 1)
            self._log(
                cur, operator=operator, action=cfg.ACTION_ASSESSMENT_CREATE,
                target_type="assessment", target_key=str(aid),
                summary=f"建评定单 {item.get('kind','')} {item.get('template_code','')} "
                        f"（{phase_count} 期）",
                after={"assessment_id": aid, "phase_count": phase_count},
            )
        return aid

    def list_assessments(
        self, *, visit_no: str | None = None, patient_id: str | None = None,
        need_review: int | None = None, limit: int = 500, include_voided: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if visit_no:
            where.append("a.visit_no = %s")
            params.append(str(visit_no))
        if patient_id:
            where.append("a.patient_id = %s")
            params.append(str(patient_id))
        if need_review is not None:
            where.append("a.need_review = %s")
            params.append(int(need_review))
        if not include_voided:
            where.append(self.void_plan_filter_sql("a.plan_id"))
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 500), 2000))
        return self._db.query_all(
            "SELECT a.* FROM rehab_assessment a" + clause +
            " ORDER BY a.created_at DESC, a.assessment_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    def pick_template(
        self, assessment_id: int, template_code: str, *, operator: str, reason: str = "manual_pick"
    ) -> dict[str, Any]:
        """医生/管理员为映射不到或多选一人工选定模板，写回并清 need_pick 待办。"""
        row = self.get_assessment(assessment_id)
        if not row:
            raise ClinicalError("评定单不存在")
        now = _now()
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_assessment SET template_code=%s, reason=%s, pick_mode='manual', "
                "need_review=0 WHERE assessment_id=%s",
                (str(template_code), str(reason), int(assessment_id)),
            )
            cur.execute(
                "UPDATE rehab_task SET status='done', finished_at=%s "
                "WHERE source_type='assessment' AND source_id=%s AND type='template_pick' "
                "AND status IN ('todo','doing')",
                (now, str(assessment_id)),
            )
            self._log(
                cur, operator=operator, action=cfg.ACTION_TEMPLATE_PICK,
                target_type="assessment", target_key=str(assessment_id),
                summary=f"人工选定模板 {template_code}",
                before={"template_code": row.get("template_code")},
                after={"template_code": str(template_code), "reason": str(reason)},
            )
        return self.get_assessment(assessment_id) or {}

    def get_assessment(self, assessment_id: int) -> dict[str, Any] | None:
        return self._db.query_one(
            "SELECT * FROM rehab_assessment WHERE assessment_id=%s", (int(assessment_id),)
        )

    # ==================================================================
    # 待办 rehab_task
    # ==================================================================
    def add_task(self, item: Mapping[str, Any], *, operator: str = "system") -> int:
        """幂等建待办：按 (type, source_type, source_id, assignee) 去重未完成任务。"""
        ttype = str(item.get("type") or "")
        source_type = str(item.get("source_type") or "")
        source_id = str(item.get("source_id") or "")
        assignee = str(item.get("assignee") or "")
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT task_id FROM rehab_task WHERE type=%s AND source_type=%s AND source_id=%s "
                "AND assignee=%s AND status IN ('todo','doing') LIMIT 1",
                (ttype, source_type, source_id, assignee),
            )
            row = cur.fetchone()
            if row:
                return int(row["task_id"])
            cur.execute(
                "INSERT INTO rehab_task (type, source_type, source_id, patient_id, visit_no, "
                "assignee, due_at, status, remark) VALUES (%s,%s,%s,%s,%s,%s,%s,'todo',%s)",
                (
                    ttype, source_type, source_id, str(item.get("patient_id") or ""),
                    str(item.get("visit_no") or ""), assignee, item.get("due_at"),
                    str(item.get("remark") or ""),
                ),
            )
            return int(cur.lastrowid)

    def list_tasks(
        self, *, assignee: str | None = None, patient_id: str | None = None,
        status: str | None = None, ttype: str | None = None, limit: int = 300,
        include_voided: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for field, value in (("t.assignee", assignee), ("t.patient_id", patient_id), ("t.status", status), ("t.type", ttype)):
            if value:
                where.append(f"{field} = %s")
                params.append(str(value))
        if not include_voided:
            where.append("(" + self.void_plan_filter_sql("COALESCE(pp.plan_id, pa.plan_id)") + " AND "
                         + "NOT EXISTS (SELECT 1 FROM rehab_order_void v WHERE v.his_order_id=t.source_id)"
                         + ")")
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 300), 1000))
        # 关联出治疗计划名：assessment 类待办 source_id 是 assessment_id（经 rehab_assessment.plan_id），
        # plan/assignment/order 类直接是 plan_id；两种口径都取 item_name，供前端展示"哪个治疗计划"。
        return self._db.query_all(
            "SELECT t.*, v.patient_name, v.dept_name, v.ward_name, v.bed_no, "
            "v.gender, v.age, COALESCE(pa.item_name, pp.item_name, '') AS plan_name FROM rehab_task t "
            "LEFT JOIN rehab_visit v ON t.visit_no=v.visit_no "
            "LEFT JOIN rehab_assessment a ON t.source_type='assessment' AND a.assessment_id=CAST(t.source_id AS UNSIGNED) "
            "LEFT JOIN rehab_care_plan pa ON pa.plan_id=a.plan_id "
            "LEFT JOIN rehab_care_plan pp ON pp.plan_id=CAST(t.source_id AS UNSIGNED)" + clause +
            " ORDER BY CASE t.status WHEN 'overdue' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END, "
            "t.due_at ASC, t.task_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    def close_task(self, task_id: int, *, operator: str) -> dict[str, Any]:
        row = self._db.query_one("SELECT * FROM rehab_task WHERE task_id=%s", (int(task_id),))
        if not row:
            raise ClinicalError("待办不存在")
        now = _now()
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_task SET status='done', finished_at=%s WHERE task_id=%s",
                (now, int(task_id)),
            )
            self._log(
                cur, operator=operator, action=cfg.ACTION_TASK_CLOSE, target_type="task",
                target_key=str(task_id), summary=f"完成待办 {row.get('type','')}",
                before={"status": row.get("status")}, after={"status": "done"},
            )
        return {"task_id": int(task_id), "status": "done"}

    # ==================================================================
    # 分配 rehab_assignment / rehab_swap_request
    # ==================================================================
    def upsert_assignment(self, item: Mapping[str, Any], *, operator: str) -> int:
        assign_date = item.get("assign_date")
        staff_id = _as_int(item.get("staff_id"))
        slot = str(item.get("slot") or "AM")
        patient_id = str(item.get("patient_id") or "")
        with self._db.transaction() as cur:
            # 同一天+人+半天，一个患者一条（按患者幂等）
            cur.execute(
                "SELECT assign_id FROM rehab_assignment WHERE assign_date=%s AND staff_id=%s "
                "AND slot=%s AND patient_id=%s LIMIT 1",
                (assign_date, staff_id, slot, patient_id),
            )
            row = cur.fetchone()
            if row:
                aid = int(row["assign_id"])
                cur.execute(
                    "UPDATE rehab_assignment SET plan_id=%s, role=%s, source=%s, score=%s, "
                    "start_status=%s WHERE assign_id=%s",
                    (
                        _as_int(item.get("plan_id")) or None, str(item.get("role") or ""),
                        str(item.get("source") or "auto"), float(item.get("score") or 0),
                        str(item.get("start_status") or "未开始"), aid,
                    ),
                )
                return aid
            cur.execute(
                "INSERT INTO rehab_assignment (assign_date, slot, patient_id, visit_no, plan_id, "
                "staff_id, role, source, score, start_status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    assign_date, slot, patient_id, str(item.get("visit_no") or ""),
                    _as_int(item.get("plan_id")) or None, staff_id, str(item.get("role") or ""),
                    str(item.get("source") or "auto"), float(item.get("score") or 0),
                    str(item.get("start_status") or "未开始"),
                ),
            )
            aid = int(cur.lastrowid)
            self._log(
                cur, operator=operator, action=cfg.ACTION_ASSIGNMENT_UPSERT,
                target_type="assignment", target_key=str(aid),
                summary=f"分配 {assign_date} {slot} 患者 {patient_id} → 员工 {staff_id}",
                after={"assign_id": aid},
            )
            return aid

    def list_assignments(
        self, *, assign_date: str | None = None, staff_id: int | None = None,
        patient_id: str | None = None, limit: int = 1000,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if assign_date:
            where.append("a.assign_date = %s")
            params.append(str(assign_date))
        if staff_id is not None:
            where.append("a.staff_id = %s")
            params.append(int(staff_id))
        if patient_id:
            where.append("a.patient_id = %s")
            params.append(str(patient_id))
        clause = " WHERE " + " AND ".join(where) if where else ""
        # 管理端列表：带员工姓名与患者就诊信息，便于阅读（沿用已建索引，字段均可空兜底）。
        n = max(1, min(int(limit or 1000), 3000))
        return self._db.query_all(
            "SELECT a.*, s.staff_name, v.patient_name, v.dept_name, v.ward_name, v.bed_no, "
            "p.item_name FROM rehab_assignment a "
            "LEFT JOIN rehab_staff s ON a.staff_id=s.staff_id "
            "LEFT JOIN rehab_visit v ON a.visit_no=v.visit_no "
            "LEFT JOIN rehab_care_plan p ON a.plan_id=p.plan_id" + clause +
            " ORDER BY a.slot, a.staff_id, a.assign_id LIMIT %s",
            tuple(params) + (n,),
        )

    def create_swap(self, item: Mapping[str, Any], *, operator: str) -> int:
        """发起调换：仅允许未开始任务（R10，校验在 service 层做）。"""
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_swap_request (assign_date, from_staff, to_staff, assign_ids, "
                "status, created_by) VALUES (%s,%s,%s,%s,'pending',%s)",
                (
                    item.get("assign_date"), _as_int(item.get("from_staff")),
                    _as_int(item.get("to_staff")), str(item.get("assign_ids") or ""),
                    str(operator),
                ),
            )
            sid = int(cur.lastrowid)
            self._log(
                cur, operator=operator, action=cfg.ACTION_SWAP_REQUEST, target_type="swap",
                target_key=str(sid), summary=f"发起调换 {item.get('assign_date','')}",
                after={"swap_id": sid},
            )
        return sid

    def list_swaps(self, *, assign_date: str | None = None, status: str | None = None,
                   to_staff: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if assign_date:
            where.append("w.assign_date = %s")
            params.append(str(assign_date))
        if status:
            where.append("w.status = %s")
            params.append(str(status))
        if to_staff is not None:
            where.append("w.to_staff = %s")
            params.append(int(to_staff))
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 200), 500))
        return self._db.query_all(
            "SELECT w.*, sf.staff_name AS from_name, st.staff_name AS to_name "
            "FROM rehab_swap_request w "
            "LEFT JOIN rehab_staff sf ON w.from_staff=sf.staff_id "
            "LEFT JOIN rehab_staff st ON w.to_staff=st.staff_id" + clause +
            " ORDER BY w.created_at DESC, w.swap_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    def decide_swap(self, swap_id: int, agree: bool, *, operator: str) -> dict[str, Any]:
        """接收人同意/拒绝：同意时条件更新保证并发安全，原子换派 assign。"""
        row = self._db.query_one(
            "SELECT * FROM rehab_swap_request WHERE swap_id=%s", (int(swap_id),)
        )
        if not row:
            raise ClinicalError("调换申请不存在")
        if str(row.get("status")) != "pending":
            raise ClinicalError("该调换申请已处理")
        now = _now()
        with self._db.transaction() as cur:
            status = "accepted" if agree else "rejected"
            # 条件更新：只有仍为 pending 才生效（防并发重复处理）
            cur.execute(
                "UPDATE rehab_swap_request SET status=%s, decided_at=%s "
                "WHERE swap_id=%s AND status='pending'",
                (status, now, int(swap_id)),
            )
            if cur.rowcount != 1:
                raise ClinicalError("该调换申请已被其他人处理")
            moved = 0
            if agree:
                # 未开始任务才可换派（再次校验，防发起后任务已开始）
                assign_ids = [x.strip() for x in str(row.get("assign_ids") or "").split(",") if x.strip().isdigit()]
                if assign_ids:
                    marks = ",".join(["%s"] * len(assign_ids))
                    cur.execute(
                        f"UPDATE rehab_assignment SET staff_id=%s, source='swap' "
                        f"WHERE assign_id IN ({marks}) AND start_status='未开始' AND assign_date=%s",
                        (int(row["to_staff"]),) + tuple(int(x) for x in assign_ids) + (row["assign_date"],),
                    )
                    moved = cur.rowcount
            # 关闭 swap_request 待办
            cur.execute(
                "UPDATE rehab_task SET status='done', finished_at=%s "
                "WHERE type='swap_request' AND source_type='swap' AND source_id=%s "
                "AND status IN ('todo','doing')",
                (now, str(swap_id)),
            )
            self._log(
                cur, operator=operator, action=cfg.ACTION_SWAP_DECIDE, target_type="swap",
                target_key=str(swap_id), summary=f"调换{'同意' if agree else '拒绝'}（换派 {moved} 条）",
                before={"status": "pending"}, after={"status": status, "moved": moved},
            )
        return {"swap_id": int(swap_id), "status": status, "moved": moved}

    # ==================================================================
    # 签名 rehab_sign_log
    # ==================================================================
    def add_sign(self, item: Mapping[str, Any], *, operator: str, action: str) -> int:
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_sign_log (biz_type, biz_id, signer_type, user_id, user_name, "
                "user_title, sign_img, sign_data, sign_time) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    str(item.get("biz_type") or ""), str(item.get("biz_id") or ""),
                    str(item.get("signer_type") or ""), str(item.get("user_id") or ""),
                    str(item.get("user_name") or ""), str(item.get("user_title") or ""),
                    str(item.get("sign_img") or ""), _dump(item.get("sign_data")),
                    item.get("sign_time") or _now(),
                ),
            )
            sid = int(cur.lastrowid)
            self._log(
                cur, operator=operator, action=action, target_type="sign_log",
                target_key=str(sid),
                summary=f"{'医生' if item.get('signer_type')=='doctor' else '患者'}签名 "
                        f"{item.get('biz_type','')}#{item.get('biz_id','')}",
                after={"sign_id": sid},
            )
        return sid

    def list_signs(self, *, biz_type: str | None = None, biz_id: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if biz_type:
            where.append("biz_type = %s")
            params.append(str(biz_type))
        if biz_id:
            where.append("biz_id = %s")
            params.append(str(biz_id))
        clause = " WHERE " + " AND ".join(where) if where else ""
        n = max(1, min(int(limit or 100), 500))
        return self._db.query_all(
            "SELECT sign_id, biz_type, biz_id, signer_type, user_id, user_name, user_title, "
            "sign_img, sign_data, sign_time FROM rehab_sign_log" + clause +
            " ORDER BY sign_time DESC, sign_id DESC LIMIT %s",
            tuple(params) + (n,),
        )

    # ==================================================================
    # 工作台聚合（康复工单页）：统计卡 + 当日/近3天待治疗列表
    # ==================================================================
    def workbench_stats(self, *, staff_id: int, today: str) -> dict[str, Any]:
        """个人维度统计：未完成待办数、待本人确认的调班数、剩余年假/调休天数。

        全部参数化查询；年假剩余 = 当年额度 - 已排年假半天数/2；
        调休剩余 = 有效期内未使用半天数/2。均为函数内局部变量，多 worker 安全。
        """
        sid = int(staff_id)
        day = str(today)[:10]
        year = day[:4]
        staff = self._db.query_one(
            "SELECT staff_name, annual_leave_days FROM rehab_staff WHERE staff_id=%s", (sid,)
        )
        staff_name = str(staff.get("staff_name") or "") if staff else ""
        # rehab_task.assignee 存人名（user_name），调班 to_staff 存 staff_id
        todo = self._db.query_one(
            "SELECT COUNT(*) AS n FROM rehab_task "
            "WHERE assignee=%s AND status IN ('todo','doing','overdue')",
            (staff_name,),
        )
        swaps = self._db.query_one(
            "SELECT COUNT(*) AS n FROM rehab_swap_request "
            "WHERE to_staff=%s AND status='pending'",
            (sid,),
        )
        annual_days = int(staff.get("annual_leave_days") or 0) if staff else 0
        annual_used = self._db.query_one(
            "SELECT COUNT(*) AS n FROM rehab_schedule "
            "WHERE staff_id=%s AND slot_type='annual_leave' AND cal_date BETWEEN %s AND %s",
            (sid, f"{year}-01-01", f"{year}-12-31"),
        )
        annual_left = max(0.0, annual_days - int(annual_used.get("n") or 0) / 2)
        comp = self._db.query_one(
            "SELECT COALESCE(SUM(remaining_half_days),0) AS n FROM rehab_comp_credit "
            "WHERE staff_id=%s AND %s BETWEEN valid_from AND valid_until",
            (sid, day),
        )
        comp_left = int(comp.get("n") or 0) / 2
        return {
            "staff_name": staff_name,
            "todo": int(todo.get("n") or 0),
            "swap_pending": int(swaps.get("n") or 0),
            "annual_leave_days": round(annual_left, 1),
            "comp_leave_days": round(comp_left, 1),
        }

    def workbench_treatment(self, *, staff_id: int, start_date: str,
                            end_date: str) -> list[dict[str, Any]]:
        """个人维度待治疗列表（日期区间）：每条带是否已治疗/治疗记录是否写/评估单是否写。

        判定口径（全部以数据事实为准，不臆造）：
        - treated：该分配 start_status='已执行'，或区间内存在同 visit_no+医嘱 的治疗流水；
        - treat_record：区间内治疗流水带 form_record_id（已生成治疗记录单文书）；
        - assess_done：该 visit_no 存在 status in ('submitted','signed') 的评定单。
        """
        sid = int(staff_id)
        assigns = self._db.query_all(
            "SELECT a.assign_id, a.assign_date, a.slot, a.patient_id, a.visit_no, "
            "a.plan_id, a.role, a.source, a.start_status, "
            "p.item_name, p.his_order_id, p.status AS plan_status, "
            "v.patient_name, v.dept_name, v.ward_name, v.bed_no, v.gender, v.age "
            "FROM rehab_assignment a LEFT JOIN rehab_care_plan p ON a.plan_id=p.plan_id "
            "LEFT JOIN rehab_visit v ON a.visit_no=v.visit_no "
            "WHERE a.staff_id=%s AND a.assign_date BETWEEN %s AND %s "
            "ORDER BY a.assign_date DESC, FIELD(a.slot,'AM','PM'), a.assign_id",
            (sid, str(start_date)[:10], str(end_date)[:10]),
        )
        if not assigns:
            return []
        visits = sorted({str(a.get("visit_no") or "") for a in assigns if a.get("visit_no")})
        # 一次查区间内全部治疗流水（按 visit+医嘱+日期 建索引键）
        logs: dict[tuple[str, str, str], dict[str, Any]] = {}
        if visits:
            ph = ",".join(["%s"] * len(visits))
            rows = self._db.query_all(
                f"SELECT visit_no, his_order_id, treat_date, form_record_id, source "
                f"FROM rehab_treatment_log WHERE visit_no IN ({ph}) "
                f"AND treat_date BETWEEN %s AND %s",
                tuple(visits) + (str(start_date)[:10], str(end_date)[:10]),
            )
            for r in rows:
                key = (str(r.get("visit_no") or ""), str(r.get("his_order_id") or ""),
                       str(r.get("treat_date") or "")[:10])
                logs[key] = r
        # 一次查已提交/已签名的评定单 visit 集合
        assessed: set[str] = set()
        if visits:
            ph = ",".join(["%s"] * len(visits))
            rows = self._db.query_all(
                f"SELECT DISTINCT visit_no FROM rehab_assessment "
                f"WHERE visit_no IN ({ph}) AND status IN ('submitted','signed')",
                tuple(visits),
            )
            assessed = {str(r.get("visit_no") or "") for r in rows}
        result: list[dict[str, Any]] = []
        for a in assigns:
            visit = str(a.get("visit_no") or "")
            order = str(a.get("his_order_id") or "")
            day = str(a.get("assign_date") or "")[:10]
            log = logs.get((visit, order, day))
            has_log = log is not None
            treated = str(a.get("start_status") or "") == "已执行" or has_log
            result.append({
                "assign_id": int(a["assign_id"]),
                "assign_date": day,
                "slot": str(a.get("slot") or ""),
                "slot_label": "上午" if str(a.get("slot") or "") == "AM" else "下午",
                "patient_id": str(a.get("patient_id") or ""),
                "visit_no": visit,
                "patient_name": str(a.get("patient_name") or ""),
                "dept_name": str(a.get("dept_name") or ""),
                "ward_name": str(a.get("ward_name") or ""),
                "bed_no": str(a.get("bed_no") or ""),
                "gender": str(a.get("gender") or ""),
                "age": str(a.get("age") or ""),
                "plan_id": a.get("plan_id"),
                "his_order_id": str(a.get("his_order_id") or ""),
                "item_name": str(a.get("item_name") or ""),
                "role": str(a.get("role") or ""),
                "source": str(a.get("source") or ""),
                "start_status": str(a.get("start_status") or ""),
                "treated": bool(treated),
                "treat_record": bool(log and log.get("form_record_id")),
                "assess_done": visit in assessed,
            })
        return result

    # ==================================================================
    # 医嘱软作废 rehab_order_void（2026-12-21 新增）
    # 只登记作废意图，不改动任何现有业务表；历史数据保留只读，查询层统一排除。
    # ==================================================================
    def ensure_void_schema(self) -> None:
        """幂等创建作废登记表（首用时自举，避免手工执行 DDL）。"""
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS rehab_order_void ("
            "void_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT, "
            "his_order_id VARCHAR(64) NOT NULL, "
            "patient_id VARCHAR(64) NOT NULL DEFAULT '', "
            "visit_no VARCHAR(64) NOT NULL DEFAULT '', "
            "item_code VARCHAR(64) NOT NULL DEFAULT '', "
            "item_name VARCHAR(128) NOT NULL DEFAULT '', "
            "reason VARCHAR(255) NOT NULL DEFAULT '', "
            "operator VARCHAR(64) NOT NULL DEFAULT '', "
            "voided_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (void_id), UNIQUE KEY uk_rehab_order_void (his_order_id), "
            "KEY idx_rehab_order_void_patient (patient_id), "
            "KEY idx_rehab_order_void_visit (visit_no)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )

    def void_order(self, *, his_order_id: str, reason: str = "", operator: str) -> dict[str, Any]:
        """按单条医嘱登记作废（幂等）。已作废则直接返回现有记录。"""
        oid = str(his_order_id or "").strip()
        if not oid:
            raise ClinicalError("his_order_id 不能为空")
        existing = self.get_void(oid)
        if existing:
            return existing
        order = self._db.query_one(
            "SELECT patient_id, visit_no, item_code, item_name FROM rehab_order "
            "WHERE his_order_id=%s ORDER BY his_version DESC LIMIT 1", (oid,),
        ) or {}
        now = _now()
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_order_void "
                "(his_order_id, patient_id, visit_no, item_code, item_name, reason, operator, voided_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (oid, str(order.get("patient_id") or ""), str(order.get("visit_no") or ""),
                 str(order.get("item_code") or ""), str(order.get("item_name") or ""),
                 str(reason or "")[:255], operator, now),
            )
            self._log(cur, operator=operator, action="order_void", target_type="rehab_order",
                      target_key=oid, summary="作废医嘱：" + str(order.get("item_name") or oid),
                      before={}, after={"reason": str(reason or ""), "voided_at": now})
        return self.get_void(oid) or {}

    def restore_order(self, *, his_order_id: str, operator: str) -> dict[str, Any]:
        """恢复（撤销作废）：删除登记行，历史数据从未被改动，直接恢复可见。"""
        oid = str(his_order_id or "").strip()
        if not oid:
            raise ClinicalError("his_order_id 不能为空")
        with self._db.transaction() as cur:
            cur.execute("DELETE FROM rehab_order_void WHERE his_order_id=%s", (oid,))
            self._log(cur, operator=operator, action="order_restore", target_type="rehab_order",
                      target_key=oid, summary="恢复医嘱", before={"voided": True}, after={"voided": False})
        return {"his_order_id": oid, "voided": False}

    def get_void(self, his_order_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT void_id, his_order_id, patient_id, visit_no, item_code, item_name, "
            "reason, operator, voided_at FROM rehab_order_void WHERE his_order_id=%s",
            (str(his_order_id or ""),),
        )
        return dict(row) if row else None

    def list_voids(self, *, patient_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where, params = "", []
        if patient_id:
            where = " WHERE patient_id=%s"
            params.append(str(patient_id))
        n = max(1, min(int(limit or 200), 1000))
        return self._db.query_all(
            "SELECT void_id, his_order_id, patient_id, visit_no, item_code, item_name, "
            "reason, operator, voided_at FROM rehab_order_void" + where +
            " ORDER BY voided_at DESC LIMIT %s", tuple(params) + (n,),
        )

    @staticmethod
    def void_filter_sql(alias: str = "") -> str:
        """返回可拼入 WHERE 的排除条件：该行关联的医嘱不在作废登记表中。"""
        a = (alias + ".") if alias else ""
        return ("NOT EXISTS (SELECT 1 FROM rehab_order_void v WHERE v.his_order_id = " + a + "his_order_id)")

    @staticmethod
    def void_plan_filter_sql(plan_expr: str) -> str:
        """按 plan_id 表达式排除作废医嘱关联的对象（用于 task/assessment）。"""
        return ("NOT EXISTS (SELECT 1 FROM rehab_order_void v "
                "JOIN rehab_care_plan vp ON vp.his_order_id=v.his_order_id "
                "WHERE vp.plan_id = " + plan_expr + ")")

    def voided_order_ids(self) -> set[str]:
        rows = self._db.query_all("SELECT his_order_id FROM rehab_order_void")
        return {str(r.get("his_order_id") or "") for r in rows}

