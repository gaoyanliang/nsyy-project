"""康复临床纯函数规则层（无 DB、无 I/O、无模块级可变状态）。

覆盖设计稿 R4/R5/R6/R7/R11/R17 的判定逻辑，全部为可独立单测的纯函数：
- 特殊项目命中（按医嘱名称模糊包含，不用编码白名单）
- 多词命中优先级、多选一细分词预选、确定性随机
- 科室+诊断映射打分 + 大类护栏（神经诊断绝不落骨病模板）
- 频次解析、治疗天数分期判定
- 历次评估对比的可对比字段判定

常量全部来自 clinical_config（不可变对象），不在此模块保存任何状态。
"""

from __future__ import annotations

import hashlib
import re
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from .. import clinical_config as cfg

# ICD 码形如 I67.900 / G20 / Z47.8 / C34 等（字母+2位数字，可选.后缀）
_ICD_RE = re.compile(r"\b([A-TV-Z][0-9]{2}(?:\.[0-9A-Z]+)?)\b", re.IGNORECASE)

# 中文数字 → 阿拉伯数字（频次解析）
_CN_DIGITS = MappingProxyType({
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
})


def parse_diagnosis(raw: Any) -> tuple[list[str], str]:
    """从诊断串解析 ICD 码列表与中文文本。

    输入如 ``脑血管病(I67.900)、高血压(I10)`` 或纯中文，返回
    (icd_codes 大写标准化, 原文)。供 R5 打分用。
    """
    text = str(raw or "").strip()
    codes = [m.group(1).upper() for m in _ICD_RE.finditer(text)]
    # 去重保序
    seen: set[str] = set()
    unique: list[str] = []
    for code in codes:
        if code not in seen:
            seen.add(code)
            unique.append(code)
    return unique, text


def parse_visit_seq(value: Any) -> int:
    """解析住院次数为正整数；无法解析返回 0（未知）。"""
    if value in (None, ""):
        return 0
    try:
        n = int(str(value).strip())
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def parse_frequency(text: Any) -> tuple[int, str]:
    """解析频次原文为 (每日次数, 规范化描述)。

    支持「每日一次 / 每日二次 / qd / bid / 一次 / 每日2次」等；无法解析时
    返回 (1, 原文) 并保留原文供告警。临嘱「一次」固定为 1。
    """
    raw = str(text or "").strip()
    if not raw:
        return 1, ""
    # 阿拉伯数字：每日2次 / 每日 4 次 / bid×3
    m = re.search(r"每日\s*(\d+)\s*次", raw)
    if m:
        return max(1, min(int(m.group(1)), 20)), raw
    # 中文数字：每日二次 / 每日四次
    m = re.search(r"每日\s*([一二两三四五六七八九十])\s*次", raw)
    if m:
        return max(1, _CN_DIGITS.get(m.group(1), 1)), raw
    # 英文缩写
    upper = raw.upper()
    if upper in ("QD", "Q24H"):
        return 1, raw
    if upper in ("BID", "Q12H"):
        return 2, raw
    if upper in ("TID", "Q8H"):
        return 3, raw
    if upper in ("QID", "Q6H"):
        return 4, raw
    if upper == "ONCE" or "一次" in raw:
        return 1, raw
    return 1, raw


def detect_special(item_name: Any) -> str:
    """按医嘱名称模糊匹配特殊项目（R6，纯名称判定，不用编码白名单）。

    三个关键词/优先级均为 clinical_config 中的不可变常量（吞咽/言语/认知），
    不再依赖 rehab_special_item 配置表——该表已废弃，判定口径固定、可复现。
    多个关键词同时命中时按 SPECIAL_PRIORITY 取首个（swallow<speech<cognitive）。
    """
    name = str(item_name or "")
    if not name:
        return ""
    hits: list[tuple[int, str]] = []
    for stype in cfg.SPECIAL_TYPES:
        keyword = cfg.SPECIAL_KEYWORDS[stype]
        priority = cfg.SPECIAL_PRIORITY[stype]
        if keyword and keyword in name:
            hits.append((priority, stype))
    if not hits:
        return ""
    hits.sort(key=lambda x: (x[0], cfg.SPECIAL_TYPES.index(x[1])))
    return hits[0][1]


def pick_subkeyword(item_name: Any, special_type: str) -> str:
    """多选一时按名称细分词预选模板（R11）；返回 doc_name，未命中返回空串。

    只从该特殊类型的候选集里选，避免「言语」医嘱里的「认知」词误选认知模板。
    """
    name = str(item_name or "")
    candidates = set(cfg.SPECIAL_CANDIDATES.get(special_type, ()))
    if not name or not candidates:
        return ""
    # 长词优先，避免「MOCA」先于「Loewenstein」之类歧义（按 key 长度降序）
    for word in sorted(cfg.SPECIAL_SUBKEYWORD_PICK, key=len, reverse=True):
        target = cfg.SPECIAL_SUBKEYWORD_PICK[word]
        if target in candidates and word.lower() in name.lower():
            return target
    return ""


def deterministic_pick(seed_parts: Sequence[Any], candidates: Sequence[str]) -> str:
    """历史数据多选一的确定性随机（R11/#13）。

    用 hashlib.md5 而非 Python 内置 hash —— 后者带进程随机盐，gunicorn 4 worker
    下结果不一致，会导致多次回填选出不同模板。相同 seed 必得相同结果。
    """
    if not candidates:
        return ""
    if len(candidates) == 1:
        return candidates[0]
    seed = "|".join(str(p or "") for p in seed_parts)
    digest = hashlib.md5(seed.encode("utf-8")).hexdigest()
    idx = int(digest, 16) % len(candidates)
    return candidates[idx]


def phase_count_from_days(done_days: int) -> int:
    """按执行天数 D 判定阶段数（R4/A2）：D>=7 归三期，否则仅首次。"""
    return 3 if int(done_days or 0) >= cfg.ASSESS_DAYS_FOR_THREE_PHASE else 1


def should_build_cycle(order_type: str) -> bool:
    """长嘱建记录单周期，临嘱不建（R2/#1）。"""
    return str(order_type or "") == cfg.ORDER_LONG


def mid_due(done_days: int) -> bool:
    """中期触发：执行天数达阈值（R7/#7）。"""
    return int(done_days or 0) >= cfg.MID_ASSESS_DAYS


def _split_keywords(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(k.strip() for k in str(raw).split(",") if k.strip())


def _prefix_hit_len(icd_codes: Sequence[str], prefixes: Sequence[str]) -> int:
    """返回最长 ICD 前缀命中长度；未命中返回 0。"""
    best = 0
    for code in icd_codes:
        for prefix in prefixes:
            p = prefix.strip().upper()
            if p and code.startswith(p) and len(p) > best:
                best = len(p)
    return best


def match_general_template(
    diagnosis: Any,
    dept_name: Any,
    mappings: Iterable[Mapping[str, Any]],
    *,
    is_new: bool,
) -> dict[str, Any]:
    """通用评定单科室+诊断映射（R5/#10）。

    打分：ICD 最长前缀命中 +100（含长度微调）、诊断关键词 +40、科室关键词 +20。
    按 clinical_group 汇总取组最高分 → 选获胜组 → 组内取最高分、同分按 priority。
    大类护栏：兜底模板必须来自同一获胜组，神经诊断绝不落骨病模板。

    Args:
        diagnosis: 诊断串（含 ICD 与中文名）
        dept_name: 科室名称
        mappings: DB 映射行（sheet_code/clinical_group/icd_prefixes/diag_keywords/
                  dept_keywords/priority/sheet_name）
        is_new: True=新数据（映射不到时不猜，返回 need_pick 让调用方生成待办）；
                False=老数据（强制兜底，受护栏约束，need_review=1）

    Returns:
        {sheet_code, clinical_group, reason, need_review, need_pick, score}
        reason ∈ icd_match/diag_kw/dept_kw/group_default/forced/manual_pick/unresolved
    """
    icd_codes, diag_text = parse_diagnosis(diagnosis)
    dept = str(dept_name or "")

    scored: list[dict[str, Any]] = []
    for row in mappings:
        if not bool(row.get("enabled", 1)):
            continue
        prefixes = _split_keywords(row.get("icd_prefixes"))
        diag_kws = _split_keywords(row.get("diag_keywords"))
        dept_kws = _split_keywords(row.get("dept_keywords"))
        icd_len = _prefix_hit_len(icd_codes, prefixes)
        diag_hit = any(k in diag_text for k in diag_kws)
        dept_hit = any(k in dept for k in dept_kws)
        score = (100 + icd_len) if icd_len else 0
        score += 40 if diag_hit else 0
        score += 20 if dept_hit else 0
        if icd_len:
            hit_reason = "icd_match"
        elif diag_hit:
            hit_reason = "diag_kw"
        elif dept_hit:
            hit_reason = "dept_kw"
        else:
            hit_reason = "group_default"
        scored.append({
            "sheet_code": str(row.get("sheet_code") or ""),
            "sheet_name": str(row.get("sheet_name") or ""),
            "clinical_group": str(row.get("clinical_group") or ""),
            "priority": int(row.get("priority") or 100),
            "score": score,
            "hit_reason": hit_reason,
        })

    def _pick(group_rows: list[dict[str, Any]]) -> dict[str, Any]:
        # 组内取最高分，同分按 priority 小者优先，再按 sheet_code 稳定排序
        return sorted(
            group_rows,
            key=lambda r: (-r["score"], r["priority"], r["sheet_code"]),
        )[0]

    any_hit = any(r["score"] > 0 for r in scored)
    if any_hit:
        # 按组汇总取组最高分
        group_best: dict[str, int] = {}
        for r in scored:
            g = r["clinical_group"]
            group_best[g] = max(group_best.get(g, 0), r["score"])
        winner_group = sorted(
            group_best,
            key=lambda g: (-group_best[g], g),
        )[0]
        chosen = _pick([r for r in scored if r["clinical_group"] == winner_group])
        return {
            "sheet_code": chosen["sheet_code"],
            "clinical_group": winner_group,
            "reason": chosen["hit_reason"],
            "need_review": 0,
            "need_pick": 0,
            "score": chosen["score"],
        }

    # 无任何关键词命中 → 走 ICD 首字母归类 → 兜底
    fallback_group = ""
    for code in icd_codes:
        g = cfg.ICD_FIRST_LETTER_GROUP.get(code[:1], "")
        if g:
            fallback_group = g
            break
    group_rows = [r for r in scored if r["clinical_group"] == fallback_group] if fallback_group else []

    if group_rows:
        # 首字母可归类：强制落该组默认模板，need_review=1（受护栏约束，同组）
        chosen = _pick(group_rows)
        return {
            "sheet_code": chosen["sheet_code"],
            "clinical_group": fallback_group,
            "reason": "forced",
            "need_review": 1,
            "need_pick": 0,
            "score": 0,
        }

    if is_new:
        # 新数据映射不到：不猜，让医生自己选（#10）
        return {
            "sheet_code": "",
            "clinical_group": "",
            "reason": "unresolved",
            "need_review": 0,
            "need_pick": 1,
            "score": 0,
        }

    # 老数据完全无线索：默认大类 + need_review（A14）
    group_rows = [r for r in scored if r["clinical_group"] == cfg.DEFAULT_FALLBACK_GROUP]
    if group_rows:
        chosen = _pick(group_rows)
        return {
            "sheet_code": chosen["sheet_code"],
            "clinical_group": cfg.DEFAULT_FALLBACK_GROUP,
            "reason": "forced",
            "need_review": 1,
            "need_pick": 0,
            "score": 0,
        }
    return {
        "sheet_code": "",
        "clinical_group": "",
        "reason": "unresolved",
        "need_review": 1,
        "need_pick": 0,
        "score": 0,
    }


def comparable_value(value: Any) -> bool:
    """判断字段值是否可作为趋势数值（R17）：数值型或可转 float 的字符串。"""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    text = str(value).strip()
    if not text:
        return False
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


def to_float(value: Any) -> float | None:
    """安全转 float，失败返回 None。"""
    if not comparable_value(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def resolve_direction(sheet_name: Any, field_key: Any, field_label: Any = "") -> str:
    """解析单个数值字段的分值方向（R17）。

    优先级：字段级 key/label 精确匹配 > 量表级单据名关键词 > neutral。
    未命中一律 neutral —— 医疗语义判断错了会误导医生，宁可不判。
    """
    key = str(field_key or "").strip().strip("：:").strip().lower()
    label = str(field_label or "").strip().strip("：:").strip().lower()
    hit = cfg.FIELD_DIRECTION_SEEDS.get(key) or cfg.FIELD_DIRECTION_SEEDS.get(label)
    if hit:
        return hit
    name = str(sheet_name or "").strip().lower()
    # 长词优先，避免短词先命中（如 fugl / fugl-meyer）
    for word in sorted(cfg.SHEET_DIRECTION_SEEDS, key=len, reverse=True):
        if word and word in name:
            return cfg.SHEET_DIRECTION_SEEDS[word]
    return cfg.DIRECTION_NEUTRAL


def change_semantics(direction: Any, delta: Any) -> dict[str, Any]:
    """把分值变化翻译成临床语义（R17 变化卡片，颜色不单独表意）。

    返回 direction / delta / semantics(better|worse|flat|neutral|unknown)
    / label(改善|需关注|持平|变化|无可比) / arrow / tone(good|bad|muted)。
    direction 非法统一按 neutral 处理；无可比数值不猜测。
    """
    direction = str(direction or cfg.DIRECTION_NEUTRAL)
    if direction not in cfg.VALID_DIRECTIONS:
        direction = cfg.DIRECTION_NEUTRAL
    num: float | None = None
    if delta is not None and delta != "":
        try:
            num = float(delta)
        except (TypeError, ValueError):
            num = None

    base = {"direction": direction, "delta": num}
    if num is None:
        return {**base, "semantics": "unknown", "label": "无可比", "arrow": "·", "tone": "muted"}
    if num == 0:
        return {**base, "semantics": "flat", "label": "持平", "arrow": "→", "tone": "muted"}

    up = num > 0
    if direction == cfg.DIRECTION_NEUTRAL:
        return {**base, "semantics": "neutral", "label": "变化",
                "arrow": "↑" if up else "↓", "tone": "muted"}
    better = up if direction == cfg.DIRECTION_HIGHER else not up
    return {
        **base,
        "semantics": "better" if better else "worse",
        "label": "改善" if better else "需关注",
        "arrow": "↑" if up else "↓",
        "tone": "good" if better else "bad",
    }
