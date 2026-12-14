"""康复文书模板/填单持久化层：唯一 DB 入口 core.db.Database，全部 SQL 参数化。

模板按 sheet_code + version 存储：未发布草稿就地覆盖同一版本（多次编辑不升版），
发布后再次载入编辑才产生新版本，已发布行不可变、旧记录仍按原版本渲染；
填写值按 session + template + revision 存储，提交后只读，修订产生新 revision。
所有写操作与审计在同一事务内完成。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ....core.db import Database, DatabaseError
from ..store import RehabStore
from . import schema as sc


class FormError(RuntimeError):
    """文书业务错误。"""


_TEMPLATE_COLUMNS = (
    "group_code", "sheet_code", "name", "version", "status", "schema_json",
    "source_hash", "created_by", "remark", "published_at",
)
_RECORD_COLUMNS = (
    "session_id", "template_id", "values_json", "form_version", "status",
    "revision", "updated_by",
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class FormStore:
    """只持有 Database 引用；不缓存业务数据，多 worker 安全。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    def is_admin(self, operator: str) -> bool:
        return RehabStore(self._db).is_admin(operator)

    # ---- 模板 ----

    def list_groups(self) -> list[dict[str, Any]]:
        return self._db.query_all(
            "SELECT group_code, group_name, enabled FROM rehab_form_group "
            "WHERE enabled = 1 ORDER BY group_code"
        )

    def list_templates(
        self,
        group_code: str | None = None,
        status: str | None = None,
        *,
        include_schema: bool = False,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if not include_deleted:
            where.append("deleted = 0")
        if group_code:
            where.append("group_code = %s")
            params.append(str(group_code))
        if status:
            where.append("status = %s")
            params.append(str(status))
        clause = " WHERE " + " AND ".join(where) if where else ""
        columns = (
            "template_id, group_code, sheet_code, name, version, status, source_hash, "
            "created_by, remark, published_at, deleted, deleted_at, deleted_by, created_at, updated_at, "
            "schema_json"
        )
        rows = self._db.query_all(
            f"SELECT {columns} FROM rehab_form_template{clause} "
            f"ORDER BY sheet_code, version DESC",
            tuple(params),
        )
        result = []
        for row in rows:
            item = dict(row)
            parsed = _load(item.pop("schema_json", None), {})
            # 前端据此区分「复杂评估单」与「简单记录单」，无需额外请求 schema
            item["kind"] = (parsed.get("sheet") or {}).get("kind") or sc.SHEET_ASSESSMENT
            if include_schema:
                item["schema"] = parsed
            result.append(item)
        return result

    def get_template(
        self,
        *,
        template_id: int | None = None,
        sheet_code: str | None = None,
        version: int | None = None,
        published_only: bool = False,
        include_deleted: bool = False,
    ) -> dict[str, Any] | None:
        where: list[str] = []
        params: list[Any] = []
        if not include_deleted:
            where.append("deleted = 0")
        if template_id:
            where.append("template_id = %s")
            params.append(int(template_id))
        if sheet_code:
            where.append("sheet_code = %s")
            params.append(str(sheet_code))
        if version:
            where.append("version = %s")
            params.append(int(version))
        if published_only:
            where.append("status = %s")
            params.append(sc.STATUS_PUBLISHED)
        if not where:
            return None
        clause = " WHERE " + " AND ".join(where)
        row = self._db.query_one(
            "SELECT template_id, group_code, sheet_code, name, version, status, "
            "schema_json, source_hash, created_by, remark, published_at, "
            "deleted, deleted_at, deleted_by, created_at, updated_at "
            "FROM rehab_form_template" + clause + " ORDER BY version DESC LIMIT 1",
            tuple(params),
        )
        if not row:
            return None
        item = dict(row)
        item["schema"] = _load(item.pop("schema_json"), {})
        return item

    def save_template(self, raw: Any, operator: str, source_hash: str = "", remark: str = "") -> dict[str, Any]:
        template = sc.validate_template(raw)
        sheet_code = template["sheet"]["code"]
        # 同一单子的未发布草稿就地覆盖，不升版本；只有没有任何草稿时才 MAX+1 新建。
        # 这样发布后再次载入编辑才会产生新版本（已发布行不可变，旧记录按原版本渲染）。
        # 已软删除的草稿不能复用：否则保存后仍是 deleted 行，发布时 get_template 查不到，
        # 用户会看到「已保存草稿」再点发布却报「模板不存在」。
        draft = self._db.query_one(
            "SELECT template_id, version FROM rehab_form_template "
            "WHERE sheet_code = %s AND status = %s AND deleted = 0 "
            "ORDER BY version DESC LIMIT 1",
            (sheet_code, sc.STATUS_DRAFT),
        )
        with self._db.transaction() as cur:
            if draft:
                template_id = int(draft["template_id"])
                version = int(draft["version"])
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, schema_json = %s, "
                    "source_hash = %s, created_by = %s, remark = %s, "
                    "deleted = 0, deleted_at = NULL, deleted_by = '' "
                    "WHERE template_id = %s",
                    (
                        template["sheet"]["name"],
                        _dump(template),
                        str(source_hash or "")[:64],
                        str(operator or "")[:64],
                        str(remark or "")[:255],
                        template_id,
                    ),
                )
                action_note = "覆盖草稿"
            else:
                row = self._db.query_one(
                    "SELECT MAX(version) AS v FROM rehab_form_template WHERE sheet_code = %s",
                    (sheet_code,),
                )
                version = int((row or {}).get("v") or 0) + 1
                values = (
                    str(template.get("group_code") or "rehab_forms"),
                    sheet_code,
                    template["sheet"]["name"],
                    version,
                    sc.STATUS_DRAFT,
                    _dump(template),
                    str(source_hash or "")[:64],
                    str(operator or "")[:64],
                    str(remark or "")[:255],
                    None,
                )
                cur.execute(
                    f"INSERT INTO rehab_form_template ({', '.join(_TEMPLATE_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_TEMPLATE_COLUMNS))})",
                    values,
                )
                template_id = int(cur.lastrowid)
                action_note = "新建草稿"
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_SAVE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{sheet_code}#v{version}",
                summary=f"{action_note} {template['sheet']['name']} v{version}，字段 {sc.field_count(template)} 个",
                after={"template_id": template_id, "version": version, "fields": sc.field_count(template)},
            )
        # 返回体自带关键字段，避免回查失败时前端提示 undefined。
        item = self.get_template(template_id=template_id) or {}
        item.setdefault("template_id", template_id)
        item.setdefault("group_code", str(template.get("group_code") or "rehab_forms"))
        item.setdefault("sheet_code", sheet_code)
        item.setdefault("name", template["sheet"]["name"])
        item.setdefault("version", version)
        item.setdefault("status", sc.STATUS_DRAFT)
        item.setdefault("schema", template)
        return item

    def publish_template(self, template_id: int, operator: str) -> dict[str, Any]:
        item = self.get_template(template_id=template_id)
        if not item:
            removed = self.get_template(template_id=template_id, include_deleted=True)
            if removed and removed.get("deleted"):
                raise FormError("模板已删除，请先恢复再发布")
            raise FormError("模板不存在")
        if item["status"] != sc.STATUS_DRAFT:
            raise FormError("只有草稿模板可以发布")
        template = sc.validate_template(item["schema"])
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_template SET status = %s, published_at = %s "
                "WHERE template_id = %s",
                (sc.STATUS_PUBLISHED, _now(), int(template_id)),
            )
            cur.execute(
                "UPDATE rehab_form_template SET status = %s "
                "WHERE sheet_code = %s AND status = %s AND template_id <> %s",
                (sc.STATUS_DEPRECATED, item["sheet_code"], sc.STATUS_PUBLISHED, int(template_id)),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_PUBLISH,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{item['sheet_code']}#v{item['version']}",
                summary=f"发布模板 {item['name']} v{item['version']}，字段 {sc.field_count(template)} 个",
                after={"template_id": int(template_id), "status": sc.STATUS_PUBLISHED},
            )
        return self.get_template(template_id=template_id) or {}

    def save_log_template(self, raw: Any, operator: str, source_hash: str = "") -> dict[str, Any]:
        """简单记录单：结构固定、始终已发布，重复导入同一 docx 只更新内容不升版本。

        不经过设计器草稿/发布流程，用户侧看不到模板版本；历史记录按 form_version=1 仍可渲染。
        """
        template = sc.validate_template(raw)
        if template["sheet"]["kind"] != sc.SHEET_LOG:
            raise FormError("不是简单记录单")
        sheet_code = template["sheet"]["code"]
        existing = self._db.query_one(
            "SELECT template_id, version FROM rehab_form_template "
            "WHERE sheet_code = %s AND status = %s AND deleted = 0 ORDER BY version DESC LIMIT 1",
            (sheet_code, sc.STATUS_PUBLISHED),
        )
        with self._db.transaction() as cur:
            if existing:
                template_id = int(existing["template_id"])
                version = int(existing["version"])
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, schema_json = %s, source_hash = %s, "
                    "updated_at = %s WHERE template_id = %s",
                    (
                        template["sheet"]["name"], _dump(template),
                        str(source_hash or "")[:64], _now(), template_id,
                    ),
                )
                action = "更新"
            else:
                version = 1
                cur.execute(
                    f"INSERT INTO rehab_form_template ({', '.join(_TEMPLATE_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_TEMPLATE_COLUMNS))})",
                    (
                        str(template.get("group_code") or "rehab_forms"),
                        sheet_code, template["sheet"]["name"], version, sc.STATUS_PUBLISHED,
                        _dump(template), str(source_hash or "")[:64], str(operator or "")[:64],
                        "简单记录单（按日期追加行）", _now(),
                    ),
                )
                template_id = int(cur.lastrowid)
                action = "新建"
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_LOG_IMPORT,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{sheet_code}#v{version}",
                summary=f"{action}简单记录单 {template['sheet']['name']} v{version}",
                after={"template_id": template_id, "version": version, "kind": sc.SHEET_LOG},
            )
        item = self.get_template(template_id=template_id) or {}
        item.setdefault("template_id", template_id)
        item.setdefault("sheet_code", sheet_code)
        item.setdefault("name", template["sheet"]["name"])
        item.setdefault("version", version)
        item.setdefault("status", sc.STATUS_PUBLISHED)
        item.setdefault("kind", sc.SHEET_LOG)
        item.setdefault("schema", template)
        return item

    def update_template(
        self,
        template_id: int,
        operator: str,
        name: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """就地更新模板展示元数据（名称/备注），不新增版本、不改 schema 结构。

        名称同步写入 schema_json.sheet.name，保证再次载入编辑时显示一致；
        历史版本行不变，旧记录仍按原 form_version 渲染。
        """
        item = self.get_template(template_id=template_id)
        if not item:
            raise FormError("模板不存在")
        new_name = str(name or "").strip()[:128]
        new_remark = str(remark or "").strip()[:255]
        if not new_name and not new_remark:
            raise FormError("名称或备注至少填写一项")
        new_name = new_name or str(item.get("name") or "").strip()
        schema_json = item.get("schema")
        if new_name and isinstance(schema_json, dict) and isinstance(schema_json.get("sheet"), dict):
            updated = dict(schema_json)
            sheet = dict(updated["sheet"])
            sheet["name"] = new_name
            updated["sheet"] = sheet
            schema_value: Any = _dump(updated)
        else:
            schema_value = None
        with self._db.transaction() as cur:
            if schema_value is not None:
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, remark = %s, schema_json = %s "
                    "WHERE template_id = %s",
                    (new_name, new_remark, schema_value, int(template_id)),
                )
            else:
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, remark = %s WHERE template_id = %s",
                    (new_name, new_remark, int(template_id)),
                )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_UPDATE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{item['sheet_code']}#v{item['version']}",
                summary=f"修改模板元数据 {item['sheet_code']} → {new_name}",
                after={"template_id": int(template_id), "name": new_name, "remark": new_remark},
            )
        return self.get_template(template_id=template_id) or {}

    def delete_template(self, template_id: int, operator: str) -> dict[str, Any]:
        """软删除：标记 deleted=1，列表与填单不可见，数据保留可恢复；历史记录按 form_version 仍可渲染。"""
        item = self.get_template(template_id=template_id, include_deleted=True)
        if not item:
            raise FormError("模板不存在")
        if item.get("deleted"):
            raise FormError("模板已删除")
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_template SET deleted = 1, deleted_at = %s, deleted_by = %s "
                "WHERE template_id = %s",
                (_now(), str(operator or "")[:64], int(template_id)),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_DELETE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{item['sheet_code']}#v{item['version']}",
                summary=f"软删除模板 {item['name']} v{item['version']}",
                after={"template_id": int(template_id), "deleted": 1},
            )
        return {"template_id": int(template_id), "deleted": 1}

    def restore_template(self, template_id: int, operator: str) -> dict[str, Any]:
        """恢复软删除：deleted=0，重新出现在列表与填单下拉。"""
        item = self.get_template(template_id=template_id, include_deleted=True)
        if not item:
            raise FormError("模板不存在")
        if not item.get("deleted"):
            raise FormError("模板未删除，无需恢复")
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_template SET deleted = 0, deleted_at = NULL, deleted_by = '' "
                "WHERE template_id = %s",
                (int(template_id),),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_RESTORE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{item['sheet_code']}#v{item['version']}",
                summary=f"恢复模板 {item['name']} v{item['version']}",
                after={"template_id": int(template_id), "deleted": 0},
            )
        return {"template_id": int(template_id), "deleted": 0}

    # ---- 就诊会话与填写记录 ----

    def create_session(self, patient_id: str, visit_no: str, stage: str, operator: str) -> dict[str, Any]:
        values = (
            str(patient_id or "").strip()[:64],
            str(visit_no or "").strip()[:64],
            str(stage or "").strip()[:32],
            str(operator or "")[:64],
        )
        if not values[0]:
            raise FormError("patient_id 不能为空")
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_form_session (patient_id, visit_no, stage, created_by) "
                "VALUES (%s, %s, %s, %s)",
                values,
            )
            session_id = int(cur.lastrowid)
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_SESSION_CREATE,
                target_type=sc.LOG_TARGET_SESSION,
                target_key=str(session_id),
                summary=f"新建填单会话 患者 {values[0]} 就诊 {values[1] or '-'}",
                after={"session_id": session_id, "patient_id": values[0]},
            )
        return self.get_session(session_id) or {}

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT session_id, patient_id, visit_no, stage, status, created_by, created_at "
            "FROM rehab_form_session WHERE session_id = %s",
            (int(session_id),),
        )
        if not row:
            return None
        item = dict(row)
        item["records"] = self.list_records(int(session_id))
        return item

    def find_sessions(self, patient_id: str, visit_no: str = "") -> list[dict[str, Any]]:
        where = "patient_id = %s"
        params: list[Any] = [str(patient_id)]
        if visit_no:
            where += " AND visit_no = %s"
            params.append(str(visit_no))
        return self._db.query_all(
            "SELECT session_id, patient_id, visit_no, stage, status, created_by, created_at "
            "FROM rehab_form_session WHERE " + where + " ORDER BY session_id DESC LIMIT 50",
            tuple(params),
        )

    def list_records(self, session_id: int) -> list[dict[str, Any]]:
        rows = self._db.query_all(
            "SELECT r.record_id, r.session_id, r.template_id, r.values_json, r.form_version, "
            "r.status, r.revision, r.updated_by, r.created_at, r.updated_at, r.submitted_at, "
            "t.sheet_code, t.name FROM rehab_form_record r "
            "LEFT JOIN rehab_form_template t ON t.template_id = r.template_id "
            "WHERE r.session_id = %s ORDER BY r.template_id, r.revision DESC",
            (int(session_id),),
        )
        result = []
        for row in rows:
            item = dict(row)
            item["values"] = _load(item.pop("values_json"), {})
            result.append(item)
        return result

    def get_record(self, record_id: int) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT record_id, session_id, template_id, values_json, form_version, status, "
            "revision, updated_by, created_at, updated_at, submitted_at "
            "FROM rehab_form_record WHERE record_id = %s",
            (int(record_id),),
        )
        if not row:
            return None
        item = dict(row)
        item["values"] = _load(item.pop("values_json"), {})
        return item

    def list_history(
        self, patient_id: str, template_id: int | None = None
    ) -> list[dict[str, Any]]:
        """在线填单查看历史：按患者聚合跨会话、跨版本的填写记录，按更新时间倒序。

        每条记录带会话信息（就诊号/阶段）与模板版本，前端按需取对应版本 schema 原样渲染。
        """
        pid = str(patient_id or "").strip()
        if not pid:
            return []
        result: list[dict[str, Any]] = []
        for sess in self.find_sessions(pid):
            sid = int(sess["session_id"])
            for rec in self.list_records(sid):
                if template_id and int(rec.get("template_id") or 0) != int(template_id):
                    continue
                result.append({
                    "record_id": rec.get("record_id"),
                    "session_id": sid,
                    "visit_no": sess.get("visit_no", ""),
                    "session_stage": sess.get("stage", ""),
                    "template_id": rec.get("template_id"),
                    "sheet_code": rec.get("sheet_code", ""),
                    "name": rec.get("name", ""),
                    "form_version": rec.get("form_version"),
                    "status": rec.get("status", ""),
                    "revision": rec.get("revision", 0),
                    "updated_by": rec.get("updated_by", ""),
                    "updated_at": rec.get("updated_at", ""),
                    "submitted_at": rec.get("submitted_at"),
                    "values": rec.get("values", {}),
                })
        result.sort(
            key=lambda r: (str(r.get("updated_at") or ""), int(r.get("record_id") or 0)),
            reverse=True,
        )
        return result[:200]

    def list_history_all(self, limit: int = 100) -> list[dict[str, Any]]:
        """全局历史单子：跨患者取最近填写记录，按更新时间倒序。

        与 list_history 的字段结构保持一致，前端列表/预览逻辑可复用。
        用 SQL 参数化传入 LIMIT（禁止业务值 f-string 拼接），上限 200 防止全表扫描。
        """
        n = max(1, min(int(limit or 100), 200))
        rows = self._db.query_all(
            "SELECT r.record_id, r.session_id, r.template_id, r.values_json, r.form_version, "
            "r.status, r.revision, r.updated_by, r.created_at, r.updated_at, r.submitted_at, "
            "s.patient_id, s.visit_no, s.stage AS session_stage, "
            "t.sheet_code, t.name FROM rehab_form_record r "
            "LEFT JOIN rehab_form_session s ON s.session_id = r.session_id "
            "LEFT JOIN rehab_form_template t ON t.template_id = r.template_id "
            "ORDER BY r.updated_at DESC LIMIT %s",
            (n,),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["values"] = _load(item.pop("values_json"), {})
            result.append(item)
        return result

    def save_record(
        self,
        session_id: int,
        template_id: int,
        values: Any,
        operator: str,
    ) -> dict[str, Any]:
        if not isinstance(values, dict):
            raise FormError("values 必须是对象")
        template = self.get_template(template_id=template_id, published_only=True)
        if not template:
            raise FormError("模板不存在或未发布")
        session = self.get_session(int(session_id))
        if not session:
            raise FormError("填单会话不存在")
        latest = self._db.query_one(
            "SELECT record_id, revision, status, values_json FROM rehab_form_record "
            "WHERE session_id = %s AND template_id = %s ORDER BY revision DESC LIMIT 1",
            (int(session_id), int(template_id)),
        )
        revision = int((latest or {}).get("revision") or 0) + 1
        status = sc.RECORD_DRAFT
        # 同一张多阶段评估单（初期/中期/末期）分多次填写：新阶段保存时
        # 继承此前已填阶段的值，其他记录单仍只保存本次提交内容。
        stages = ((template.get("schema") or {}).get("sheet") or {}).get("stages") or []
        if stages:
            prior = _load((latest or {}).get("values_json"), {})
            merged = dict(prior) if isinstance(prior, dict) else {}
            merged.update(values)
            values = merged
        values_json = _dump(values)
        with self._db.transaction() as cur:
            if latest and latest["status"] == sc.RECORD_DRAFT:
                revision = int(latest["revision"])
                cur.execute(
                    "UPDATE rehab_form_record SET values_json = %s, updated_by = %s "
                    "WHERE record_id = %s",
                    (values_json, str(operator or "")[:64], int(latest["record_id"])),
                )
                record_id = int(latest["record_id"])
            else:
                cur.execute(
                    f"INSERT INTO rehab_form_record ({', '.join(_RECORD_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_RECORD_COLUMNS))})",
                    (
                        int(session_id), int(template_id), values_json, template["version"],
                        status, revision, str(operator or "")[:64],
                    ),
                )
                record_id = int(cur.lastrowid)
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_RECORD_SAVE,
                target_type=sc.LOG_TARGET_RECORD,
                target_key=f"record#{record_id}r{revision}",
                summary=f"保存填单 {template['sheet_code']} v{template['version']}，字段 {len(values)} 个",
                after={"record_id": record_id, "revision": revision, "fields": len(values)},
            )
        return self.get_record(record_id) or {}

    def submit_record(self, record_id: int, operator: str) -> dict[str, Any]:
        item = self.get_record(int(record_id))
        if not item:
            raise FormError("填单记录不存在")
        if item["status"] != sc.RECORD_DRAFT:
            raise FormError("只有草稿记录可以提交")
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_record SET status = %s, submitted_at = %s, updated_by = %s "
                "WHERE record_id = %s",
                (sc.RECORD_SUBMITTED, _now(), str(operator or "")[:64], int(record_id)),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_RECORD_SUBMIT,
                target_type=sc.LOG_TARGET_RECORD,
                target_key=f"record#{record_id}r{item['revision']}",
                summary=f"提交填单 第 {item['revision']} 版",
                after={"record_id": int(record_id), "status": sc.RECORD_SUBMITTED},
            )
        return self.get_record(int(record_id)) or {}

    # ---- 评分预设 / 收藏（全科共享） ----

    def get_preset_pref(self, pref_key: str, default: Any) -> Any:
        """读取共享预设偏好；表不存在/无记录时返回 default（兼容未执行迁移的库）。"""
        key = str(pref_key)[:64]
        try:
            row = self._db.query_one(
                "SELECT data_json FROM rehab_form_preset_pref WHERE pref_key = %s", (key,)
            )
        except DatabaseError:
            return default
        if not row:
            return default
        return _load(row.get("data_json"), default)

    def save_preset_pref(self, pref_key: str, data: Any, operator: str) -> Any:
        """幂等写入共享预设偏好；data 必须是可 JSON 序列化的 dict/list。"""
        key = str(pref_key)[:64]
        if key not in ("score_override", "favorite"):
            raise FormError("未知的预设类型")
        if not isinstance(data, (dict, list)):
            raise FormError("预设数据格式错误")
        payload = _dump(data)
        with self._db.transaction() as cur:
            cur.execute(
                "INSERT INTO rehab_form_preset_pref (pref_key, data_json, updated_by) "
                "VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE data_json = VALUES(data_json), updated_by = VALUES(updated_by)",
                (key, payload, str(operator or "")[:64]),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_PRESET_PREF_SAVE,
                target_type=sc.LOG_TARGET_PRESET,
                target_key=key,
                summary=f"更新共享评分预设 {key}",
                after={"pref_key": key},
            )
        return data

    def sign_record(self, record_id: int, operator: str) -> dict[str, Any]:
        """签名留痕：把已提交记录标记为 signed，记录签名人/时间，并同步会话状态。

        这里只做"签名状态标记 + 审计留痕"，不替代 CA 电子签名本身；
        真实 CA 签署由对接层完成后再调用本接口落状态。
        """
        item = self.get_record(int(record_id))
        if not item:
            raise FormError("填单记录不存在")
        if item["status"] == sc.RECORD_DRAFT:
            raise FormError("只有已提交的记录可以标记签名")
        if item["status"] == sc.RECORD_SIGNED:
            raise FormError("该记录已签名，无需重复操作")
        sid = int(item["session_id"])
        now = _now()
        who = str(operator or "")[:64]
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_record SET status = %s, signed_at = %s, signed_by = %s, "
                "updated_by = %s WHERE record_id = %s",
                (sc.RECORD_SIGNED, now, who, who, int(record_id)),
            )
            cur.execute(
                "UPDATE rehab_form_session SET status = %s, updated_at = %s WHERE session_id = %s",
                (sc.RECORD_SIGNED, now, sid),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_RECORD_SIGN,
                target_type=sc.LOG_TARGET_RECORD,
                target_key=f"record#{record_id}r{item['revision']}",
                summary="签名留痕",
                before={"status": item["status"]},
                after={"status": sc.RECORD_SIGNED, "signed_by": who},
            )
        return self.get_record(int(record_id)) or {}
