"""离线 docx → 模板草稿转换器（只读原文件，不生成/修改 Word）。

用标准库解析 word/document.xml：
- 保留表格真实网格（gridSpan / vMerge 转成 colSpan / rowSpan）；
- 把 ☐/□/☑ 勾选和连续下划线转成字段（带稳定 key），其余文字为静态文本；
- 按表格/标题拆成多张 sheet（例如初期评定、中期评定、治疗记录单）。

转换结果只是草稿，必须在设计器里人工校对后发布。
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .schema import (
    BLOCK_IMAGE,
    BLOCK_REPEAT,
    BLOCK_TABLE,
    BLOCK_TEXT,
    FIELD_CHECKBOX,
    FIELD_DATE,
    FIELD_IMAGE,
    FIELD_TEXT,
    FIELD_TEXTAREA,
    SCHEMA_VERSION,
    SHEET_LOG,
    field_key,
)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_CHECKBOX = re.compile(r"[☐□☑]")
_BLANK = re.compile(r"_{2,}")
_LABEL_SUFFIX = re.compile(r"^(.*?[：:])\s*$")
_LABEL_SPLIT = re.compile(r"(?<=[：:])")
_MAX_FIELDS_PER_CELL = 60
_AUTO_WRAP_AFTER = 4
_DEFAULT_GAP_PX = 12  # 表头一行多项填空之间的默认间隔
_SECTION_TITLES = (
    "初期康复评定", "中期康复评定", "末期康复评定",
    "神经康复评定记录表", "心脏康复评定记录表", "康复评定记录表",
)
_STAGE_KEYWORDS = (
    ("初期康复评定", "initial"),
    ("中期康复评定", "mid"),
    ("末期康复评定", "final"),
)
_STAGE_ORDER = ("initial", "mid", "final")
# 评定时间行：同一模板用这三个勾选框区分初期/中期/末期三份独立单。
_PERIOD_LABELS = (("初期评定", "initial"), ("中期评定", "mid"), ("末期评定", "final"))

_SHEET_KEYWORDS = (
    ("康复治疗记录单", "record", ""),
    ("患者信息", "info", ""),
    ("康复治疗", "record", ""),
    ("初期康复评定", "assessment", "initial"),
    ("中期康复评定", "assessment", "mid"),
    ("末期康复评定", "assessment", "final"),
    ("康复评估", "assessment", ""),
    ("评定记录表", "assessment", ""),
    ("评定记录单", "assessment", ""),
    ("评估记录表", "assessment", ""),
    ("康复记录表", "record", ""),
)


def default_docx_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "康复文书2026年12月"


def list_docx(directory: str | Path | None = None) -> list[str]:
    base = Path(directory) if directory else default_docx_dir()
    if not base.is_dir():
        return []
    return sorted(
        item.name for item in base.iterdir()
        if item.is_file() and item.suffix.lower() == ".docx"
        and not item.name.startswith(".") and not item.name.startswith("~$")
        and not item.name.startswith(".~")
    )


def _text(element: ET.Element) -> str:
    return "".join(node.text or "" for node in element.iter(W + "t"))


def _rich_text(element: ET.Element) -> str:
    """保留 w:br / w:tab，避免 Word 内手动换行在电子单里丢失。"""
    parts: list[str] = []
    for node in element.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag == W + "br":
            parts.append("\n")
        elif node.tag == W + "tab":
            parts.append("\t")
    return "".join(parts)


def _cell_text(tc: ET.Element) -> str:
    lines = [_rich_text(paragraph).rstrip("\n") for paragraph in tc.findall("./" + W + "p")]
    return "\n".join(line for line in lines if line)


def _table_stage(tbl: ET.Element) -> str:
    compact = re.sub(r"\s+", "", _text(tbl))
    for keyword, stage in _STAGE_KEYWORDS:
        if keyword in compact:
            return stage
    return ""


def _twips_to_mm(value: Any) -> int:
    try:
        twips = int(value)
    except (TypeError, ValueError):
        return 20
    return max(1, min(200, round(twips * 254 / 1440)))


def _grid_widths(tbl: ET.Element) -> list[int]:
    """从 tblGrid 还原 Word 列宽（twips → mm），用于 A4 打印比例。"""
    grid = tbl.find("./" + W + "tblGrid")
    if grid is None:
        return []
    return [_twips_to_mm(col.get(W + "w")) for col in grid.findall("./" + W + "gridCol")]


def _cell_style(tc: ET.Element) -> tuple[str, bool]:
    """还原单元格首个非空段落的对齐与加粗；阶段标题额外兜底。"""
    align = ""
    bold = False
    for paragraph in tc.findall("./" + W + "p"):
        if not _text(paragraph).strip():
            continue
        props = paragraph.find("./" + W + "pPr")
        justify = props.find("./" + W + "jc") if props is not None else None
        value = str(justify.get(W + "val", "")).strip().lower() if justify is not None else ""
        if value in ("center", "right", "left"):
            align = value
        for run in paragraph.findall(".//" + W + "r"):
            run_props = run.find("./" + W + "rPr")
            node = run_props.find("./" + W + "b") if run_props is not None else None
            if node is not None and str(node.get(W + "val", "1")).lower() not in ("0", "false", "off"):
                bold = True
        break
    compact = re.sub(r"\s+", "", _cell_text(tc))
    if any(title in compact for title in _SECTION_TITLES):
        align, bold = "center", True
    return align, bold


def _wrap_label_field_pairs(parts: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """表头信息行：每个「姓名：」这类标签后生成一个填空，两个一组换行。

    只在"纯标签列表"单元格上生效：含勾选框、下划线填空或少于 3 个标签的行保持原样，
    避免把「格拉斯哥总分: 分」之类的说明文字误转成字段。
    """
    if any(part.get("type") for part in parts):
        return parts
    expanded: list[dict[str, Any]] = []
    for part in parts:
        text = str(part.get("t") or "")
        if text.count("：") + text.count(":") > 1:
            for segment in _LABEL_SPLIT.split(text):
                if segment.strip():
                    expanded.append({"t": segment.replace("\n", " ")})
        else:
            expanded.append(part)
    labels = [
        part for part in expanded
        if _LABEL_SUFFIX.match(str(part.get("t") or ""))
    ]
    if len(labels) < 3:
        return parts
    out: list[dict[str, Any]] = []
    field_index = 0
    pair_count = 0
    for part in expanded:
        match = _LABEL_SUFFIX.match(str(part.get("t") or ""))
        if not match:
            out.append(part)
            continue
        label_text = match.group(1).strip()
        label = re.sub(r"[：:]$", "", label_text)
        out.append({"t": label_text + " "})
        field_index += 1
        out.append({
            "type": FIELD_TEXT,
            "key": field_key(prefix, label, field_index),
            "label": label,
            "no_label": True,
            "gap": _DEFAULT_GAP_PX,
            "options": [],
        })
        pair_count += 1
        if pair_count >= 2 and field_index < len(labels):
            out.append({"t": "\n"})
            pair_count = 0
    return out


def _auto_wrap_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """字段过密的行按固定项数插入换行，避免 Berg 评分这类行挤成一条。"""
    fields = sum(1 for part in parts if part.get("type"))
    if fields <= _AUTO_WRAP_AFTER * 2:
        return parts
    out: list[dict[str, Any]] = []
    count = 0
    for part in parts:
        if part.get("type"):
            out.append(part)
            count += 1
            if count % _AUTO_WRAP_AFTER == 0:
                out.append({"t": "\n"})
        elif part.get("t") == "\n":
            continue
        else:
            out.append(part)
    while out and out[-1].get("t") == "\n":
        out.pop()
    return out


def _parts_from_text(text: str, prefix: str) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []

    def add_static(value: str) -> None:
        segments = _BLANK.split(value)
        for index, segment in enumerate(segments):
            if segment:
                parts.append({"t": segment})
            if index < len(segments) - 1 and len(parts) < _MAX_FIELDS_PER_CELL:
                parts.append({
                    "type": FIELD_TEXT,
                    "key": field_key(prefix, "填空", index + 1),
                    "label": "填空",
                    "options": [],
                })

    cursor = 0
    for match in _CHECKBOX.finditer(text):
        if len(parts) >= _MAX_FIELDS_PER_CELL:
            break
        add_static(text[cursor:match.start()])
        nxt = _CHECKBOX.search(text, match.end())
        end = nxt.start() if nxt else len(text)
        label = text[match.end():end].strip()
        parts.append({
            "type": FIELD_CHECKBOX,
            "key": field_key(prefix, label or "勾选", len(parts) + 1),
            "label": label[:40],
            "options": [],
        })
        cursor = end
    if cursor < len(text):
        add_static(text[cursor:])
    return _auto_wrap_parts(_wrap_label_field_pairs(parts, prefix))


def _table_grid(tbl: ET.Element, prefix: str) -> dict[str, Any]:
    raw_rows = tbl.findall("./" + W + "tr")
    widths = _grid_widths(tbl)
    grid: list[list[dict[str, Any] | None]] = []
    for r in range(len(raw_rows)):
        grid.append([])
    for r, tr in enumerate(raw_rows):
        col = 0
        for tc in tr.findall("./" + W + "tc"):
            while col < len(grid[r]) and grid[r][col] is not None:
                col += 1
            props = tc.find("./" + W + "tcPr")
            span_node = props.find("./" + W + "gridSpan") if props is not None else None
            try:
                col_span = max(1, int(span_node.get(W + "val", "1")) if span_node is not None else 1)
            except (TypeError, ValueError):
                col_span = 1
            vm_node = props.find("./" + W + "vMerge") if props is not None else None
            vmerge = ""
            if vm_node is not None:
                vmerge = str(vm_node.get(W + "val") or "continue")
            align, bold = _cell_style(tc)
            cell = {
                "r": r,
                "c": col,
                "rowSpan": 1,
                "colSpan": min(col_span, 20),
                "_vm": vmerge,
                "align": align,
                "bold": bold,
                "parts": _parts_from_text(_cell_text(tc), f"{prefix}.r{r}c{col}"),
            }
            for offset in range(cell["colSpan"]):
                while len(grid[r]) <= col + offset:
                    grid[r].append(None)
                grid[r][col + offset] = cell
            col += cell["colSpan"]

    for r, row in enumerate(grid):
        for c, cell in enumerate(row):
            if cell is None or cell["_vm"] != "restart" or cell["r"] != r or cell["c"] != c:
                continue
            span = 1
            rr = r + 1
            while (rr < len(grid) and c < len(grid[rr]) and grid[rr][c] is not None
                   and grid[rr][c]["_vm"] == "continue"):
                span += 1
                rr += 1
            cell["rowSpan"] = min(span, 50)

    rows_out: list[dict[str, Any]] = []
    for r, row in enumerate(grid):
        cells: list[dict[str, Any]] = []
        seen: set[int] = set()
        for c, cell in enumerate(row):
            if cell is None or id(cell) in seen or cell["_vm"] == "continue":
                continue
            seen.add(id(cell))
            cells.append({
                "r": r,
                "c": c,
                "rowSpan": cell["rowSpan"],
                "colSpan": cell["colSpan"],
                "align": cell["align"],
                "bold": cell["bold"],
                "parts": cell["parts"],
            })
            width = max(c + cell["colSpan"], len(widths))
            while len(widths) < width:
                widths.append(20)
        rows_out.append({"cells": cells})
    return {"kind": BLOCK_TABLE, "key": f"table_{len(rows_out)}", "cols_mm": widths, "rows": rows_out}


def _sheet_meta(tbl: ET.Element, fallback: str) -> tuple[str, str, str]:
    table_stage = _table_stage(tbl)
    if table_stage:
        keyword = next(name for name, stage in _STAGE_KEYWORDS if stage == table_stage)
        return keyword, "assessment", table_stage
    head = re.sub(r"\s+", "", " ".join(_text(tr)[:80] for tr in tbl.findall("./" + W + "tr")[:3]))
    for keyword, kind, stage in _SHEET_KEYWORDS:
        if keyword in head:
            return keyword, kind, stage
    return (head.strip()[:24] or fallback)[:24], "assessment", ""


def _row_text(row: dict[str, Any]) -> str:
    parts: list[str] = []
    for cell in row.get("cells", []):
        parts.append(str(cell.get("text") or ""))
        for part in cell.get("parts") or []:
            if not part.get("type"):
                parts.append(str(part.get("t") or ""))
    return re.sub(r"\s+", "", "".join(parts))


def _reindex_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        cells = [dict(cell, r=index) for cell in row.get("cells", [])]
        out.append({"cells": cells})
    return out


def _split_stage_table(table: dict[str, Any], stage: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """从含表头的评定表中拆出共用表头与阶段表，避免合并后表头重复。"""
    rows = table.get("rows") or []
    keywords = [name for name, code in _STAGE_KEYWORDS if code == stage]
    split_at = 0
    for index, row in enumerate(rows):
        text = _row_text(row)
        if any(keyword in text for keyword in keywords):
            split_at = index
            break
    header = None
    if split_at > 0:
        header = dict(table)
        header["key"] = table["key"] + "_head"
        header["stage"] = ""
        header["rows"] = _reindex_rows(rows[:split_at])
    body = dict(table)
    body["key"] = table["key"] + "_" + stage
    body["stage"] = stage
    body["rows"] = _reindex_rows(rows[split_at:])
    return header, body


def _split_inline_stages(table: dict[str, Any]) -> list[dict[str, Any]] | None:
    """一张表内用标题行分段写出初期/中期/末期时，按阶段标题拆成多块。

    骨科、疼痛等评定表把三期放在同一张大表里（第 2/22/42 行分别是阶段标题），
    转换器若整表只认成「初期」，设计器就只有单一阶段、无法做阶段内容复制，
    填单也无法按就诊阶段分别显示。这里按阶段标题行切分：标题之前的行作为共用
    表头（stage=''），每期单独成块并带上自己的 stage，字段 key 沿用原行号，天然互不冲突。

    识别到少于 2 个阶段时返回 None，保持原行为不变。
    """
    rows = table.get("rows") or []
    marks: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        text = _row_text(row)
        for keyword, stage in _STAGE_KEYWORDS:
            if keyword in text and stage not in seen:
                marks.append((index, stage))
                seen.add(stage)
                break
    if len(marks) < 2:
        return None
    blocks: list[dict[str, Any]] = []
    head_rows = rows[:marks[0][0]]
    if head_rows:
        header = dict(table)
        header["key"] = table["key"] + "_head"
        header["stage"] = ""
        header["rows"] = _reindex_rows(head_rows)
        blocks.append(header)
    for i, (start, stage) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(rows)
        body = dict(table)
        body["key"] = table["key"] + "_" + stage
        body["stage"] = stage
        body["rows"] = _reindex_rows(rows[start:end])
        blocks.append(body)
    return blocks


def _period_fields(sheet: dict[str, Any]) -> dict[str, str]:
    """扫描模板里的「初期评定 / 中期评定 / 末期评定」勾选字段，返回期别 → 字段 key。

    三期齐全时该模板视为「评定时间分期单」：一份版式、三份独立记录（见 store.save_record 的 period）。
    只对 assessment 生效；log 单据不参与。纯函数，不持有状态。
    """
    # sheet 为草稿条目（含嵌套 sheet/blocks），兼容直接传 sheet 元数据对象。
    meta = sheet.get("sheet") if isinstance(sheet.get("sheet"), dict) else sheet
    if meta.get("kind") != "assessment":
        return {}
    found: dict[str, str] = {}
    for block in sheet.get("blocks") or []:
        if block.get("kind") != BLOCK_TABLE:
            continue
        for row in block.get("rows") or []:
            for cell in row.get("cells") or []:
                for part in cell.get("parts") or []:
                    if part.get("type") != FIELD_CHECKBOX:
                        continue
                    label = str(part.get("label", "")).strip()
                    stage = next((code for text, code in _PERIOD_LABELS if text == label), "")
                    key = str(part.get("key", "")).strip()
                    if stage and key and stage not in found:
                        found[stage] = key
    return found if len(found) == len(_PERIOD_LABELS) else {}


def _log_info_parts(text: str, prefix: str, index: int) -> list[dict[str, Any]]:
    """把「科室  姓名  性别」这类无冒号的标签行拆成独立的标签 + 单行填空。

    每个标签都是单独字段，可分别编辑/保存；两列一行，贴近 Word 原版排版。
    """
    labels = [part.strip() for part in re.split(r"\s{2,}|\t+", text.strip()) if part.strip()]
    out: list[dict[str, Any]] = []
    for i, label in enumerate(labels):
        out.append({"t": label + "："})
        out.append({
            "type": FIELD_TEXT,
            "key": field_key(prefix, label, i + 1),
            "label": label,
            "no_label": True,
            "options": [],
            "input_width": "80px",
            "gap": 8,
        })
        if i % 2 == 1 and i < len(labels) - 1:
            out.append({"t": "\n"})
    return out


def _log_header_block(rows: list[dict[str, Any]], cols_mm: list[int], prefix: str) -> dict[str, Any]:
    """记录单表头之前的行仍按表格渲染；纯文字行补成可填写的标签 + 填空。"""
    out_rows: list[dict[str, Any]] = []
    for ri, row in enumerate(rows):
        cells: list[dict[str, Any]] = []
        for ci, cell in enumerate(row.get("cells", [])):
            item = {key: value for key, value in cell.items() if key != "parts"}
            parts = list(cell.get("parts") or [])
            # 必须用 parts 原文（保留 docx 里的连续空格），不能用 _row_text——它会压掉空白，
            # 导致「科室  姓名  性别  年龄  住院号」被误判成一个标签、合并成单个输入框。
            text = "".join(str(part.get("t") or "") for part in parts).strip()
            has_field = any(part.get("type") for part in parts)
            if not has_field and text and ci == 0 and len(row.get("cells", [])) == 1:
                labels = [part.strip() for part in re.split(r"\s{2,}|\t+", text) if part.strip()]
                if len(labels) >= 2:
                    parts = _log_info_parts(text, f"{prefix}.info{ri}", ri + 1)
                else:
                    label = re.sub(r"[：:]$", "", labels[0] if labels else text)
                    # 长文本标签（诊断/主要问题等）用多行框，其余用单行框，且都给合理宽度，
                    # 编辑时能一眼看出是可填字段，而不是 Word 里的静态下划线。
                    long_text = any(kw in label for kw in ("问题", "病史", "情况", "描述", "备注", "诊断"))
                    field_type = FIELD_TEXTAREA if long_text else FIELD_TEXT
                    parts = [
                        {"t": label + "："},
                        {
                            "type": field_type,
                            "key": field_key(f"{prefix}.info{ri}", label, 1),
                            "label": label,
                            "no_label": True,
                            "options": [],
                            "input_width": "100%" if long_text else "160px",
                        },
                    ]
            item["parts"] = parts
            cells.append(item)
        out_rows.append({"cells": cells})
    return {
        "kind": BLOCK_TABLE,
        "key": f"{prefix}_info",
        "cols_mm": list(cols_mm),
        "rows": _reindex_rows(out_rows),
    }


def _simple_log_table(table: dict[str, Any]) -> bool:
    """识别「一行表头 + 其后全是空行」的简单记录表，避免把评估单误判成记录单。"""
    rows = table.get("rows") or []
    cols = len(table.get("cols_mm") or [])
    if not (2 <= len(rows) <= 60 and 2 <= cols <= 8):
        return False
    last_text = -1
    for index, row in enumerate(rows):
        if _row_text(row):
            last_text = index
    if last_text < 0 or len(rows) - last_text - 1 < 2:
        return False
    if any(_row_text(row) for row in rows[last_text + 1:]):
        return False
    head = rows[last_text].get("cells", [])
    texts = [_row_text({"cells": [cell]}).strip() for cell in head]
    if len(texts) != cols or any(not text for text in texts):
        return False
    # 表头及以上不能含勾选框/下划线字段，否则仍是复杂表单
    for row in rows[:last_text + 1]:
        for cell in row.get("cells", []):
            if any(part.get("type") for part in cell.get("parts") or []):
                return False
    return True


def docx_to_log(path: str | Path, sheet_code: str | None = None) -> dict[str, Any] | None:
    """把简单记录表转成 log 单据草稿；不是这类表则返回 None，交由普通导入处理。"""
    draft = docx_to_draft(path, sheet_code=sheet_code)
    sheets = draft.get("sheets") or []
    if len(sheets) != 1:
        return None
    schema = sheets[0]
    tables = [block for block in schema.get("blocks", []) if block.get("kind") == BLOCK_TABLE]
    if len(tables) != 1 or not _simple_log_table(tables[0]):
        return None
    table = tables[0]
    rows = table.get("rows") or []
    last = max(index for index, row in enumerate(rows) if _row_text(row))
    columns = [_row_text({"cells": [cell]}).strip() for cell in rows[last].get("cells", [])]
    code = str(schema["sheet"]["code"])
    prefix = re.sub(r"[^0-9a-zA-Z_]+", "_", code).strip("_") or "log"
    blocks: list[dict[str, Any]] = [
        block for block in schema.get("blocks", []) if block.get("kind") == BLOCK_TEXT
    ]
    if last > 0:
        blocks.append(_log_header_block(rows[:last], table.get("cols_mm") or [], prefix))
    cells: list[dict[str, Any]] = []
    for index, column in enumerate(columns):
        label = column[:24]
        if index == 0 and ("日期" in label or "时间" in label):
            parts = [{
                "type": FIELD_DATE,
                "key": field_key(f"{prefix}.row", "日期", 1),
                "label": "日期",
                "no_label": True,
                "options": [],
            }]
        else:
            parts = [{
                "type": FIELD_TEXTAREA,
                "key": field_key(f"{prefix}.row", label, index + 1),
                "label": label,
                "no_label": True,
                "options": [],
            }]
        cells.append({"text": "", "parts": parts})
    blocks.append({
        "kind": BLOCK_REPEAT,
        "key": f"{prefix}_rows",
        "columns": columns,
        "min_rows": 3,
        "cells": cells,
        "log_date": True,
    })
    schema["sheet"]["kind"] = SHEET_LOG
    schema["sheet"]["name"] = Path(path).stem[:24] or schema["sheet"]["name"]
    schema["sheet"]["stage"] = ""
    schema["sheet"]["stages"] = []
    schema["blocks"] = blocks
    return {"source": draft["source"], "source_hash": draft["source_hash"], "sheets": [schema]}


def docx_to_draft(path: str | Path, sheet_code: str | None = None) -> dict[str, Any]:
    """把一个 docx 转成待校对的草稿（含多张 sheet），不写原文件。"""
    source = Path(path)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    with zipfile.ZipFile(source) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    body = root.find(W + "body")
    if body is None:
        raise ValueError("docx 缺少 document body")

    base_code = re.sub(r"[^0-9a-zA-Z]+", "_", source.stem).strip("_") or "sheet"
    short_hash = digest[:8]
    blocks_before: list[dict[str, Any]] = []
    sheets: list[dict[str, Any]] = []
    for child in list(body):
        tag = child.tag.replace(W, "")
        if tag == "p":
            value = _text(child).strip()
            if value and not sheets:
                blocks_before.append({"kind": BLOCK_TEXT, "t": value[:200]})
            continue
        if tag != "tbl":
            continue
        index = len(sheets) + 1
        code = sheet_code or f"{base_code}_{short_hash}_s{index}"
        name, kind, stage = _sheet_meta(child, source.stem)
        table = _table_grid(child, re.sub(r"[^0-9a-zA-Z_]+", "_", code).strip("_") or "sheet")
        table["key"] = f"table_s{index}"
        table["stage"] = stage
        blocks = ([dict(block) for block in blocks_before] if index == 1 else []) + [table]
        sheets.append({
            "schema_version": SCHEMA_VERSION,
            "group_code": "rehab_forms",
            "sheet": {
                "code": code,
                "name": name,
                "stage": stage,
                "stages": [stage] if stage else [],
                "kind": kind,
                "page": {"size": "A4", "orientation": "portrait", "margin_mm": [15, 15, 15, 15]},
            },
            "blocks": blocks,
            "computed": {},
            "show_if": [],
        })

    # 评定时间分期单：模板里带「初期评定/中期评定/末期评定」勾选行，表示一份版式、
    # 三份独立记录。这类单不按 stage 拆块，保留完整一版，靠 period 字段区分三份单。
    for sheet in sheets:
        pfields = _period_fields(sheet)
        if pfields:
            sheet["sheet"]["period_mode"] = "assess_time"
            sheet["sheet"]["period_fields"] = pfields
            sheet["sheet"]["stages"] = []
            sheet["sheet"]["stage"] = ""

    # 单表三期：同一张表里用「初期/中期/末期康复评定」标题行分段时，先按行拆块，
    # 让每期成为独立 stage（设计器阶段复制、按就诊阶段填单都依赖 stage），共用表头只留一份。
    # period_mode 的单据已由上面标记为分期单，跳过拆块。
    for sheet in sheets:
        if sheet["sheet"]["kind"] != "assessment" or sheet["sheet"].get("period_mode"):
            continue
        expanded: list[dict[str, Any]] = []
        found_stages: list[str] = []
        for block in sheet["blocks"]:
            split = _split_inline_stages(block) if block.get("kind") == BLOCK_TABLE else None
            if split:
                expanded.extend(split)
                found_stages.extend(item["stage"] for item in split if item.get("stage"))
            else:
                expanded.append(block)
        if len(found_stages) >= 2:
            sheet["blocks"] = expanded
            ordered = [stage for stage in _STAGE_ORDER if stage in found_stages]
            sheet["sheet"]["stages"] = ordered
            sheet["sheet"]["stage"] = ""
            sheet["sheet"]["name"] = source.stem[:24]

    # 初期/中期/末期属于同一张评估单、分多次填写：合并成一份模板，
    # 每个阶段保留自己的字段前缀，避免填写值互相覆盖。
    stage_sheets = [
        item for item in sheets
        if item["sheet"]["kind"] == "assessment" and item["sheet"]["stage"] in _STAGE_ORDER
    ]
    if len(stage_sheets) >= 2:
        insert_at = min(sheets.index(item) for item in stage_sheets)
        merged = stage_sheets[0]
        stages = [item["sheet"]["stage"] for item in stage_sheets]
        merged["sheet"]["code"] = re.sub(r"_s\d+$", "", merged["sheet"]["code"]) or base_code
        merged["sheet"]["name"] = source.stem[:24]
        merged["sheet"]["stages"] = [stage for stage in _STAGE_ORDER if stage in stages]
        merged["sheet"]["stage"] = ""
        merged_blocks: list[dict[str, Any]] = []
        header_added = False
        for item, stage in zip(stage_sheets, stages):
            stage_blocks: list[dict[str, Any]] = []
            for block in item["blocks"]:
                if block.get("kind") != BLOCK_TABLE:
                    stage_blocks.append(dict(block))
                    continue
                header, body = _split_stage_table(block, stage)
                if header is not None and not header_added:
                    header["stage"] = ""
                    merged_blocks.append(header)
                    header_added = True
                stage_blocks.append(body)
            merged_blocks.extend(stage_blocks)
        merged["blocks"] = merged_blocks
        stage_ids = {id(item) for item in stage_sheets}
        sheets = [item for item in sheets if id(item) not in stage_ids]
        sheets.insert(min(insert_at, len(sheets)), merged)

    if not sheets:
        sheets.append({
            "schema_version": SCHEMA_VERSION,
            "group_code": "rehab_forms",
            "sheet": {
                "code": sheet_code or f"{base_code}_{short_hash}",
                "name": source.stem[:24],
                "stage": "",
                "kind": "assessment",
                "page": {"size": "A4", "orientation": "portrait", "margin_mm": [15, 15, 15, 15]},
            },
            "blocks": blocks_before or [{"kind": BLOCK_TEXT, "t": source.stem}],
            "computed": {},
            "show_if": [],
        })
    return {"source": source.name, "source_hash": digest, "sheets": sheets}


def docx_has_visuals(path: str | Path) -> bool:
    """是否含图片/图形，用于提示设计器改走 overlay 校对。"""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    return bool(root.findall(".//" + W + "drawing") or root.findall(".//" + W + "pict"))


__all__ = [
    "BLOCK_IMAGE", "FIELD_IMAGE", "default_docx_dir", "list_docx",
    "docx_to_draft", "docx_to_log", "docx_has_visuals",
]
