"""人员名单导入：把院方名单的列名/岗位名称归一化为 rehab_staff 行。

名单文件可能来自 Excel，先由表格工具读取成 CSV/JSON，再用本模块导入。
支持中英文表头与常见别名；缺失入职日期的行会被拒绝，避免历史排班按错误
的入职时间生成。纯函数部分不碰数据库，CLI 部分负责建池与批次记录。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .. import config as cfg
from .service import RehabError, parse_annual_leave_days, parse_date

DEPT_ALIASES: MappingProxyType[str, str] = MappingProxyType({
    "12496": "12496", "KFZL1": "12496", "一部": "12496",
    "康复治疗一部": "12496", "康复治疗一部工作人员名单": "12496",
    "12497": "12497", "KFZL2": "12497", "二部": "12497",
    "康复治疗二部": "12497", "康复治疗二部工作人员名单": "12497",
})
ROLE_ALIASES: MappingProxyType[str, str] = MappingProxyType({
    "therapist": cfg.ROLE_THERAPIST,
    "康复师": cfg.ROLE_THERAPIST,
    "治疗师": cfg.ROLE_THERAPIST,
    "康复治疗师": cfg.ROLE_THERAPIST,
    "assessor": cfg.ROLE_ASSESSOR,
    "评估师": cfg.ROLE_ASSESSOR,
    "评定师": cfg.ROLE_ASSESSOR,
})


def _first(row: Mapping[str, Any], keys: tuple[str, ...], field: str) -> Any:
    for key in keys:
        if key in row and str(row[key]).strip() not in ("", "None"):
            return row[key]
    raise RehabError(f"人员行缺少 {field}")


def normalize_staff_rows(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """把任意来源的人员行归一化；返回可直接交给 RehabStore.import_staff 的字典。"""
    result: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise RehabError(f"第 {index} 行不是对象/字典")
        dept_raw = str(_first(item, ("dept_code", "dept", "科室", "部门", "单位"), "科室")).strip()
        dept_code = DEPT_ALIASES.get(dept_raw)
        if dept_code is None:
            raise RehabError(f"第 {index} 行科室无法识别: {dept_raw}")
        role_raw = str(_first(item, ("role", "岗位", "类别", "人员类别", "职务"), "岗位")).strip()
        role = ROLE_ALIASES.get(role_raw)
        if role is None:
            raise RehabError(f"第 {index} 行岗位无法识别: {role_raw}")
        name = str(_first(item, ("staff_name", "name", "姓名", "工作人员"), "姓名")).strip()
        if not name:
            raise RehabError(f"第 {index} 行姓名为空")
        his_account = ""
        for key in ("his_account", "his账号", "HIS账号", "工号", "his_no"):
            if key in item and str(item[key]).strip() not in ("", "None"):
                his_account = str(item[key]).strip()
                break
        # 前导 0 必须保留；原表若被读成数字（如 959），按 4 位补零对齐 HIS 口径。
        if his_account.isdigit() and len(his_account) < 4:
            his_account = his_account.zfill(4)
        hire_date = parse_date(
            _first(item, ("hire_date", "入职日期", "入职时间", "参加工作时间"), "入职日期"),
            "入职日期",
        )
        leave_value = None
        for key in ("leave_date", "离职日期", "离职时间"):
            if key in item and str(item[key]).strip() not in ("", "None"):
                leave_value = parse_date(item[key], "离职日期")
                break
        annual_leave_days = cfg.DEFAULT_ANNUAL_LEAVE_DAYS
        for key in ("annual_leave_days", "年假天数", "年假"):
            if key in item and str(item[key]).strip() not in ("", "None"):
                annual_leave_days = parse_annual_leave_days(item[key])
                break
        result.append({
            "dept_code": dept_code,
            "dept_name": cfg.DEPT_NAMES.get(dept_code, ""),
            "staff_name": name,
            "his_account": his_account,
            "role": role,
            "hire_date": hire_date.isoformat(),
            "leave_date": leave_value.isoformat() if leave_value else None,
            "annual_leave_days": annual_leave_days,
            "source": cfg.SOURCE_IMPORTED,
        })
    return result


def read_staff_file(path: str | Path) -> list[dict[str, Any]]:
    """读取 UTF-8 CSV/JSON 文件并归一化。CSV 需含表头。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise RehabError(f"名单文件不存在: {file_path}")
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        payload = json.loads(file_path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, list):
            raise RehabError("JSON 名单必须是对象数组")
        return normalize_staff_rows(payload)
    if suffix in (".csv", ".txt"):
        with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
            return normalize_staff_rows(list(csv.DictReader(handle)))
    raise RehabError("仅支持 .csv / .json 名单；.xls 请先用表格工具导出为 CSV")


if __name__ == "__main__":
    # 手动导入：python -m gylapi.api.rehab.schedule.importer --file <csv> --batch-id <id>
    import argparse

    from ...core.db import configure_database, db as global_db, shutdown_database
    from ...core.logging import configure_logging
    from .store import RehabStore

    parser = argparse.ArgumentParser(description="导入康复科人员名单")
    parser.add_argument("--file", required=True, help="CSV/JSON 名单路径")
    args = parser.parse_args()

    configure_logging()
    configure_database()
    try:
        rows = read_staff_file(args.file)
        if not rows:
            raise RehabError("名单为空，未写入")
        count = RehabStore(global_db).import_staff(rows)
        print(f"imported={count}")
    except Exception as exc:  # noqa: BLE001 - CLI 顶层失败必须以非零码退出
        print(f"import_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        shutdown_database()
