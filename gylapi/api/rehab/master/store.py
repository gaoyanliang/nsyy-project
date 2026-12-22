"""康复文书模板/填单持久化层：唯一 DB 入口 core.db.Database，全部 SQL 参数化。

模板按 sheet_code + version 存储：未发布草稿就地覆盖同一版本（多次编辑不升版），
发布后再次载入编辑才产生新版本，已发布行不可变、旧记录仍按原版本渲染；
填写值按 session + template + revision 存储，提交后只读，修订产生新 revision。
所有写操作与审计在同一事务内完成。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from ....core.db import Database, DatabaseError
from ..schedule.store import RehabStore
from . import schema as sc


class FormError(RuntimeError):
    """文书业务错误。"""


_TEMPLATE_COLUMNS = (
    "group_code", "template_type", "sheet_code", "name", "version", "status", "schema_json",
    "source_hash", "created_by", "remark", "published_at",
)
_RECORD_COLUMNS = (
    "session_id", "template_id", "period", "values_json", "form_version", "status",
    "revision", "updated_by",
)

# 评定时间分期的合法期别；空串表示普通单（一份记录）。
_PERIODS = frozenset({"", "initial", "mid", "final"})

# 模板类型：his=HIS docx 导入，custom=设计器新建/复制。存量库默认 his。
_TEMPLATE_TYPES = frozenset({"his", "custom"})


def _normalize_period(value: Any) -> str:
    period = str(value or "").strip()
    return period if period in _PERIODS else ""


# 单据里「评定时间」勾选框的中文标签（旧版 stages 模板没有 period_fields，靠标签识别）。
_PERIOD_LABELS = (
    ("initial", ("初期评定", "初期")),
    ("mid", ("中期评定", "中期")),
    ("final", ("末期评定", "末期")),
)


def _derive_period(values: Any, template: Any) -> str:
    """从单据填写值反推 period，兼容两类模板。

    1) period_mode=assess_time：按 sheet.period_fields 映射读取勾选值；
    2) 旧版 stages 模板：period_mode 为空、period_fields 为空，但表里仍有
       「评定时间」行，三个勾选框只有普通 label/key，按中文标签找到 key 再读值。
    没有评定时间字段的记录单等返回空串，保持普通单口径不变。
    """
    if not isinstance(values, dict):
        return ""
    schema = (template or {}).get("schema") or {}
    fields = (schema.get("sheet") or {}).get("period_fields") or {}
    if isinstance(fields, dict):
        for p in ("initial", "mid", "final"):
            key = fields.get(p)
            if key and values.get(key):
                return p
    found: dict[str, str] = {}
    for block in schema.get("blocks") or []:
        for row in block.get("rows") or []:
            for cell in row.get("cells") or []:
                for part in cell.get("parts") or []:
                    if not isinstance(part, dict) or part.get("type") != "checkbox":
                        continue
                    label = re.sub(r"\s+", "", str(part.get("label") or ""))
                    for p, names in _PERIOD_LABELS:
                        if label in names and p not in found:
                            found[p] = str(part.get("key") or "")
    for p in ("initial", "mid", "final"):
        key = found.get(p)
        if key and values.get(key):
            return p
    return ""


def _normalize_template_type(value: Any, *, source_hash: Any = "") -> str:
    """显式类型优先；未指定时按来源判定：有 source_hash=his，否则 custom。"""
    ttype = str(value or "").strip()
    if ttype in _TEMPLATE_TYPES:
        return ttype
    return "his" if str(source_hash or "").strip() else "custom"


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


_DIFF_MAX_LEN = 300  # 单个字段值写入审计时的最大字符数，超出截断并标注


def _clip_diff_value(value: Any) -> Any:
    """审计用的字段值裁剪：结构化值先序列化，过长截断，避免撑爆日志。"""
    text = value if isinstance(value, str) else _dump(value)
    if len(text) > _DIFF_MAX_LEN:
        return text[:_DIFF_MAX_LEN] + f"…（截断，共 {len(text)} 字）"
    return value


def _field_diff(before: Any, after: Any) -> dict[str, Any]:
    """比较编辑前后两份表单值，产出字段级差异供审计留痕。

    返回 ``{"changed": [{"key", "op", "from", "to"}], "count"}``：
    op 取 update/add/remove；仅列变化字段，值经裁剪。字段顺序稳定。
    """
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    keys = sorted(set(b) | set(a), key=str)
    changed: list[dict[str, Any]] = []
    for k in keys:
        in_b, in_a = k in b, k in a
        old, new = b.get(k), a.get(k)
        if in_b and in_a and old == new:
            continue
        if in_b and in_a:
            op = "update"
        elif in_a:
            op = "add"
        else:
            op = "remove"
        changed.append({
            "key": str(k),
            "op": op,
            "from": _clip_diff_value(old) if in_b else None,
            "to": _clip_diff_value(new) if in_a else None,
        })
    return {"changed": changed, "count": len(changed)}


class FormStore:
    """只持有 Database 引用；不缓存业务数据，多 worker 安全。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    def is_admin(
        self,
        operator: str,
        *,
        his_account: str = "",
        oa_username: str = "",
        emp_nub: str = "",
    ) -> bool:
        return RehabStore(self._db).is_admin(
            operator,
            his_account=his_account,
            oa_username=oa_username,
            emp_nub=emp_nub,
        )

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
        template_type: str | None = None,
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
        if template_type and str(template_type).strip() in _TEMPLATE_TYPES:
            where.append("template_type = %s")
            params.append(str(template_type).strip())
        clause = " WHERE " + " AND ".join(where) if where else ""
        columns = (
            "template_id, group_code, template_type, sheet_code, name, version, status, source_hash, "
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
            # 分期模板标记：前端新建单据时据此显示「初/中/末期」选择，无需额外请求 schema
            item["period_mode"] = (parsed.get("sheet") or {}).get("period_mode") or ""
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
            "SELECT template_id, group_code, template_type, sheet_code, name, version, status, "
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

    def save_template(
        self,
        raw: Any,
        operator: str,
        source_hash: str = "",
        remark: str = "",
        template_type: str = "",
    ) -> dict[str, Any]:
        template = sc.validate_template(raw)
        sheet_code = template["sheet"]["code"]
        ttype = _normalize_template_type(template_type, source_hash=source_hash)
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
                    "source_hash = %s, created_by = %s, remark = %s, template_type = %s, "
                    "deleted = 0, deleted_at = NULL, deleted_by = '' "
                    "WHERE template_id = %s",
                    (
                        template["sheet"]["name"],
                        _dump(template),
                        str(source_hash or "")[:64],
                        str(operator or "")[:64],
                        str(remark or "")[:255],
                        ttype,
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
                    ttype,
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
        item.setdefault("template_type", ttype)
        item.setdefault("sheet_code", sheet_code)
        item.setdefault("name", template["sheet"]["name"])
        item.setdefault("version", version)
        item.setdefault("status", sc.STATUS_DRAFT)
        item.setdefault("schema", template)
        return item

    def copy_template(self, template_id: int, operator: str) -> dict[str, Any]:
        """复制模板为一份独立的新单据：新 sheet_code、字段 key 前缀同步替换、v1 草稿。

        原模板及其历史记录完全不变；新副本可独立编辑/发布/填单。
        """
        src = self.get_template(template_id=int(template_id))
        if not src:
            raise FormError("要复制的模板不存在或已删除")
        schema = json.loads(json.dumps(src.get("schema") or {}, ensure_ascii=False))
        sheet = schema.setdefault("sheet", {})
        old_code = str(src.get("sheet_code") or sheet.get("code") or "")
        if not old_code:
            raise FormError("源模板缺少单据编号，无法复制")
        # 新编号：保留可读前缀 + 随机短码，重试直到库内唯一。
        prefix = re.sub(r"_\d+$", "", old_code) or "copy"
        new_code = ""
        for _ in range(20):
            cand = f"{prefix}_cp{uuid.uuid4().hex[:6]}"
            if not self._db.query_one(
                "SELECT 1 FROM rehab_form_template WHERE sheet_code = %s LIMIT 1", (cand,)
            ):
                new_code = cand
                break
        if not new_code:
            raise FormError("无法生成唯一的副本编号，请重试")
        # 字段 key 形如 "{code}.r1c0...."；连同 show_if/computed/bind 引用一起替换前缀。
        def rekey(text: Any) -> Any:
            if not isinstance(text, str) or old_code not in text:
                return text
            return text.replace(old_code, new_code)

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for k in list(node.keys()):
                    v = node[k]
                    if k in ("key", "show_if", "computed", "bind", "source_key") and isinstance(v, str):
                        node[k] = rekey(v)
                    elif k == "code" and isinstance(v, str):
                        node[k] = rekey(v)
                    else:
                        walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(schema)
        sheet["code"] = new_code
        # 副本名：去掉已有的"（副本）"后缀再追加，避免层层叠加。
        base_name = re.sub(r"（副本(?:-\d+)?）$", "", str(src.get("name") or "未命名"))
        sheet["name"] = base_name + "（副本）"
        schema.pop("_source_hash", None)
        item = self.save_template(
            schema,
            operator,
            source_hash="",
            remark=f"复制自 {old_code} v{src.get('version')}，独立新单据",
            template_type="custom",
        )
        with self._db.transaction() as cur:
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_TEMPLATE_SAVE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{new_code}#v1",
                summary=f"复制模板 {src.get('name')} → {sheet['name']}（{new_code}）",
                after={"from_template_id": int(template_id), "template_id": item.get("template_id")},
            )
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

    @staticmethod
    def _insert_log_version(
        cur: Any, template: dict[str, Any], source_hash: str,
        operator: str, version: int, remark: str, template_type: str = "",
    ) -> tuple[int, int]:
        """在事务内插入一个新的已发布记录单版本，返回 (template_id, version)。"""
        sheet_code = template["sheet"]["code"]
        cur.execute(
            f"INSERT INTO rehab_form_template ({', '.join(_TEMPLATE_COLUMNS)}) "
            f"VALUES ({', '.join(['%s'] * len(_TEMPLATE_COLUMNS))})",
            (
                str(template.get("group_code") or "rehab_forms"),
                _normalize_template_type(template_type, source_hash=source_hash),
                sheet_code, template["sheet"]["name"], version, sc.STATUS_PUBLISHED,
                _dump(template), str(source_hash or "")[:64], str(operator or "")[:64],
                remark, _now(),
            ),
        )
        return int(cur.lastrowid), version

    def save_log_template(self, raw: Any, operator: str, source_hash: str = "") -> dict[str, Any]:
        """简单记录单：结构固定、始终已发布，重复导入同一 docx 只更新内容不升版本。

        不经过设计器草稿/发布流程，用户侧看不到模板版本；历史记录按原 form_version 仍可渲染。
        已自定义过结构的版本不被重新导入覆盖，而是另建新版本。
        """
        template = sc.validate_template(raw)
        if template["sheet"]["kind"] != sc.SHEET_LOG:
            raise FormError("不是简单记录单")
        sheet_code = template["sheet"]["code"]
        existing = self._db.query_one(
            "SELECT template_id, version, schema_json FROM rehab_form_template "
            "WHERE sheet_code = %s AND status = %s AND deleted = 0 ORDER BY version DESC LIMIT 1",
            (sheet_code, sc.STATUS_PUBLISHED),
        )
        # 用户自定义过结构的版本不能被 docx 重新导入覆盖：改为在其之上新建一个发布版本。
        # 新导入的 docx 结构不带 customized 标记，直接覆盖会丢失用户改过的表头/列。
        existing_customized = False
        next_version = 1
        if existing:
            existing_schema = _load(existing.get("schema_json"), {})
            existing_customized = bool((existing_schema.get("sheet") or {}).get("customized", False))
            next_version = int(existing["version"]) + 1
        with self._db.transaction() as cur:
            if existing and not existing_customized:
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
            elif existing:
                # 已有自定义结构：新建版本，保留原自定义版本供历史记录渲染。
                template_id, version = self._insert_log_version(
                    cur, template, source_hash, operator, next_version,
                    "docx 重新导入（保留自定义结构）", template_type="his"
                )
                action = "新建版本"
            else:
                template_id, version = self._insert_log_version(
                    cur, template, source_hash, operator, 1,
                    "简单记录单（按日期追加行）", template_type="his"
                )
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

    def save_log_structure(self, template_id: int, raw: Any, operator: str) -> dict[str, Any]:
        """保存用户自定义的记录单结构（表头字段 + 记录列），新建发布版本。

        字段 key 由前端保持稳定，因此旧值不丢；历史记录按各自 form_version 渲染旧结构，不受影响。
        新版本打 customized 标记，避免 docx 重新导入时被静默覆盖。
        """
        base = self.get_template(template_id=template_id)
        if not base:
            raise FormError("模板不存在")
        # get_template() 不返回派生的 kind 字段，统一以 schema.sheet.kind 判定。
        if (base.get("schema") or {}).get("sheet", {}).get("kind") != sc.SHEET_LOG:
            raise FormError("只能编辑简单记录单的结构")
        template = sc.validate_template(raw)
        if template["sheet"]["kind"] != sc.SHEET_LOG:
            raise FormError("结构不是简单记录单")
        if template["sheet"]["code"] != base["sheet_code"]:
            raise FormError("不能修改 sheet_code")
        template["sheet"]["customized"] = True
        # 结构完整性：必须有一个基本信息表（key 以 _info 结尾）和一个 log_date 记录块。
        blocks = template["blocks"]
        info_blocks = [b for b in blocks if b.get("kind") == sc.BLOCK_TABLE and str(b.get("key", "")).endswith("_info")]
        log_blocks = [b for b in blocks if b.get("kind") == sc.BLOCK_REPEAT and b.get("log_date")]
        if not info_blocks or not log_blocks:
            raise FormError("记录单结构必须包含基本信息表和按日期记录块")
        if not log_blocks[0].get("columns"):
            raise FormError("记录列不能为空")
        sheet_code = template["sheet"]["code"]
        latest = self._db.query_one(
            "SELECT version FROM rehab_form_template WHERE sheet_code = %s "
            "AND status = %s AND deleted = 0 ORDER BY version DESC LIMIT 1",
            (sheet_code, sc.STATUS_PUBLISHED),
        )
        version = int((latest or {}).get("version") or 0) + 1
        with self._db.transaction() as cur:
            new_id, version = self._insert_log_version(
                cur, template, str(base.get("source_hash") or ""), operator,
                version, "自定义记录单结构（表头/列）", template_type="custom",
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_LOG_STRUCTURE,
                target_type=sc.LOG_TARGET_TEMPLATE,
                target_key=f"{sheet_code}#v{version}",
                summary=f"自定义记录单结构 {template['sheet']['name']} v{version}（基于模板 #{template_id}）",
                after={
                    "template_id": new_id, "version": version,
                    "kind": sc.SHEET_LOG, "base_template_id": int(template_id),
                },
            )
        item = self.get_template(template_id=new_id) or {}
        item.setdefault("template_id", new_id)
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
        template_type: str = "",
    ) -> dict[str, Any]:
        """就地更新模板展示元数据（名称/备注/类型），不新增版本、不改 schema 结构。

        名称同步写入 schema_json.sheet.name，保证再次载入编辑时显示一致；
        历史版本行不变，旧记录仍按原 form_version 渲染。
        """
        item = self.get_template(template_id=template_id)
        if not item:
            raise FormError("模板不存在")
        new_name = str(name or "").strip()[:128]
        new_remark = str(remark or "").strip()[:255]
        new_type = str(template_type or "").strip()
        if new_type and new_type not in _TEMPLATE_TYPES:
            raise FormError("模板类型只能是 his 或 custom")
        if not new_name and not new_remark and not new_type:
            raise FormError("名称、备注或类型至少填写一项")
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
            if schema_value is not None and new_type:
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, remark = %s, schema_json = %s, "
                    "template_type = %s WHERE template_id = %s",
                    (new_name, new_remark, schema_value, new_type, int(template_id)),
                )
            elif schema_value is not None:
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, remark = %s, schema_json = %s "
                    "WHERE template_id = %s",
                    (new_name, new_remark, schema_value, int(template_id)),
                )
            elif new_type:
                cur.execute(
                    "UPDATE rehab_form_template SET name = %s, remark = %s, template_type = %s "
                    "WHERE template_id = %s",
                    (new_name, new_remark, new_type, int(template_id)),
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
                summary=f"修改模板元数据 {item['sheet_code']} → {new_name}"
                        + (f"（类型 {new_type}）" if new_type else ""),
                after={
                    "template_id": int(template_id), "name": new_name, "remark": new_remark,
                    "template_type": new_type or str(item.get("template_type") or "his"),
                },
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
            "SELECT r.record_id, r.session_id, r.template_id, r.period, r.values_json, r.form_version, "
            "r.status, r.revision, r.updated_by, r.created_at, r.updated_at, r.submitted_at, "
            "t.sheet_code, t.name FROM rehab_form_record r "
            "LEFT JOIN rehab_form_template t ON t.template_id = r.template_id "
            "WHERE r.session_id = %s ORDER BY r.template_id, r.period, r.revision DESC",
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
            "SELECT record_id, session_id, template_id, period, values_json, form_version, status, "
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
        # 按 sheet_code 过滤，而不是 template_id：记录单自定义结构会生成新版本/新 template_id，
        # 按 template_id 会把同一单据改版前的历史记录全部过滤掉。
        sheet_code = ""
        if template_id:
            tpl = self.get_template(template_id=int(template_id))
            sheet_code = str((tpl or {}).get("sheet_code") or "")
        result: list[dict[str, Any]] = []
        for sess in self.find_sessions(pid):
            sid = int(sess["session_id"])
            for rec in self.list_records(sid):
                if sheet_code and str(rec.get("sheet_code") or "") != sheet_code:
                    continue
                result.append({
                    "record_id": rec.get("record_id"),
                    "session_id": sid,
                    "visit_no": sess.get("visit_no", ""),
                    "session_stage": sess.get("stage", ""),
                    "period": rec.get("period", ""),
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
            "SELECT r.record_id, r.session_id, r.template_id, r.period, r.values_json, r.form_version, "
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

    # ---- 历史患者（跨文书会话与就诊表，去重分页） ----

    def list_patients(
        self, *, page: int = 1, page_size: int = 20, keyword: str = "",
        admit_from: str = "", admit_to: str = "", item_code: str = "",
    ) -> dict[str, Any]:
        """历史患者分页列表：合并 rehab_form_session 与 rehab_visit 的 patient_id 去重。

        姓名优先取就诊表 patient_name；文书会话只有 patient_id 时以它兜底显示。
        统计每个患者的文书数与就诊次数，按最近更新时间倒序。全部 SQL 参数化。
        admit_from/admit_to 按聚合后的 MAX(admit_date) 过滤（与列表展示的入院时间一致）。
        """
        p = max(1, int(page or 1))
        size = max(1, min(int(page_size or 20), 100))
        offset = (p - 1) * size
        kw = str(keyword or "").strip()
        like = f"%{kw}%"
        dfrom = str(admit_from or "").strip()
        dto = str(admit_to or "").strip()
        icode = str(item_code or "").strip()
        # 两个来源各取 patient_id/姓名/更新时间，UNION 后按 patient_id 聚合去重。
        union = (
            "SELECT patient_id, '' AS patient_name, '' AS gender, '' AS age, '' AS dept_name, "
            "'' AS diagnosis_admit, '' AS admit_date, updated_at AS last_at, 1 AS src "
            "FROM rehab_form_session t0 WHERE t0.patient_id <> '' "
            "UNION ALL "
            "SELECT patient_id, patient_name, gender, age, dept_name, diagnosis_admit, "
            "COALESCE(admit_date, '') AS admit_date, "
            "COALESCE(admit_date, '') AS last_at, 2 AS src "
            "FROM rehab_visit t0 WHERE t0.patient_id <> ''"
        )
        # 关键字过滤作用于 UNION 行；入院日期作用于聚合后的 MAX(admit_date)。
        # 项目过滤：患者须有该项目的有效（未作废）医嘱，按 patient_id 关联 rehab_order。
        row_conds: list[str] = []
        row_params: list[Any] = []
        if kw:
            row_conds.append("(patient_id LIKE %s OR patient_name LIKE %s)")
            row_params.extend([like, like])
        if icode:
            row_conds.append("EXISTS (SELECT 1 FROM rehab_order ro WHERE ro.patient_id=t.patient_id "
                             "AND ro.item_code=%s AND NOT EXISTS "
                             "(SELECT 1 FROM rehab_order_void v WHERE v.his_order_id=ro.his_order_id))")
            row_params.append(icode)
        row_where = " WHERE " + " AND ".join(row_conds) if row_conds else ""
        having_parts: list[str] = []
        having_params: list[Any] = []
        if dfrom:
            having_parts.append("MAX(admit_date) >= %s")
            having_params.append(dfrom)
        if dto:
            having_parts.append("MAX(admit_date) <= %s")
            having_params.append(dto)
        having = " HAVING " + " AND ".join(having_parts) if having_parts else ""
        agg_cols = (
            "SELECT patient_id, MAX(patient_name) AS patient_name, "
            "MAX(gender) AS gender, MAX(age) AS age, MAX(dept_name) AS dept_name, "
            "MAX(diagnosis_admit) AS diagnosis_admit, MAX(admit_date) AS admit_date, "
            "MAX(last_at) AS last_at, "
            "SUM(CASE WHEN src = 1 THEN 1 ELSE 0 END) AS doc_sessions, "
            "SUM(CASE WHEN src = 2 THEN 1 ELSE 0 END) AS visits "
        )
        grouped = "FROM (" + union + ") t" + row_where + " GROUP BY patient_id" + having
        # 总数：对分组结果再包一层计数，保证与日期过滤后的行数一致。
        total_row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM (" + agg_cols + grouped + ") x",
            tuple(row_params + having_params),
        )
        total = int((total_row or {}).get("n") or 0)
        rows = self._db.query_all(
            agg_cols + grouped + " ORDER BY last_at DESC, patient_id LIMIT %s OFFSET %s",
            tuple(row_params + having_params + [size, offset]),
        )
        patients = []
        for row in rows:
            item = dict(row)
            pid = str(item.get("patient_id") or "")
            patients.append({
                "patient_id": pid,
                "patient_name": str(item.get("patient_name") or "").strip() or pid,
                "gender": str(item.get("gender") or "").strip(),
                "age": str(item.get("age") or "").strip(),
                "dept_name": str(item.get("dept_name") or "").strip(),
                "diagnosis_admit": str(item.get("diagnosis_admit") or "").strip(),
                "admit_date": str(item.get("admit_date") or "").strip(),
                "last_at": str(item.get("last_at") or ""),
                "doc_sessions": int(item.get("doc_sessions") or 0),
                "visits": int(item.get("visits") or 0),
            })
        return {"patients": patients, "total": total, "page": p, "page_size": size}

    def list_patient_documents(self, patient_id: str) -> list[dict[str, Any]]:
        """某患者的全部文书记录（跨会话、跨版本），附 kind 区分评定单/记录单。

        一次 JOIN 模板表取 schema_json 解析 sheet.kind；不逐条查模板，避免 N+1。
        """
        pid = str(patient_id or "").strip()
        if not pid:
            return []
        rows = self._db.query_all(
            "SELECT r.record_id, r.session_id, r.template_id, r.period, r.values_json, "
            "r.form_version, r.status, r.revision, r.updated_by, r.updated_at, r.submitted_at, "
            "s.visit_no, s.stage AS session_stage, t.sheet_code, t.name, t.schema_json "
            "FROM rehab_form_record r "
            "LEFT JOIN rehab_form_session s ON s.session_id = r.session_id "
            "LEFT JOIN rehab_form_template t ON t.template_id = r.template_id "
            "WHERE s.patient_id = %s ORDER BY r.updated_at DESC, r.record_id DESC LIMIT 500",
            (pid,),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["values"] = _load(item.pop("values_json"), {})
            schema = _load(item.pop("schema_json", None), {})
            item["kind"] = (
                (schema.get("sheet") or {}).get("kind") or sc.SHEET_ASSESSMENT
            )
            result.append(item)
        return result

    def save_record(
        self,
        session_id: int,
        template_id: int,
        values: Any,
        operator: str,
        period: str = "",
    ) -> dict[str, Any]:
        """保存填单记录。

        期别优先从 values 的「评定时间」勾选反推；分期模板未勾时兼容显式 period 入参。
        空=普通单（同一 session+template 一份记录，revision 递增）；
        initial/mid/final=分期单，同会话同模板三份记录各自独立，
        按 (session_id, template_id, period) 分别取最新草稿、分别修订。
        """
        if not isinstance(values, dict):
            raise FormError("values 必须是对象")
        template = self.get_template(template_id=template_id, published_only=True)
        if not template:
            raise FormError("模板不存在或未发布")
        session = self.get_session(int(session_id))
        if not session:
            raise FormError("填单会话不存在")
        # 期别优先取单据内「评定时间」勾选，兼容 period_mode 为空的旧版 stages 模板。
        derived = _derive_period(values, template)
        sheet = (template.get("schema") or {}).get("sheet") or {}
        if sheet.get("period_mode") == "assess_time":
            # 分期模板：勾选优先，未勾时允许兼容既有显式传参；都没有则拒绝。
            period = derived or _normalize_period(period)
            if not period:
                raise FormError("该单据按评定时间分初期/中期/末期三份，请指定期别")
        else:
            # 普通模板：仅在单据确有偿定时间字段时按勾选写期别，否则忽略误传的 period。
            period = derived
        latest = self._db.query_one(
            "SELECT record_id, revision, status, values_json FROM rehab_form_record "
            "WHERE session_id = %s AND template_id = %s AND period = %s "
            "ORDER BY revision DESC LIMIT 1",
            (int(session_id), int(template_id), period),
        )
        revision = int((latest or {}).get("revision") or 0) + 1
        status = sc.RECORD_DRAFT
        # 旧版多阶段模板（sheet.stages，已不再新导入）分多次填写时继承此前阶段的值；
        # 评定时间分期单（period_mode）三份独立，互不合并。
        stages = sheet.get("stages") or []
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
                        int(session_id), int(template_id), period, values_json, template["version"],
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
                summary=f"保存填单 {template['sheet_code']} v{template['version']}"
                        + (f" [{period}]" if period else "") + f"，字段 {len(values)} 个",
                after={"record_id": record_id, "revision": revision, "period": period, "fields": len(values)},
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

    def update_record(
        self, record_id: int, values: Any, operator: str
    ) -> dict[str, Any]:
        """编辑既有历史记录：原地升 revision、留痕，不改变状态/提交/签名时间。

        用于「历史患者 → 文书单据 → 编辑」：旧版模板可能已软删除，不能走
        save_record（要求已发布模板）。这里按 record_id 直接更新 values，
        revision+1、updated_by 更新；status、submitted_at、签名保持原样。
        审计记录保留字段级差异（哪个字段从什么值改到什么值），便于追溯每次编辑。
        """
        if not isinstance(values, dict):
            raise FormError("values 必须是对象")
        item = self.get_record(int(record_id))
        if not item:
            raise FormError("填单记录不存在")
        # 编辑保存时同步期别：单据里勾了「评定时间」就按勾选写 period，
        # 没有该字段则沿用原记录期别，不误清空。
        template = self.get_template(
            template_id=int(item.get("template_id") or 0), include_deleted=True
        )
        period = _derive_period(values, template) or _normalize_period(item.get("period"))
        revision = int(item.get("revision") or 0) + 1
        before_values = item.get("values") or {}
        diff = _field_diff(before_values, values)
        values_json = _dump(values)
        with self._db.transaction() as cur:
            cur.execute(
                "UPDATE rehab_form_record SET values_json = %s, revision = %s, "
                "updated_by = %s, period = %s WHERE record_id = %s",
                (values_json, revision, str(operator or "")[:64], period, int(record_id)),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action=sc.LOG_RECORD_SAVE,
                target_type=sc.LOG_TARGET_RECORD,
                target_key=f"record#{record_id}r{revision}",
                summary=f"编辑历史记录 #{record_id} 第 {revision} 版，变更 {diff['count']} 个字段"
                        + (f" [{period}]" if period else ""),
                before={"record_id": int(record_id), "revision": revision - 1,
                        "period": _normalize_period(item.get("period")),
                        "fields": len(before_values) if isinstance(before_values, dict) else 0},
                after={"record_id": int(record_id), "revision": revision, "period": period,
                       "fields": len(values), "diff": diff},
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
        if key not in ("score_override", "favorite", "common_rows"):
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
