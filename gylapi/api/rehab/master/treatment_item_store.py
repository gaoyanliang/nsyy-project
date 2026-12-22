"""康复治疗项目主数据持久化（管理端「主数据维护」）。

唯一 DB 入口 core.db.Database，全部 SQL 参数化，无模块级可变状态（gunicorn 4 worker 安全）。
以 item_code 为幂等键；所有写操作与 rehab_change_log 审计在同一事务内完成。
"""

from __future__ import annotations

from typing import Any

from ....core.db import Database
from ..schedule.store import RehabStore


class TreatmentItemError(RuntimeError):
    """治疗项目主数据业务错误。"""


_TRUE = frozenset({"1", "true", "yes", "on"})


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _enabled(value: Any, default: int = 1) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if int(value) else 0
    return 1 if str(value).strip().lower() in _TRUE else 0


def _clip(value: Any, length: int) -> str:
    return str(value if value is not None else "")[:length]


def _normalize(row: dict[str, Any]) -> dict[str, Any]:
    """把入参归一为入库字段，缺项给默认值；item_code 必填由调用方校验。"""
    return {
        "item_code": _clip(row.get("item_code") or row.get("code"), 64).strip(),
        "item_name": _clip(row.get("item_name") or row.get("name"), 128).strip(),
        "treatment_plan": str(row.get("treatment_plan") or row.get("plan") or "").strip() or None,
        "enabled": _enabled(row.get("enabled"), 1),
        "duration_min": max(0, _as_int(row.get("duration_min") or row.get("duration"), 0)),
    }


class TreatmentItemStore:
    """治疗项目主数据访问对象（无状态）。"""

    _COLS = "item_id, item_code, item_name, treatment_plan, enabled, duration_min, created_at, updated_at, created_by, updated_by"

    def __init__(self, database: Database) -> None:
        self._db = database

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_items(
        self,
        *,
        keyword: str = "",
        enabled: int | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        kw = str(keyword or "").strip()
        if kw:
            where.append("(item_code LIKE %s OR item_name LIKE %s OR treatment_plan LIKE %s)")
            like = f"%{kw}%"
            params.extend([like, like, like])
        if enabled is not None:
            where.append("enabled = %s")
            params.append(enabled)
        clause = " WHERE " + " AND ".join(where) if where else ""

        total_row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM rehab_treatment_item" + clause,
            tuple(params),
        )
        total = int(total_row["n"]) if total_row else 0
        size = max(1, min(200, _as_int(page_size, 20)))
        p = max(1, _as_int(page, 1))
        rows = self._db.query_all(
            "SELECT " + self._COLS + " FROM rehab_treatment_item" + clause
            + " ORDER BY enabled DESC, item_code ASC LIMIT %s OFFSET %s",
            tuple(params + [size, (p - 1) * size]),
        )
        return {"rows": [dict(r) for r in rows], "total": total, "page": p, "page_size": size}

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT " + self._COLS + " FROM rehab_treatment_item WHERE item_id = %s",
            (int(item_id),),
        )
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def upsert_item(self, data: dict[str, Any], *, operator: str) -> dict[str, Any]:
        """按 item_code 幂等新增/编辑；返回 item_id 与是否新建。"""
        item = _normalize(data)
        if not item["item_code"]:
            raise TreatmentItemError("项目编码不能为空")
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT " + self._COLS + " FROM rehab_treatment_item WHERE item_code = %s LIMIT 1",
                (item["item_code"],),
            )
            old = cur.fetchone()
            if old:
                item_id = int(old["item_id"])
                before = dict(old)
                cur.execute(
                    "UPDATE rehab_treatment_item SET item_name=%s, treatment_plan=%s, "
                    "enabled=%s, duration_min=%s, updated_by=%s WHERE item_id=%s",
                    (
                        item["item_name"], item["treatment_plan"], item["enabled"],
                        item["duration_min"], _clip(operator, 64), item_id,
                    ),
                )
                action = "treatment_item_update"
            else:
                cur.execute(
                    "INSERT INTO rehab_treatment_item "
                    "(item_code, item_name, treatment_plan, enabled, duration_min, created_by, updated_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (
                        item["item_code"], item["item_name"], item["treatment_plan"],
                        item["enabled"], item["duration_min"], _clip(operator, 64), _clip(operator, 64),
                    ),
                )
                item_id = int(cur.lastrowid)
                before = None
                action = "treatment_item_create"
            after = {**item, "item_id": item_id}
            RehabStore._log_change(
                cur,
                operator=operator,
                action=action,
                target_type="treatment_item",
                target_key=item["item_code"],
                summary=f"{'新增' if action.endswith('create') else '编辑'}治疗项目 {item['item_name'] or item['item_code']}",
                before=before,
                after=after,
            )
        return {"item_id": item_id, "created": before is None}

    def set_enabled(self, item_id: int, *, enabled: Any, operator: str) -> dict[str, Any]:
        flag = _enabled(enabled, 0)
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT " + self._COLS + " FROM rehab_treatment_item WHERE item_id = %s LIMIT 1",
                (int(item_id),),
            )
            row = cur.fetchone()
            if not row:
                raise TreatmentItemError("治疗项目不存在")
            before = dict(row)
            cur.execute(
                "UPDATE rehab_treatment_item SET enabled=%s, updated_by=%s WHERE item_id=%s",
                (flag, _clip(operator, 64), int(item_id)),
            )
            RehabStore._log_change(
                cur,
                operator=operator,
                action="treatment_item_toggle",
                target_type="treatment_item",
                target_key=str(row["item_code"]),
                summary=f"{'启用' if flag else '停用'}治疗项目 {row['item_name'] or row['item_code']}",
                before={"enabled": before["enabled"]},
                after={"enabled": flag},
            )
        return {"item_id": int(item_id), "enabled": flag}

    def delete_item(self, item_id: int, *, operator: str) -> dict[str, Any]:
        with self._db.transaction() as cur:
            cur.execute(
                "SELECT " + self._COLS + " FROM rehab_treatment_item WHERE item_id = %s LIMIT 1",
                (int(item_id),),
            )
            row = cur.fetchone()
            if not row:
                raise TreatmentItemError("治疗项目不存在")
            cur.execute("DELETE FROM rehab_treatment_item WHERE item_id = %s", (int(item_id),))
            RehabStore._log_change(
                cur,
                operator=operator,
                action="treatment_item_delete",
                target_type="treatment_item",
                target_key=str(row["item_code"]),
                summary=f"删除治疗项目 {row['item_name'] or row['item_code']}",
                before=dict(row),
                after=None,
            )
        return {"item_id": int(item_id), "deleted": True}

    def import_items(self, rows: list[dict[str, Any]], *, operator: str) -> dict[str, Any]:
        """批量幂等导入：按 item_code 新增或更新，整批单事务；行内错误跳过并计数。"""
        created = updated = skipped = 0
        codes_seen: set[str] = set()
        with self._db.transaction() as cur:
            for raw in rows:
                item = _normalize(raw if isinstance(raw, dict) else {})
                code = item["item_code"]
                if not code or code in codes_seen:
                    skipped += 1
                    continue
                codes_seen.add(code)
                cur.execute(
                    "SELECT item_id FROM rehab_treatment_item WHERE item_code = %s LIMIT 1",
                    (code,),
                )
                old = cur.fetchone()
                if old:
                    cur.execute(
                        "UPDATE rehab_treatment_item SET item_name=%s, treatment_plan=%s, "
                        "enabled=%s, duration_min=%s, updated_by=%s WHERE item_id=%s",
                        (
                            item["item_name"], item["treatment_plan"], item["enabled"],
                            item["duration_min"], _clip(operator, 64), int(old["item_id"]),
                        ),
                    )
                    updated += 1
                else:
                    cur.execute(
                        "INSERT INTO rehab_treatment_item "
                        "(item_code, item_name, treatment_plan, enabled, duration_min, created_by, updated_by) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (
                            code, item["item_name"], item["treatment_plan"], item["enabled"],
                            item["duration_min"], _clip(operator, 64), _clip(operator, 64),
                        ),
                    )
                    created += 1
            RehabStore._log_change(
                cur,
                operator=operator,
                action="treatment_item_import",
                target_type="treatment_item",
                target_key=f"{len(rows)} rows",
                summary=f"导入治疗项目：新增 {created}，更新 {updated}，跳过 {skipped}",
                before=None,
                after={"created": created, "updated": updated, "skipped": skipped},
            )
        return {"created": created, "updated": updated, "skipped": skipped, "received": len(rows)}
