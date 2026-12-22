"""一次性修复：康复文书模板 schema_json 中重复的字段 key。

场景：手工编辑 schema_json 时复制字段但没改 key，保存草稿被
`schema.py` 的「字段 key 重复」校验拦住。脚本按模板逐个扫描，
保留首次出现的 key，其余重复项改成唯一 key（格式与前端
uniqueFieldKey 一致：f_<type>_<序号36进制>_<4位随机>）。

用法（手工调试用普通 Python + 本地配置，勿用 pytest）：
    GYL_CONFIG_FILE="$PWD/config/gyl.env.local" \\
        python3 gylapi/api/rehab/sql/fix_duplicate_keys.py
默认 dry-run：只连库读取、打印将做的修改，不写库。
确认无误后加 --apply 才真正 UPDATE：
    ... python3 ... fix_duplicate_keys.py --apply

--template-id 可指定单个模板；不传则修复全表所有重复 key 的模板。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import string
from pathlib import Path
from typing import Any

import pymysql


def load_config(path: str) -> dict[str, str]:
    cfg: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cfg[key.strip()] = value.strip().strip("\"'")
    return cfg


def connect(cfg: dict[str, str]) -> pymysql.connections.Connection:
    return pymysql.connect(
        host=cfg["GYL_DB_HOST"],
        port=int(cfg.get("GYL_DB_PORT", "3306")),
        user=cfg["GYL_DB_USER"],
        password=cfg["GYL_DB_PASSWORD"],
        database=cfg["GYL_DB_NAME"],
        charset=cfg.get("GYL_DB_CHARSET", "utf8mb4"),
    )


def iter_fields(doc: dict[str, Any]):
    """产出 (block_index, row_index, cell_index, part_index, part)。"""
    for bi, block in enumerate(doc.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        for ri, row in enumerate(block.get("rows") or []):
            if not isinstance(row, dict):
                continue
            for ci, cell in enumerate(row.get("cells") or []):
                if not isinstance(cell, dict):
                    continue
                for pi, part in enumerate(cell.get("parts") or []):
                    if isinstance(part, dict) and part.get("type"):
                        yield bi, ri, ci, pi, part


def fix_schema(doc: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """就地修复重复 key，返回 (文档, 变更说明列表)。"""
    used: set[str] = set()
    changes: list[str] = []
    counter = 0
    alphabet = string.ascii_lowercase + string.digits
    for bi, ri, ci, pi, part in iter_fields(doc):
        key = str(part.get("key") or "").strip()
        if not key:
            continue
        if key not in used:
            used.add(key)
            continue
        # 重复项：生成全新 key，保证不与现有 key 冲突。
        ftype = str(part.get("type") or "text").strip()
        while True:
            counter += 1
            new_key = f"f_{ftype}_{_base36(counter)}_" + "".join(
                random.choice(alphabet) for _ in range(4)
            )
            if new_key not in used:
                break
        used.add(new_key)
        changes.append(
            f"blocks[{bi}].rows[{ri}].cells[{ci}].parts[{pi}] "
            f"{key!r} -> {new_key!r} (label={part.get('label', '')!r})"
        )
        part["key"] = new_key
    return doc, changes


def _base36(n: int) -> str:
    digits = string.digits + string.ascii_lowercase
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out or "0"


def main() -> None:
    parser = argparse.ArgumentParser(description="修复康复文书模板重复字段 key")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只演练）")
    parser.add_argument("--template-id", type=int, default=0, help="只修复指定模板，0=全表")
    args = parser.parse_args()

    cfg = load_config(os.environ.get("GYL_CONFIG_FILE", "config/gyl.env.local"))
    db = connect(cfg)
    try:
        with db.cursor() as cur:
            sql = "SELECT template_id, sheet_code, name, version, status, schema_json FROM rehab_form_template"
            params: tuple = ()
            if args.template_id:
                sql += " WHERE template_id = %s"
                params = (args.template_id,)
            cur.execute(sql, params)
            rows = cur.fetchall()
        for tid, sheet_code, name, version, status, raw in rows:
            try:
                doc = json.loads(raw)
            except (TypeError, ValueError) as exc:
                print(f"[skip] template {tid} schema_json 无法解析：{exc}")
                continue
            fixed, changes = fix_schema(doc)
            if not changes:
                continue
            print(f"\n=== template {tid} {sheet_code} {name} v{version} [{status}]：{len(changes)} 处重复 ===")
            for line in changes:
                print("  " + line)
            if args.apply:
                payload = json.dumps(fixed, ensure_ascii=False)
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE rehab_form_template SET schema_json = %s WHERE template_id = %s",
                        (payload, tid),
                    )
                db.commit()
                print(f"  -> 已写库 template {tid}")
        if not args.apply:
            print("\n[DRY-RUN] 未写库。确认无误后加 --apply 真正执行。")
    finally:
        db.close()


if __name__ == "__main__":
    main()
