"""康复文书模板 JSON 的结构定义、校验与字段 key 稳定化。

模板是纯数据：描述页面、块（段落/表格/动态行/图片/叠加层）和字段定义；
填写值单独存 JSON，以字段 key 索引。所有函数均为纯函数，不持有模块级可变状态。
"""

from __future__ import annotations

import copy
import re
from typing import Any

SCHEMA_VERSION = "1.0"

BLOCK_TEXT = "text"
BLOCK_TABLE = "table"
BLOCK_REPEAT = "repeat"
BLOCK_IMAGE = "image"
BLOCK_OVERLAY = "overlay"
BLOCK_KINDS = frozenset({BLOCK_TEXT, BLOCK_TABLE, BLOCK_REPEAT, BLOCK_IMAGE, BLOCK_OVERLAY})

# 单据种类：assessment = 复杂评估单（走设计器/版本）；log = 简单记录单（表头固定，只按日期追加行）
SHEET_ASSESSMENT = "assessment"
SHEET_LOG = "log"
SHEET_KINDS = frozenset({SHEET_ASSESSMENT, SHEET_LOG})

FIELD_TEXT = "text"
FIELD_TEXTAREA = "textarea"
FIELD_NUMBER = "number"
FIELD_DATE = "date"
FIELD_DATETIME = "datetime"
FIELD_TIME = "time"          # 时:分:秒（step=1 带秒）
FIELD_DATETIME_SEC = "datetime_sec"  # 年-月-日 时:分:秒（带秒）
FIELD_RADIO = "radio"
FIELD_CHECKBOX = "checkbox"
FIELD_SELECT = "select"
FIELD_SIGNATURE = "signature"
FIELD_IMAGE = "image"
# 固定图文：图片随模板保存（所有患者共用），设计态排版尺寸/位置/四向说明文字；
# 与 FIELD_IMAGE（填单时上传、按字段存值）是两种模型，互不替代。
FIELD_FIGURE = "figure"
FIELD_SCORE = "score"
FIELD_CHECK_OTHER = "check_other"
FIELD_COMPUTED = "computed"
# 自动分级：统计所选字段中等于目标值的个数，按可配置区间映射成文字（如严重程度分级）。
FIELD_COMPUTED_GRADE = "computed_grade"
# 单选·结果式：填单可点选，只读/打印只显示选中值。
FIELD_RADIO_RESULT = "radio_result"
FIELD_TYPES = frozenset({
    FIELD_TEXT, FIELD_TEXTAREA, FIELD_NUMBER, FIELD_DATE, FIELD_DATETIME,
    FIELD_TIME, FIELD_DATETIME_SEC,
    FIELD_RADIO, FIELD_CHECKBOX, FIELD_SELECT, FIELD_SIGNATURE, FIELD_IMAGE, FIELD_FIGURE, FIELD_SCORE,
    FIELD_CHECK_OTHER, FIELD_COMPUTED, FIELD_COMPUTED_GRADE, FIELD_RADIO_RESULT,
})
# 有选项的字段类型（新增 radio_result 需保留其 options）
_OPTION_FIELD_TYPES = frozenset({FIELD_RADIO, FIELD_CHECKBOX, FIELD_SELECT, FIELD_RADIO_RESULT})

STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_DEPRECATED = "deprecated"
TEMPLATE_STATUSES = frozenset({STATUS_DRAFT, STATUS_PUBLISHED, STATUS_DEPRECATED})

RECORD_DRAFT = "draft"
RECORD_SUBMITTED = "submitted"
RECORD_SIGNED = "signed"
RECORD_STATUSES = frozenset({RECORD_DRAFT, RECORD_SUBMITTED, RECORD_SIGNED})

LOG_TEMPLATE_SAVE = "form_template_save"
LOG_TEMPLATE_UPDATE = "form_template_update"
LOG_TEMPLATE_PUBLISH = "form_template_publish"
LOG_TEMPLATE_DEPRECATE = "form_template_deprecate"
LOG_TEMPLATE_DELETE = "form_template_delete"
LOG_TEMPLATE_RESTORE = "form_template_restore"
LOG_RECORD_SAVE = "form_record_save"
LOG_RECORD_SUBMIT = "form_record_submit"
LOG_RECORD_SIGN = "form_record_sign"
LOG_LOG_IMPORT = "form_log_import"
LOG_LOG_STRUCTURE = "form_log_structure"
LOG_SESSION_CREATE = "form_session_create"
LOG_PRESET_PREF_SAVE = "form_preset_pref_save"
LOG_TARGET_TEMPLATE = "form_template"
LOG_TARGET_RECORD = "form_record"
LOG_TARGET_SESSION = "form_session"
LOG_TARGET_PRESET = "form_preset"

_SLUG_STRIP = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")
_CHECKBOX = re.compile(r"[☐□☑]")
_BLANK = re.compile(r"_{2,}")


class FormSchemaError(ValueError):
    """模板结构不合法。"""


def field_key(prefix: str, label: str, index: int) -> str:
    """按「块前缀 + 标签 + 序号」生成稳定 key；标签变化也不影响已有 key。"""
    slug = _SLUG_STRIP.sub("_", str(label or "").strip()).strip("_")[:24] or "field"
    return f"{str(prefix or 'sheet').strip()}.{slug}.{index}"


def _as_int(value: Any, default: int, *, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, number)


def _normalize_parts(raw: Any, *, prefix: str, path: str, keys: set[str]) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise FormSchemaError(f"{path}.parts 必须是数组")
    parts: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise FormSchemaError(f"{path}.parts[{index}] 必须是对象")
        if "type" not in item:
            parts.append({"t": str(item.get("t", ""))})
            continue
        field = dict(item)
        ftype = str(field.get("type", FIELD_TEXT)).strip()
        if ftype not in FIELD_TYPES:
            raise FormSchemaError(f"{path}.parts[{index}] 字段类型不支持：{ftype}")
        label = str(field.get("label", "")).strip()
        key = str(field.get("key", "")).strip() or field_key(prefix, label or ftype, index)
        if key in keys:
            raise FormSchemaError(f"{path}.parts[{index}] 字段 key 重复：{key}")
        keys.add(key)
        field["type"] = ftype
        field["key"] = key
        field["label"] = label
        if ftype in _OPTION_FIELD_TYPES:
            options = field.get("options") or []
            if not isinstance(options, (list, tuple)):
                raise FormSchemaError(f"{path}.parts[{index}].options 必须是数组")
            field["options"] = [str(option) for option in options]
        else:
            field["options"] = []
        field["required"] = bool(field.get("required", False))
        # 标签后的填空字段自带 label 会与前面的静态文字（如「姓名：」）重复，
        # no_label 表示渲染时不显示字段名，只保留输入控件。
        field["no_label"] = bool(field.get("no_label", False))
        # gap：字段右侧间隔（px），用于一行多项时自由调整间距。
        field["gap"] = _as_int(field.get("gap", 0), 0, minimum=0)
        # img_pos：图片字段相对标签的展示位置（上/下/左/右）。
        img_pos = str(field.get("img_pos", "right")).strip()
        field["img_pos"] = img_pos if img_pos in ("top", "bottom", "left", "right") else "right"
        field["bind"] = str(field.get("bind", "")).strip()
        field["show_if"] = str(field.get("show_if", "")).strip()
        field["computed"] = str(field.get("computed", "")).strip()
        # 只读/打印态显示格式：datetime 字段可只显示 time/date，避免窄列截断。
        view_format = str(field.get("view_format", "")).strip()
        field["view_format"] = view_format if view_format in ("full", "date", "time") else ""
        # 权威量表总分范围：由前端 scoreRowParts 按选项上限推导，仅数值校验后透传。
        # 缺失/非法时移除，避免历史脏数据污染前端满分提示。
        for _range_key in ("score_min", "score_max"):
            _raw = field.get(_range_key)
            if _raw is None or str(_raw).strip() == "":
                field.pop(_range_key, None)
                continue
            try:
                field[_range_key] = float(_raw)
            except (TypeError, ValueError):
                field.pop(_range_key, None)
        if "score_hint" in field:
            field["score_hint"] = str(field.get("score_hint") or "").strip()
            if not field["score_hint"]:
                field.pop("score_hint", None)
        # 自动分级字段：目标值 + 参与统计的字段 key（逗号分隔）+ 区间映射规则（每行 min-max:标签）。
        # 两种判断方式：count=统计目标值个数；value=取数值来源字段的值直接套区间（如 AQ 指数，支持小数）。
        # 仅 computed_grade 使用；其余类型移除，避免脏属性透传到前端。
        if ftype == FIELD_COMPUTED_GRADE:
            field["grade_mode"] = "value" if str(field.get("grade_mode", "")).strip() == "value" else "count"
            field["grade_target"] = str(field.get("grade_target", "a")).strip()[:32] or "a"
            raw_fields = field.get("grade_fields") or []
            if isinstance(raw_fields, (list, tuple)):
                raw_fields = ",".join(str(x) for x in raw_fields)
            field["grade_fields"] = str(raw_fields).strip()[:2000]
            field["grade_value_field"] = str(field.get("grade_value_field", "")).strip()[:128]
            field["grade_rules"] = str(field.get("grade_rules", "")).strip()[:4000]
        else:
            for _grade_key in ("grade_mode", "grade_target", "grade_fields", "grade_value_field", "grade_rules"):
                field.pop(_grade_key, None)
        # 固定图文字段：图片源（data URL / 站内路径）+ 尺寸/对齐/间距 + 四向说明文字。
        # 图片存模板 schema_json（所有患者共用），故限制源长度与协议，避免脏数据/超大 JSON。
        if ftype == FIELD_FIGURE:
            _src = str(field.get("figure_src", "") or "").strip()
            if len(_src) > 4_000_000 or (
                _src and not (_src.startswith("data:image/") or _src.startswith("/")
                              or _src.startswith("http://") or _src.startswith("https://"))
            ):
                _src = ""
            field["figure_src"] = _src
            field["figure_w"] = min(_as_int(field.get("figure_w", 160), 160, minimum=20), 1200)
            try:
                _h = int(field.get("figure_h", 0) or 0)
            except (TypeError, ValueError):
                _h = 0
            field["figure_h"] = min(max(0, _h), 1200)
            _align = str(field.get("figure_align", "center")).strip()
            field["figure_align"] = _align if _align in ("left", "center", "right") else "center"
            field["figure_gap"] = min(_as_int(field.get("figure_gap", 6), 6), 60)
            for _cap in ("cap_top", "cap_bottom", "cap_left", "cap_right"):
                field[_cap] = str(field.get(_cap, "") or "").strip()[:200]
        else:
            for _fig_key in ("figure_src", "figure_w", "figure_h", "figure_align", "figure_gap",
                             "cap_top", "cap_bottom", "cap_left", "cap_right"):
                field.pop(_fig_key, None)
        parts.append(field)
    return parts


def _normalize_col_width(raw: Any) -> float:
    """列宽 mm：保留 3 位小数，避免反复保存后累计取整误差导致列宽漂移。"""
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return 20.0
    return round(num if num > 0 else 20.0, 3)


def _normalize_group_cols(raw: Any, path: str) -> dict[str, list[float]]:
    """行级列宽：{段首行号: [每列 mm]}，保留小数以维持 A4 总宽一致。"""
    out: dict[str, list[float]] = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise FormSchemaError(f"{path}.group_cols 必须是对象")
    for key, value in raw.items():
        if not isinstance(value, list):
            continue
        arr: list[float] = []
        for w in value:
            try:
                num = float(w)
            except (TypeError, ValueError):
                continue
            if num > 0:
                arr.append(round(num, 3))
        if arr:
            out[str(key)] = arr
    return out


def _normalize_table(block: dict[str, Any], *, prefix: str, path: str, keys: set[str]) -> dict[str, Any]:
    rows = block.get("rows")
    if not isinstance(rows, list):
        raise FormSchemaError(f"{path}.rows 必须是数组")
    out_rows: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for r, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("cells"), list):
            raise FormSchemaError(f"{path}.rows[{r}].cells 必须是数组")
        out_cells: list[dict[str, Any]] = []
        for i, cell in enumerate(row["cells"]):
            if not isinstance(cell, dict):
                raise FormSchemaError(f"{path}.rows[{r}].cells[{i}] 必须是对象")
            col = _as_int(cell.get("c", i), i)
            row_span = _as_int(cell.get("rowSpan", 1), 1, minimum=1)
            col_span = _as_int(cell.get("colSpan", 1), 1, minimum=1)
            pos = (r, col)
            if pos in seen:
                raise FormSchemaError(f"{path} 单元格坐标重复：{pos}")
            seen.add(pos)
            align = str(cell.get("align", "")).strip().lower()
            if align not in ("", "left", "center", "right"):
                align = ""
            out_cells.append({
                "r": r,
                "c": col,
                "rowSpan": min(row_span, 50),
                "colSpan": min(col_span, 20),
                "text": str(cell.get("text", "")),
                "align": align,
                "bold": bool(cell.get("bold", False)),
                "parts": _normalize_parts(
                    cell.get("parts"),
                    prefix=f"{prefix}.r{r}c{col}",
                    path=f"{path}.rows[{r}].cells[{i}]",
                    keys=keys,
                ),
            })
        out_rows.append({"cells": out_cells})
    cols = block.get("cols_mm") or []
    if not isinstance(cols, list):
        raise FormSchemaError(f"{path}.cols_mm 必须是数组")
    # col_mode 为历史兼容字段：前端已回归「单表 + 一份 cols_mm」模型，渲染忽略此值，
    # 仅保留字段以免旧模板数据丢失（老数据可能仍带 group_cols/col_mode）。
    raw_mode = block.get("col_mode")
    col_mode = "free" if raw_mode == "free" else "aligned"
    return {
        "kind": BLOCK_TABLE,
        "key": str(block.get("key") or "table"),
        "stage": str(block.get("stage", "")).strip(),
        "cols_mm": [_normalize_col_width(width) for width in cols],
        "col_mode": col_mode,
        "group_cols": _normalize_group_cols(block.get("group_cols"), path),
        "rows": out_rows,
    }


def _normalize_repeat(block: dict[str, Any], *, prefix: str, path: str, keys: set[str]) -> dict[str, Any]:
    columns = block.get("columns")
    if not isinstance(columns, list) or not columns:
        raise FormSchemaError(f"{path}.columns 不能为空")
    cells = block.get("cells") or []
    if not isinstance(cells, list):
        raise FormSchemaError(f"{path}.cells 必须是数组")
    normalized: list[dict[str, Any]] = []
    for i, cell in enumerate(cells):
        normalized.append({
            "text": str(cell.get("text", "")) if isinstance(cell, dict) else "",
            "parts": _normalize_parts(
                cell.get("parts") if isinstance(cell, dict) else None,
                prefix=f"{prefix}.row{i}",
                path=f"{path}.cells[{i}]",
                keys=keys,
            ),
        })
    return {
        "kind": BLOCK_REPEAT,
        "key": str(block.get("key") or "repeat"),
        "columns": [str(column) for column in columns],
        "min_rows": _as_int(block.get("min_rows", 3), 3),
        "cells": normalized,
        # 记录单专用：第一列是日期，新增行时自动填当天；普通动态行块保持 False。
        "log_date": bool(block.get("log_date", False)),
    }


def validate_template(raw: Any) -> dict[str, Any]:
    """深拷贝并校验模板；任何结构错误抛 FormSchemaError。"""
    if not isinstance(raw, dict):
        raise FormSchemaError("模板必须是对象")
    data = copy.deepcopy(raw)
    if str(data.get("schema_version", SCHEMA_VERSION)) != SCHEMA_VERSION:
        raise FormSchemaError(f"模板版本不支持，应为 {SCHEMA_VERSION}")
    sheet = data.get("sheet")
    if not isinstance(sheet, dict) or not str(sheet.get("code", "")).strip():
        raise FormSchemaError("sheet.code 不能为空")
    if not str(sheet.get("name", "")).strip():
        raise FormSchemaError("sheet.name 不能为空")
    prefix = re.sub(r"[^0-9a-zA-Z_]+", "_", str(sheet["code"])).strip("_") or "sheet"
    page = sheet.get("page") or {}
    if not isinstance(page, dict):
        raise FormSchemaError("sheet.page 必须是对象")

    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        raise FormSchemaError("blocks 必须是数组")
    keys: set[str] = set()
    out_blocks: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise FormSchemaError(f"blocks[{index}] 必须是对象")
        kind = str(block.get("kind", ""))
        path = f"blocks[{index}]"
        if kind == BLOCK_TABLE:
            out_blocks.append(_normalize_table(block, prefix=prefix, path=path, keys=keys))
        elif kind == BLOCK_REPEAT:
            out_blocks.append(_normalize_repeat(block, prefix=prefix, path=path, keys=keys))
        elif kind == BLOCK_TEXT:
            out_blocks.append({"kind": BLOCK_TEXT, "t": str(block.get("t", ""))})
        elif kind in (BLOCK_IMAGE, BLOCK_OVERLAY):
            out_blocks.append({
                "kind": kind,
                "asset": str(block.get("asset", "")),
                "x": float(block.get("x", 0) or 0),
                "y": float(block.get("y", 0) or 0),
                "w": float(block.get("w", 0) or 0),
                "h": float(block.get("h", 0) or 0),
            })
        else:
            raise FormSchemaError(f"{path}.kind 不支持：{kind}")

    computed = data.get("computed") or {}
    show_if = data.get("show_if") or []
    if not isinstance(computed, dict) or not isinstance(show_if, list):
        raise FormSchemaError("computed/show_if 格式错误")
    return {
        "schema_version": SCHEMA_VERSION,
        "sheet": {
            "code": str(sheet["code"]).strip(),
            "name": str(sheet["name"]).strip(),
            "stage": str(sheet.get("stage", "")).strip(),
            "stages": [str(item).strip() for item in (sheet.get("stages") or []) if str(item).strip()],
            "kind": str(sheet.get("kind", "assessment")).strip() or "assessment",
            # 按期别分多份单子的模式：''/缺省=普通单（一份记录）；
            # 'assess_time'=同一模板用「评定时间」勾选项分初期/中期/末期三份独立单。
            "period_mode": str(sheet.get("period_mode", "")).strip(),
            "period_fields": {
                str(k): str(v).strip()
                for k, v in (sheet.get("period_fields") or {}).items()
                if k in ("initial", "mid", "final") and str(v).strip()
            } if isinstance(sheet.get("period_fields"), dict) else {},
            # 记录单结构是否已被用户自定义过：重新导入 docx 时不得覆盖自定义版本。
            "customized": bool(sheet.get("customized", False)),
            "page": {
                "size": str(page.get("size", "A4")),
                "orientation": str(page.get("orientation", "portrait")),
                "margin_mm": [_as_int(v, 15) for v in (page.get("margin_mm") or [15, 15, 15, 15])],
            },
        },
        "blocks": out_blocks,
        "computed": {str(k): str(v) for k, v in computed.items()},
        "show_if": [str(rule) for rule in show_if],
    }


def iter_fields(template: dict[str, Any]):
    """遍历模板中的所有字段定义（含动态行模板）。"""
    for block in template.get("blocks", []):
        if block.get("kind") == BLOCK_TABLE:
            for row in block.get("rows", []):
                for cell in row.get("cells", []):
                    for part in cell.get("parts", []):
                        if "type" in part:
                            yield part
        elif block.get("kind") == BLOCK_REPEAT:
            for cell in block.get("cells", []):
                for part in cell.get("parts", []):
                    if "type" in part:
                        yield part


def field_count(template: dict[str, Any]) -> int:
    return sum(1 for _ in iter_fields(template))
