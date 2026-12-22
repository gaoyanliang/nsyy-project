#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
康复医嘱试点导入：挑完全干净的患者，组装完整单子+治疗记录，先演练出报告（不写库）。

口径（2026-12-17/18 用户确认）：
  - 只挑「完全干净」患者：其每条长嘱都满足 数量==次数系数×D，且无
    少计/多计/撤销收费/结束时间为空/小数数量/发生日期早于开始；
    临嘱只做一次（单行、单个发生日期）。合并收费(记录数<数量)不算异常。
  - D=不同发生日期天数；隔日/48小时/三日/每周六次系数=1，每日N次系数=N。
  - 生成到「元数据+内容」层：住院/医嘱/计划 + 评定单实例+阶段会话 +
    真实表单填充内容(form_session/form_record) + 治疗记录流水。
  - 本脚本只演练输出报告，不写任何库表。确认后再用 --write 版本正式导入。

输出（out-dir）：
  dry_run_report.json   完整组装数据（可直接对照入库）
  dry_run_report.txt    可读摘要
  console               摘要

用法：
  python dry_run_import.py                       # 默认15个患者
  python dry_run_import.py --patients 20 --seed 7
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

import sys

from preprocess_orders import COLUMNS, IDX, FREQ_PER_DAY, COUNT_UNIT, parse_dt, iso

# 把项目根加入 sys.path，复用线上同一套匹配规则，保证演练==线上行为
_PROJECT_ROOT = str(Path(__file__).resolve().parents[4])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
from gylapi.api.rehab.record import rules as clinical_rules
from gylapi.api.rehab.clinical_config import GENERAL_ASSESS_MAPPINGS

DEFAULT_FILES = [
    "/Users/gaoyanliang/Downloads/25年康复类医嘱.csv",
    "/Users/gaoyanliang/Downloads/26年康复类医嘱.csv",
]
DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dry_run_report")
ENV_FILE = Path(__file__).resolve().parents[4] / "config" / "gyl.env.local"  # data->rehab->api->gylapi->项目根

# 中文单据名锚点（与 clinical_config 一致）
SPECIAL_CANDIDATES = {
    "swallow": ["吞咽障碍康复评定单"],
    "speech": ["构音障碍康复评定单", "失语症康复评定单（WAB）"],
    "cognitive": ["MMSE康复评定单", "MOCA认知康复评定单", "Loewenstein认知功能康复评定单"],
}
SPECIAL_KEYWORDS = {"swallow": "吞咽", "speech": "言语", "cognitive": "认知"}
GENERAL_DOC_NAMES = [
    "神经康复评定单", "帕金森病康复评定单", "脊髓损伤康复评定单", "骨病康复评定单",
    "膝关节置换康复评定单", "髋关节置换康复评定单", "心脏康复评定单", "肺功能康复评定单",
    "疼痛康复评定单", "妇产康复评定单", "盆底康复评定单", "肿瘤康复评定单", "烧伤康复评定单",
]

# 2026-12-18 用户逐例核对后指定的模板修正（仅作用于这批试点数据，不改线上全局规则/配置种子）。
# 根因：match_general_template 按组最高分取胜者、同分按组名字母序，出院诊断多 ICD 时
# 骨病组(ORTHO) 与心/肺组(CARDIO) 同分会被 CARDIO 抢走；这里对试点样本定点纠正。
# key=住院号(patient_id)，value=中文锚点名；命中时 reason=manual_override 留痕。
MANUAL_TEMPLATE_OVERRIDE = {
    "211785": "骨病康复评定单",  # 腰痛 M54.502
    "136442": "骨病康复评定单",  # 骨质疏松 M81.900
    "448703": "神经康复评定单",  # 头晕 R42.x00x004（规则误落心脏）
    "433839": "神经康复评定单",  # 腹痛 R10.402（规则误落骨病）
}


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def load_published_templates(env: dict[str, str]) -> list[dict]:
    """读库里已发布模板，解析 schema，返回 {template_id,sheet_code,name,schema,fields}。"""
    import pymysql
    conn = pymysql.connect(
        host=env["GYL_DB_HOST"], port=int(env["GYL_DB_PORT"]), user=env["GYL_DB_USER"],
        password=env["GYL_DB_PASSWORD"], database=env["GYL_DB_NAME"],
        charset="utf8mb4", connect_timeout=5,
    )
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT template_id,sheet_code,name,version,schema_json FROM rehab_form_template "
            "WHERE status='published' AND deleted=0 ORDER BY name,version DESC"
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    result = []
    for tid, code, name, ver, sj in rows:
        sch = json.loads(sj) if isinstance(sj, str) else (sj or {})
        fields = extract_fields(sch)
        result.append({
            "template_id": int(tid), "sheet_code": code, "name": name,
            "version": int(ver), "schema": sch, "fields": fields,
            "period_mode": (sch.get("sheet") or {}).get("period_mode", ""),
            "kind": (sch.get("sheet") or {}).get("kind", ""),
        })
    return result


def extract_fields(schema: dict) -> list[dict]:
    """从 schema.blocks[].rows[].cells[].parts[] 提取可填字段。"""
    fields: list[dict] = []
    for block in schema.get("blocks") or []:
        for row in block.get("rows") or []:
            for cell in row.get("cells") or []:
                for part in cell.get("parts") or []:
                    key = part.get("key")
                    if not key:
                        continue
                    fields.append({
                        "key": key, "type": part.get("type", "text"),
                        "label": part.get("label", ""),
                        "options": part.get("options") or [],
                        "computed": part.get("computed", ""),
                        "required": bool(part.get("required")),
                    })
    return fields


def name_to_code_map(templates: list[dict]) -> dict[str, str]:
    """中文单据名 -> 真实 sheet_code。库里模板名前缀是『南阳南石医院』。"""
    mapping: dict[str, str] = {}
    for t in templates:
        raw = t["name"].replace("南阳南石医院", "").strip()
        # 归一：评估单/评定单 视为同一锚点
        alias = raw.replace("评估单", "评定单")
        for anchor in GENERAL_DOC_NAMES + [x for v in SPECIAL_CANDIDATES.values() for x in v]:
            if alias == anchor or anchor in alias or alias in anchor:
                mapping.setdefault(anchor, t["sheet_code"])
        mapping.setdefault(raw, t["sheet_code"])
        mapping.setdefault(alias, t["sheet_code"])
    return mapping


# ---------------------------------------------------------------------------
# 患者筛选：流式扫描，按 (住院号, 病人住院id) 聚合，挑完全干净者
# ---------------------------------------------------------------------------
def scan_clean_patients(files: list[str], wanted: int, seed: int) -> tuple[list[dict], dict]:
    # patient -> {info, orders:{order_id: agg}, bad:bool, reasons:set}
    patients: dict[tuple[str, str], dict] = {}
    totals = {"rows": 0, "patients": 0, "clean": 0}

    for path in files:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rd = csv.reader(f)
            next(rd)
            for r in rd:
                if len(r) != len(COLUMNS):
                    continue
                totals["rows"] += 1
                g = lambda n: r[IDX[n]].strip()
                patient_id = g("住院号")
                visit_no = g("病人住院id")
                order_id = g("医嘱id")       # 全局唯一（一次医嘱开立）
                item_code = g("医嘱项目id")  # 项目字典编码（跨患者重复）
                if not patient_id or not visit_no or not order_id:
                    continue
                key = (patient_id, visit_no)
                p = patients.get(key)
                if p is None:
                    p = {
                        "patient_id": patient_id, "visit_no": visit_no,
                        "visit_seq": g("住院次数"), "patient_name": g("病人姓名"),
                        "gender": g("性别"), "age": g("年龄"), "bed": g("床号"),
                        "ward_name": g("病人病区"), "ward_code": g("病人病区id"),
                        "dept_code": g("病人科室id"), "dept_name": g("病人科室"),
                        "diagnosis_admit": g("入院诊断"),
                        "diagnosis_discharge": g("出院诊断"),
                        "orders": {}, "bad": False, "reasons": set(),
                        "depts": set(), "diags": set(),
                    }
                    patients[key] = p
                p["depts"].add(g("病人科室"))
                if g("入院诊断"):
                    p["diags"].add(g("入院诊断"))

                flag = g("医嘱标志")
                freq = g("频次")
                status = g("医嘱状态")
                unit = g("计价单位")
                try:
                    qty = float(g("数量"))
                except ValueError:
                    qty = 0.0
                    p["bad"] = True
                    p["reasons"].add("数量非数字")
                if qty != int(qty):
                    # 小数=体位/加时，正常业务形态（2026-12-19 口径），不剔除
                    pass
                start = parse_dt(g("医嘱开始执行时间"))
                end = parse_dt(g("医嘱结束时间"))
                occur = parse_dt(g("发生日期"))

                # 医嘱级聚合键：全局唯一的「医嘱id」（2026-12-18 新增字段）
                okey = order_id
                o = p["orders"].get(okey)
                if o is None:
                    o = {
                        "his_order_id": order_id, "item_code": item_code,
                        "order_type": "temp" if flag == "临嘱" else "long",
                        "item_name": g("医嘱名称"), "charge_name": g("收费项目名称"),
                        "frequency_text": freq, "unit": unit, "flag": flag,
                        "start_at": iso(start), "end_at": iso(end), "status": status,
                        "rows": 0, "qty": 0.0, "dates": set(), "qty_by_date": {},
                        "biller": g("计费人"), "dept_code": g("病人科室id"),
                        "dept_name": g("病人科室"),                         "exec_dept": g("执行科室"),
                        "charge_date": iso(parse_dt(g("计费日期"))),
                        "diagnosis": g("入院诊断") or g("出院诊断"),
                        "anomaly_flags": [],  # 标记异常：按实际数据记录+标记，不剔除
                    }
                    p["orders"][okey] = o
                o["rows"] += 1
                o["qty"] += qty
                if occur:
                    o["dates"].add(occur.date())
                    o["qty_by_date"][occur.date()] = o["qty_by_date"].get(occur.date(), 0.0) + qty

                # 逐行硬异常：仅保留发生日期早于开始（数据矛盾）
                if occur and start and occur.date() < start.date():
                    p["bad"] = True
                    p["reasons"].add("发生日期早于开始")
                # 已撤销但有收费：按实际数据记录 + 标记异常，不剔除
                if status == "已撤销" and qty > 0:
                    o["anomaly_flags"].append("已撤销但有收费")

    totals["patients"] = len(patients)

    # 医嘱级判定（2026-12-19 口径）：数量=实际治疗次数，不再用 频次×D 剔除患者。
    # 仅「结束早于开始」这类数据矛盾仍剔除；两类情形按实际记录+标记异常。
    for p in patients.values():
        for o in p["orders"].values():
            d = len(o["dates"])
            o["D"] = d
            coeff = FREQ_PER_DAY.get(o["frequency_text"])
            expected = coeff * d if (coeff is not None and d) else 0
            o["expected"] = expected
            if o["order_type"] == "long":
                if not o["end_at"]:
                    # 长嘱结束时间为空：已执行=忘记关医嘱(标记)；非已执行=近期未结束(正常)
                    if "已执行" in o["status"]:
                        o["anomaly_flags"].append("已执行但结束时间为空")
                else:
                    s_dt, e_dt = parse_dt(o["start_at"]), parse_dt(o["end_at"])
                    if s_dt and e_dt and e_dt < s_dt:
                        p["bad"] = True
                        p["reasons"].add("结束时间早于开始")
                # 次数/单位/频次不符均属正常业务形态，不再剔除、不再标记
            # 临嘱多记录/跨日按实际记录，不剔除
        p["reasons"] = sorted(p["reasons"])
        p["anomaly_flags"] = sorted({f for o in p["orders"].values() for f in o["anomaly_flags"]})

    clean = [p for p in patients.values() if not p["bad"] and p["orders"]]
    totals["clean"] = len(clean)

    # 为可复现，按种子随机取样；优先取医嘱数适中(2~8)且 D 合理的样本，避免超大患者
    random.seed(seed)
    eligible = [p for p in clean if 1 <= len(p["orders"]) <= 8]
    if len(eligible) < wanted:
        eligible = clean[:]
    random.shuffle(eligible)
    picked = eligible[:wanted]
    return picked, totals


# ---------------------------------------------------------------------------
# 组装：模板匹配 + 表单填充值 + 治疗记录
# ---------------------------------------------------------------------------
def build_mapping_rows(name_map: dict[str, str]) -> list[dict]:
    """用配置种子 + 真实 sheet_code 构造映射行，喂给线上同一套匹配规则。"""
    rows = []
    for doc_name, group, icd, diag, dept, priority in GENERAL_ASSESS_MAPPINGS:
        code = name_map.get(doc_name, doc_name)  # 未匹配到时退回锚点名（演练可见）
        rows.append({
            "sheet_code": code, "sheet_name": doc_name, "clinical_group": group,
            "icd_prefixes": icd, "diag_keywords": diag, "dept_keywords": dept,
            "priority": priority, "enabled": 1,
        })
    return rows


def pick_general_template(p: dict, mapping_rows: list[dict], templates: list[dict],
                          name_map: dict[str, str]) -> dict | None:
    """按科室+诊断+ICD 用线上规则选单，返回 {anchor, template, code, reason, group}。
    试点样本若命中 MANUAL_TEMPLATE_OVERRIDE，则以人工指定模板覆盖（留痕 manual_override）。"""
    diagnosis = (p["diagnosis_admit"] + " " + p["diagnosis_discharge"]).strip()
    result = clinical_rules.match_general_template(
        diagnosis, p["dept_name"], mapping_rows, is_new=False,
    )
    # 试点定点覆盖：用户逐例核对后指定，仅作用于这批数据
    override_anchor = MANUAL_TEMPLATE_OVERRIDE.get(p["patient_id"])
    if override_anchor:
        override_code = name_map.get(override_anchor)
        if override_code:
            result = dict(result)
            result["sheet_code"] = override_code
            result["reason"] = "manual_override"
            result["need_review"] = 0
    code = result["sheet_code"]
    tmpl = next((t for t in templates if t["sheet_code"] == code), None)
    # 反查中文锚点名用于报告展示
    anchor = ""
    for doc_name, *_ in GENERAL_ASSESS_MAPPINGS:
        if name_map.get(doc_name) == code:
            anchor = doc_name
            break
    if not anchor:
        anchor = tmpl["name"].replace("南阳南石医院", "") if tmpl else code
    return {
        "anchor": anchor or "(未匹配)", "template": tmpl, "code": code,
        "reason": result["reason"], "group": result["clinical_group"],
        "need_review": result["need_review"],
    }


def detect_special(item_names: list[str]) -> str:
    for stype in ("swallow", "speech", "cognitive"):
        kw = SPECIAL_KEYWORDS[stype]
        if any(kw in n for n in item_names):
            return stype
    return ""


def _stable(p: dict, key: str, bucket: int) -> int:
    """基于患者+字段的确定性伪随机整数 [0,bucket)，避免进程随机化导致同值漂移。"""
    raw = f"{p.get('patient_id','')}|{key}|{bucket}".encode("utf-8")
    return int(hashlib.md5(raw).hexdigest(), 16) % max(1, bucket)


def _number_value(label: str, key: str, p: dict, rnd: float):
    """临床合理数值：评分/量表/肌力/关节活动度按各自量程给值。"""
    u = label.upper()
    if "NRS" in u:                       # 数字疼痛评分 0-10
        return 1 + int(rnd * 5)
    if "BERG" in u:                      # Berg 平衡量表 0-56
        return 30 + int(rnd * 20)
    if "BATHER" in u or "BARTHEL" in u or "指数" in label:  # 日常生活能力 0-100
        return 55 + int(rnd * 30)
    if "洼田" in label or "饮水" in label:  # 洼田饮水试验 1-5 级
        return 1 + int(rnd * 2)
    if "发音时间" in label:
        return 5 + int(rnd * 8)
    if "分钟" in label:
        return 10 + int(rnd * 20)
    # 通用「数值」：肌力/活动度/评分，给合理正数区间，绝非清一色 0
    return 1 + int(rnd * 5)


def _text_value(label: str, key: str, p: dict):
    """文本填空：部位/活动度/分级/睡眠等按临床常识给真实感值。"""
    if label == "部位" or "受限部位" in label:
        return ["腰部", "左下肢", "右下肢", "左肩关节", "右膝关节", "颈椎", "左踝关节"][_stable(p, key, 7)]
    if label == "活动度":
        return ["0-90°", "0-120°", "0-60°", "0-150°"][_stable(p, key, 4)]
    if "级" in label:  # 肩前屈级/髋屈曲级 等肌力分级
        return f"{3 + _stable(p, key, 3)}级"
    if label == "文化程度":
        return ["小学", "初中", "高中", "大专"][_stable(p, key, 4)]
    if label in ("睡眠", "大便", "小便"):
        return "正常"
    if label in ("呼吸支持后", "自主呼吸时", "封气切管后"):
        return "平稳"
    if label == "数值":
        return str(1 + _stable(p, key, 5))
    if "填空" in label:
        return ["良好", "尚可", "一般", "较好"][_stable(p, key, 4)]
    if "手术名称" in label:
        return ["冠状动脉支架植入术", "髋关节置换术", "腹腔镜手术", "开颅血肿清除术"][_stable(p, key, 4)]
    if "评估结果" in label:
        # 量表评估结果：MMSE / GAD-7 / PHQ-9 / PSQI 等，给合理分级描述
        return ["正常范围", "轻度异常", "中度异常"][_stable(p, key, 3)]
    if "步行距离" in label:
        return f"{250 + _stable(p, key, 20) * 10} m"
    return ""


def _textarea_value(p: dict, key: str) -> str:
    texts = [
        "患者意识清楚，精神尚可，生命体征平稳，积极配合康复治疗。",
        "患者神志清，言语可，肢体活动较入院时改善，继续目前康复方案。",
        "经康复治疗后功能较前好转，无明显不适主诉，嘱坚持康复训练。",
    ]
    return texts[_stable(p, key, len(texts))]


def gen_field_value(field: dict, p: dict, phase: str, ctx: dict | None = None) -> object:
    """生成真实感字段值：患者信息取真实数据，其余按临床常识填合理值。
    绝不出现「演练/模拟/填充/占位」等字眼。"""
    typ = field["type"]
    label = (field.get("label") or "").strip()
    key = field.get("key") or ""
    ctx = ctx or {}
    rnd = _stable(p, key, 1000) / 1000.0

    # --- 患者真实信息 ---
    if "姓名" in label:
        return p.get("patient_name", "")
    if "性别" in label:
        return p.get("gender", "")
    if "年龄" in label:
        return p.get("age", "")
    if "床号" in label:
        return p.get("bed", "")
    if "病区" in label:
        return p.get("ward_name", "")
    if "住院号" in label:
        return p.get("patient_id", "")
    if "科室" in label:
        return p.get("dept_name", "")
    if "诊断" in label:
        return p.get("diagnosis_admit", "") or p.get("diagnosis", "")
    if any(k in label for k in ("评定人", "评定医师", "医师", "治疗师")):
        return ctx.get("operator") or p.get("biller") or "刘春敏"
    if "日期" in label or label in ("日期时间", "发病日期", "评定时间"):
        return ctx.get("assess_date") or date.today().isoformat()

    # --- 分期评定勾选：按 phase 精确对应初/中/末期 ---
    if typ == "checkbox":
        if "初期" in label:
            return phase == "initial"
        if "中期" in label:
            return phase == "mid"
        if "末期" in label:
            return phase == "final"
        if label in ("无", "未见", "阴性"):
            return False
        return _stable(p, key, 100) < 35  # 其余按确定性概率勾选

    if typ in ("number", "score"):
        return _number_value(label, key, p, rnd)
    if typ == "computed":
        return 0
    if typ in ("radio", "select", "choice") and field.get("options"):
        opts = field["options"]
        if label == "分期":
            return opts[min({"initial": 0, "mid": 1, "final": 2}[phase], len(opts) - 1)]
        return opts[_stable(p, key, len(opts))]
    if typ == "check_other":
        return False
    if typ == "textarea":
        return _textarea_value(p, key)
    if typ == "text":
        return _text_value(label, key, p)
    return ""


# 选项约束（2026-12-18 用户确认）：
#   1) 除「康复诊断/康复治疗计划/康复治疗方案」三个段落外，所有选项按单选提供模拟数据；
#   2) 日常生活能力（ADL）：各分项分数之和 = 改良 Barthel 总分，且只勾总分对应的一档；
#   3) 平衡功能：坐位、立位各只勾一个等级。
EXEMPT_SECTIONS = ("康复诊断", "康复治疗计划", "康复治疗方案")
ADL_ITEMS = [
    ("修饰", [0, 5]), ("穿衣", [0, 5, 10]), ("使用厕所", [0, 5, 10]),
    ("控制大便", [0, 5, 10]), ("洗澡", [0, 5]), ("进食", [0, 5, 10]),
    ("上下楼梯", [0, 5, 10]), ("控制小便", [0, 5, 10]),
    ("转移", [0, 5, 10, 15]), ("行走", [0, 5, 10, 15]),
]
ADL_LEVEL_KEYS = ("ADL完全依赖", "ADL严重依赖", "ADL中度依赖", "ADL轻度依赖", "ADL完全自理")
ADL_LEVEL_TARGETS = ([45, 50, 55, 60], [70, 75, 80, 85, 90], [95, 100])


def _parts_of(schema: dict):
    """按 schema 顺序产出 (block,row,cell,part)，附带所在段落标题。"""
    section = ""
    for bi, block in enumerate(schema.get("blocks") or []):
        for ri, row in enumerate(block.get("rows") or []):
            for ci, cell in enumerate(row.get("cells") or []):
                for part in cell.get("parts") or []:
                    text = (part.get("t") or "").strip()
                    if any(s in text for s in EXEMPT_SECTIONS):
                        section = text.rstrip("：: \n")
                    elif text.startswith("康复评定"):
                        section = ""
                    yield bi, ri, ci, part, section


def _adl_constraints(tmpl: dict, values: dict, p: dict, phase: str) -> bool:
    """ADL 分项分数→总分→唯一档位；返回是否命中 ADL 段落。"""
    schema = tmpl["schema"]
    total_key = ""
    level_keys: list[str] = []
    subscore: list[tuple[str, list[int]]] = []
    status_keys: dict[str, str] = {}
    adl_row = -1
    for bi, ri, ci, part, _ in _parts_of(schema):
        label = str(part.get("label") or "")
        low = label.lower()
        if part.get("type") == "number" and ("bather" in low or "barthel" in low or "指数" in label):
            total_key = part.get("key") or ""
            adl_row = ri
        if part.get("type") == "checkbox" and any(k in label for k in ADL_LEVEL_KEYS):
            level_keys.append(part.get("key") or "")
        if part.get("type") == "checkbox" and label in ("不合作", "正常", "异常") and not status_keys:
            status_keys[label] = part.get("key") or ""
    if not total_key or not level_keys:
        return False
    # 分项：ADL 总分行之后 3 行内，cell 的文本前缀含项目名的 number
    for block in schema.get("blocks") or []:
        for ri, row in enumerate(block.get("rows") or []):
            if ri <= adl_row or ri > adl_row + 3:
                continue
            for cell in row.get("cells") or []:
                parts = cell.get("parts") or []
                prefix = "".join(str(p2.get("t") or "") for p2 in parts)
                for part in parts:
                    if part.get("type") != "number" or (part.get("label") or "") != "数值":
                        continue
                    for item_name, allowed in ADL_ITEMS:
                        if item_name in prefix:
                            subscore.append((part.get("key") or "", allowed))
                            break
    if not subscore:
        return False
    targets = ADL_LEVEL_TARGETS[{"initial": 0, "mid": 1, "final": 2}.get(phase, 0)]
    target = targets[_stable(p, total_key + phase, len(targets))]
    # 确定性分配：反复采样分项，直到和等于目标（目标为 5 的倍数，必可分配）
    chosen: list[int] = []
    for attempt in range(200):
        chosen = [allowed[_stable(p, f"adl|{key}|{phase}|{attempt}", len(allowed))]
                  for key, allowed in subscore]
        if sum(chosen) == target:
            break
    else:
        # 兜底：按最大能力比例分配后补齐差额
        chosen = [allowed[-1] for _, allowed in subscore]
        deficit = sum(chosen) - target
        for idx in range(len(chosen) - 1, -1, -1):
            while deficit > 0 and chosen[idx] > 0:
                chosen[idx] -= 5
                deficit -= 5
                if chosen[idx] not in subscore[idx][1]:
                    chosen[idx] += 5
                    deficit += 5
                    break
    values[total_key] = target
    for (key, _), score in zip(subscore, chosen):
        values[key] = score
    for key in level_keys:
        values[key] = False
    for key, label in zip(level_keys, ADL_LEVEL_KEYS):
        if (label == "ADL完全依赖" and target <= 20) or \
           (label == "ADL严重依赖" and 21 <= target <= 60) or \
           (label == "ADL中度依赖" and 61 <= target <= 90) or \
           (label == "ADL轻度依赖" and 91 <= target <= 99) or \
           (label == "ADL完全自理" and target == 100):
            values[key] = True
            break
    for label, key in status_keys.items():
        values[key] = (label == ("正常" if target >= 91 else "异常"))
    return True


def _balance_constraints(tmpl: dict, values: dict, p: dict, phase: str) -> None:
    """平衡功能：坐位、立位各自只选一个等级；康复进展随期别提高。"""
    schema = tmpl["schema"]
    groups: dict[str, list[tuple[str, str]]] = {"status": [], "sit": [], "stand": []}
    current = "status"
    balance_row: tuple[int, int] | None = None
    for bi, ri, ci, part, _ in _parts_of(schema):
        text = (part.get("t") or "").strip()
        if "平衡功能" in text:
            balance_row = (bi, ri)
        if balance_row is None or (bi, ri) != balance_row:
            continue
        if "坐位" in text:
            current = "sit"
        if "立位" in text:
            current = "stand"
        if part.get("type") == "checkbox" and (part.get("label") or ""):
            groups[current].append((part.get("label") or "", part.get("key") or ""))
    if not groups["sit"] or not groups["stand"]:
        return
    base = {"initial": 1, "mid": 2, "final": 2}[phase]
    grades = {}
    for name in ("sit", "stand"):
        opts = groups[name]
        idx = min(base + _stable(p, f"balance|{name}|{phase}", 2), len(opts) - 1)
        grades[name] = idx
        for i, (label, key) in enumerate(opts):
            values[key] = (i == idx)
    for label, key in groups["status"]:
        values[key] = (label == ("正常" if grades["sit"] >= 2 and grades["stand"] >= 1 else "异常"))


def _single_choice_constraints(tmpl: dict, values: dict, p: dict, phase: str) -> None:
    """非豁免段落：同一行的连续复选框只保留一个勾选。"""
    schema = tmpl["schema"]
    _adl_constraints(tmpl, values, p, phase)
    _balance_constraints(tmpl, values, p, phase)
    for bi, block in enumerate(schema.get("blocks") or []):
        section = ""
        for ri, row in enumerate(block.get("rows") or []):
            texts = [str(p2.get("t") or "") + " " + str(p2.get("label") or "")
                     for cell in row.get("cells") or []
                     for p2 in cell.get("parts") or []]
            joined = " ".join(texts)
            if any(s in joined for s in EXEMPT_SECTIONS):
                section = next(s for s in EXEMPT_SECTIONS if s in joined)
            elif joined.startswith("康复评定"):
                section = ""
            if section:
                continue
            if "平衡功能" in joined or "ADL" in joined or "bather" in joined.lower() or "依赖" in joined:
                continue  # 已由 ADL / 平衡专项目标处理
            keys = [p2.get("key") for cell in row.get("cells") or []
                    for p2 in cell.get("parts") or []
                    if p2.get("type") == "checkbox" and p2.get("key")]
            if len(keys) < 2:
                continue
            true_keys = [k for k in keys if values.get(k)]
            if not true_keys:
                continue
            keep = true_keys[_stable(p, "|".join(keys), len(true_keys))]
            for k in keys:
                values[k] = (k == keep)


def _phase_from_values(values: dict) -> str:
    for key, val in values.items():
        if "分期" in key or "phase" in key.lower():
            if val in ("初期", "initial"):
                return "initial"
            if val in ("中期", "mid"):
                return "mid"
            if val in ("末期", "final"):
                return "final"
    return "initial"


def _schema_parts(schema: dict):
    """按 schema 顺序产出所有 part（含 table rows.cells.parts 与 repeat cells.parts）。"""
    for block in schema.get("blocks") or []:
        if block.get("kind") == "repeat":
            for cell in block.get("cells") or []:
                for part in cell.get("parts") or []:
                    yield part
        else:
            for row in block.get("rows") or []:
                for cell in row.get("cells") or []:
                    for part in cell.get("parts") or []:
                        yield part


def _eval_computed(expr, values):
    """computed 求值：sum/max/min/avg(key,...) 与四则表达式(含字段 key)；失败返回空。"""
    import re
    expr = str(expr or "").strip()
    if not expr:
        return ""
    m = re.match(r"^(sum|max|min|avg)\((.*)\)$", expr, re.I)
    if m:
        fn, inner = m.group(1).lower(), m.group(2)
        nums = []
        for tok in [x.strip() for x in inner.split(",") if x.strip()]:
            v = values.get(tok)
            try:
                nums.append(float(v))
            except (TypeError, ValueError):
                pass
        if not nums:
            return ""
        return {"sum": sum, "max": max, "min": min,
                "avg": lambda x: sum(x) / len(x)}[fn](nums)
    # bmi(体重kg, 身高[, 单位])：身高>3 视为 cm，也可第三参 1=cm / 2=m（与前端 evalComputed 一致）
    m = re.match(r"^bmi\((.*)\)$", expr, re.I)
    if m:
        args = [x.strip() for x in m.group(1).split(",")]
        if len(args) >= 2:
            def _num(tok):
                try:
                    return float(values.get(tok))
                except (TypeError, ValueError):
                    return 0.0
            weight, height = _num(args[0]), _num(args[1])
            unit = args[2] if len(args) >= 3 else ""
            if height > 0 and weight > 0:
                m_h = height / 100 if (unit in ("1", "cm") or (not unit and height > 3)) else height
                if m_h > 0:
                    return round(weight / (m_h * m_h), 3)
        return ""
    if re.fullmatch(r"[A-Za-z0-9_+\-*/(). ]+", expr):
        def repl(mk):
            k = mk.group(0)
            v = values.get(k)
            return str(v) if isinstance(v, (int, float)) and str(v) not in ("", "None") else "0"
        substituted = re.sub(r"[A-Za-z_][A-Za-z0-9_]*", repl, expr)
        if re.fullmatch(r"[0-9.+\-*/() ]+", substituted):
            try:
                result = eval(substituted, {"__builtins__": {}}, {})
                if isinstance(result, (int, float)):
                    return round(float(result), 2) if float(result) != int(result) else int(result)
            except (ZeroDivisionError, SyntaxError, ValueError, TypeError):
                pass
    v = values.get(expr)
    return v if v not in (None, "") else ""


def _eval_computed_grade(part, values, schema):
    """复刻前端 evalGrade：count 模式统计目标值个数，value 模式按区间映射。"""
    import re
    rules_raw = str(part.get("grade_rules") or "")
    rules = []
    num = r"-?\d+(?:\.\d+)?"
    for line in rules_raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(rf"^(>=|<=|>|<)?\s*({num})\s*[-~]\s*({num})\s*[:：]\s*(.+)$", line)
        if m:
            rules.append(("range", float(m.group(2)), float(m.group(3)), m.group(4).strip()))
            continue
        m2 = re.match(rf"^(>=|<=|>|<)\s*({num})\s*[:：]\s*(.+)$", line)
        if m2:
            rules.append((m2.group(1), float(m2.group(2)), None, m2.group(3).strip()))
            continue
        m3 = re.match(rf"^({num})\s*[:：]\s*(.+)$", line)
        if m3:
            rules.append(("eq", float(m3.group(1)), None, m3.group(2).strip()))

    def grade(n):
        for r in rules:
            if r[0] == "range" and r[1] <= n <= r[2]:
                return r[3]
            if r[0] == ">=" and n >= r[1]:
                return r[3]
            if r[0] == "<=" and n <= r[1]:
                return r[3]
            if r[0] == ">" and n > r[1]:
                return r[3]
            if r[0] == "<" and n < r[1]:
                return r[3]
            if r[0] == "eq" and n == r[1]:
                return r[3]
        return ""

    if part.get("grade_mode") == "value":
        k = str(part.get("grade_value_field") or "").strip()
        raw = values.get(k)
        try:
            n = float(raw)
        except (TypeError, ValueError):
            return ""
        return grade(n) or f"{n}（未命中区间）"
    target = str(part.get("grade_target") if part.get("grade_target") is not None else "a").strip()
    cfg = [x.strip() for x in str(part.get("grade_fields") or "").split(",") if x.strip()]
    if cfg:
        keys = cfg
    else:
        keys = []
        for pp in _schema_parts(schema):
            if pp.get("key") and pp.get("key") != part.get("key") and \
               pp.get("type") not in ("computed_grade", "radio_result") and (pp.get("options") or []):
                keys.append(pp["key"])
    filled = 0
    count = 0
    for k in keys:
        val = values.get(k)
        if val is None or str(val).strip() == "":
            continue
        filled += 1
        if str(val).strip() == target:
            count += 1
    if not filled:
        return ""
    return grade(count) or f"{count} 项{target}"


def _extra_value(part, values, p, ctx):
    """为 gen_field_value 未覆盖的新控件类型生成值。None 表示交回 gen_field_value。"""
    typ = part.get("type")
    key = part.get("key") or ""
    opts = part.get("options") or []
    if typ == "radio_result":
        if not opts:
            return ""
        for prefer in ("正常", "无", "阴性", "未见异常"):
            if prefer in opts:
                return prefer
        return opts[_stable(p, key, len(opts))]
    if typ == "date":
        return ctx.get("assess_date") or date.today().isoformat()
    if typ == "datetime_sec":
        return (ctx.get("assess_date") or date.today().isoformat()) + " 09:30:00"
    if typ == "time":
        return "09:30"
    if typ == "check_other":
        return False
    if typ == "signature":
        return ctx.get("operator") or p.get("biller") or "刘春敏"
    if typ in ("computed", "computed_grade"):
        return ""  # 稍后按全量 values 统一计算
    return None


def build_form_values(tmpl: dict, p: dict, phase: str, ctx: dict | None = None) -> dict:
    ctx = ctx or {}
    schema = tmpl["schema"]
    values = {}
    # 第一遍：按 schema 全量 part 填值（覆盖复选/文本等原有类型 + 新控件类型）
    for part in _schema_parts(schema):
        key = part.get("key")
        if not key:
            continue
        typ = part.get("type")
        if typ in ("radio_result", "date", "datetime_sec", "time", "check_other", "signature",
                   "computed", "computed_grade"):
            extra = _extra_value(part, values, p, ctx)
            values[key] = extra if extra is not None else ""
        elif part.get("computed"):
            continue  # computed 表达式字段不手工填，第二遍统一算
        else:
            f = {"type": typ, "label": part.get("label", ""), "key": key,
                 "options": part.get("options") or [], "computed": part.get("computed", "")}
            values[key] = gen_field_value(f, p, phase, ctx)
    # 第二遍：computed / computed_grade 多轮迭代至收敛（查看态不重算，必须预填）
    comp_parts = [part for part in _schema_parts(schema)
                  if part.get("type") in ("computed", "computed_grade") and part.get("key")]
    for _ in range(6):
        for part in comp_parts:
            key = part["key"]
            if part.get("type") == "computed":
                values[key] = _eval_computed(part.get("computed"), values)
            else:
                values[key] = _eval_computed_grade(part, values, schema)
    # period_mode 分期模板：填入期别标记字段
    sheet = schema.get("sheet") or {}
    pf = sheet.get("period_fields") or {}
    if sheet.get("period_mode") == "assess_time" and phase in pf:
        values[pf[phase]] = phase
    # 选项约束：ADL 分项/总分/档位、平衡坐位/立位、其余选项单选
    _single_choice_constraints(tmpl, values, p, phase)
    # 保证期别标记不被约束覆盖
    if sheet.get("period_mode") == "assess_time" and phase in pf:
        values[pf[phase]] = phase
    return values


def assemble_patient(p: dict, templates: list[dict], name_map: dict[str, str],
                     mapping_rows: list[dict]) -> dict:
    """组装单个患者的完整入库数据包（演练，不落库）。"""
    orders = sorted(p["orders"].values(), key=lambda o: o["start_at"] or "")
    # 住院
    visit = {
        "patient_id": p["patient_id"], "visit_no": p["visit_no"],
        "visit_seq": int(p["visit_seq"] or 0), "patient_name": p["patient_name"],
        "gender": p.get("gender", ""), "age": p.get("age", ""), "bed": p.get("bed", ""),
        "ward_name": p.get("ward_name", ""), "ward_code": p.get("ward_code", ""),
        "dept_code": p["dept_code"], "dept_name": p["dept_name"],
        "diagnosis_admit": p["diagnosis_admit"],
        "diagnosis_discharge": p["diagnosis_discharge"],
        "admit_date": (parse_dt(orders[0]["start_at"]).date().isoformat() if orders and parse_dt(orders[0]["start_at"]) else None),
    }
    # 医嘱 + 计划 + 治疗记录
    # 状态口径（2026-12-18 修正）：历史导入的源「医嘱状态」全部是「已停止」，
    # 不能再硬编码 active/synced。按设计文档 §5.3 状态机映射：
    #   已停止 → 长嘱 stopped / 临嘱 completed；已执行 → active；已撤销 → cancelled。
    # 计划随医嘱结束而完成 → completed（治疗计划已执行完毕）。
    def _order_status(raw: str, order_type: str) -> str:
        if raw == "已撤销":
            return "cancelled"
        if raw == "已停止":
            return "completed" if order_type == "temp" else "stopped"
        if raw == "已执行":
            return "completed" if order_type == "temp" else "active"
        return "synced"

    out_orders, plans, cycles, treat_logs = [], [], [], []
    for idx, o in enumerate(orders):
        coeff = FREQ_PER_DAY.get(o["frequency_text"], 1) or 1
        expected = coeff * o["D"] if o["D"] else int(o["qty"])
        order = {
            "his_order_id": o["his_order_id"], "his_version": "1",
            "patient_id": p["patient_id"], "visit_no": p["visit_no"],
            "visit_seq": visit["visit_seq"], "patient_name": p["patient_name"],
            "order_type": o["order_type"], "item_code": o.get("item_code", ""),
            "item_name": o["item_name"], "start_at": o["start_at"],
            "end_at": o["end_at"] or None, "frequency_text": o["frequency_text"],
            "frequency_per_day": coeff, "status": _order_status(o.get("status", ""), o["order_type"]),
            "dept_code": o["dept_code"], "dept_name": o["dept_name"],
            "diagnosis": o["diagnosis"], "D": o["D"], "qty": o["qty"],
            "anomaly_flags": o.get("anomaly_flags", []),
        }
        out_orders.append(order)
        plan = {
            "plan_id": idx + 1,  # 演练内序号，正式入库用自增
            "his_order_id": o["his_order_id"], "patient_id": p["patient_id"],
            "visit_no": p["visit_no"], "order_type": o["order_type"],
            "item_name": o["item_name"], "start_at": o["start_at"], "end_at": o["end_at"] or None,
            "planned_sessions": expected, "done_sessions": int(o["qty"]), "done_days": o["D"],
            "is_first": 1 if idx == 0 else 0,
            "special_type": detect_special([o["item_name"]]),
            "status": "completed" if order["status"] in ("stopped", "completed") else "active",
        }
        plans.append(plan)
        # 长嘱建记录单周期 + 治疗记录流水（每条发生日期一条）
        if o["order_type"] == "long":
            cycle = {"cycle_id": idx + 1, "plan_id": idx + 1, "seq": 1,
                     "start_date": o["start_at"][:10], "end_date": (o["end_at"] or "")[:10] or None}
            cycles.append(cycle)
            for d in sorted(o["dates"]):
                treat_logs.append({
                    "cycle_id": idx + 1, "visit_no": p["visit_no"],
                    "his_order_id": o["his_order_id"], "patient_id": p["patient_id"],
                    "treat_date": d.isoformat(), "charge_item": o["charge_name"],
                    "exec_dept": o.get("exec_dept", ""), "biller": o["biller"],
                    "charge_qty": o.get("qty_by_date", {}).get(d, o["qty"] / max(1, len(o["dates"]))),
                    "charge_unit": o.get("unit", ""), "charge_date": o.get("charge_date") or None,
                    "source": "history_import", "status": "submitted",
                })

    # 评定单：通用一份（首个计划）+ 特殊项目各一份
    assessments = []
    if plans:
        first = plans[0]
        gp = pick_general_template(p, mapping_rows, templates, name_map)
        d = first["done_days"]
        phase_count = 3 if d >= 7 else 1
        general = {
            "kind": "general", "plan_id": first["plan_id"],
            "patient_id": p["patient_id"], "visit_no": p["visit_no"],
            "anchor": gp["anchor"], "template_code": gp["code"],
            "template_name": gp["template"]["name"] if gp["template"] else "",
            "template_id": gp["template"]["template_id"] if gp["template"] else None,
            "phase_count": phase_count, "reason": gp["reason"],
            "guardrail_group": gp["group"], "need_review": gp["need_review"],
        }
        general["phases"] = build_phases(general, templates, p, phase_count)
        assessments.append(general)
        for plan in plans:
            st = plan["special_type"]
            if not st:
                continue
            anchor = choose_special_anchor(st, [o["item_name"] for o in orders])
            code = name_map.get(anchor)
            tmpl = next((t for t in templates if t["sheet_code"] == code), None)
            sp = {
                "kind": "special", "special_type": st, "plan_id": plan["plan_id"],
                "patient_id": p["patient_id"], "visit_no": p["visit_no"],
                "anchor": anchor, "template_code": code or "",
                "template_name": tmpl["name"] if tmpl else "",
                "template_id": tmpl["template_id"] if tmpl else None,
                "phase_count": 3 if plan["done_days"] >= 7 else 1,
                "reason": "dry_run_special",
            }
            sp["phases"] = build_phases(sp, templates, p, sp["phase_count"])
            assessments.append(sp)

    return {
        "patient": p["patient_id"], "visit_no": p["visit_no"],
        "name": p["patient_name"], "dept": p["dept_name"],
        "diagnosis": p["diagnosis_admit"],
        "visit": visit, "orders": out_orders, "plans": plans,
        "cycles": cycles, "treat_logs": treat_logs, "assessments": assessments,
        "summary": {
            "orders": len(orders), "long_orders": sum(1 for o in orders if o["order_type"] == "long"),
            "temp_orders": sum(1 for o in orders if o["order_type"] == "temp"),
            "treat_logs": len(treat_logs), "assessments": len(assessments),
            "form_sessions": sum(len(a["phases"]) for a in assessments),
        },
    }


def choose_special_anchor(stype: str, item_names: list[str]) -> str:
    """特殊项目按名称细分词预选，否则取候选第一。"""
    candidates = SPECIAL_CANDIDATES[stype]
    joined = " ".join(item_names)
    if "构音" in joined:
        return "构音障碍康复评定单"
    if "WAB" in joined or "失语" in joined:
        return "失语症康复评定单（WAB）"
    if "MMSE" in joined:
        return "MMSE康复评定单"
    if "MOCA" in joined:
        return "MOCA认知康复评定单"
    if "Loewenstein" in joined:
        return "Loewenstein认知功能康复评定单"
    return candidates[0]


def build_phases(assessment: dict, templates: list[dict], p: dict, phase_count: int) -> list[dict]:
    """为每个阶段生成一个 form_session + form_record 填充内容。"""
    tmpl = next((t for t in templates if t["template_id"] == assessment["template_id"]), None)
    # 真实上下文：评定日期取该患者实际治疗日期区间，评定人取真实计费人。
    all_dates = sorted({d for o in p["orders"].values() for d in o.get("dates", set())})
    billers = [o.get("biller", "") for o in p["orders"].values() if o.get("biller")]
    operator = billers[0] if billers else "刘春敏"
    phases = []
    for phase in ("initial", "mid", "final")[: phase_count or 1]:
        if not tmpl:
            phases.append({"phase": phase, "template_id": None, "values": {}, "note": "模板未找到，无法填单"})
            continue
        # 初/中/末期分别取治疗期首/中/末的真实发生日期
        if all_dates:
            idx = {"initial": 0, "mid": len(all_dates) // 2, "final": len(all_dates) - 1}[phase]
            assess_date = all_dates[idx].isoformat()
        else:
            assess_date = date.today().isoformat()
        ctx = {"operator": operator, "assess_date": assess_date}
        values = build_form_values(tmpl, p, phase, ctx)
        phases.append({
            "phase": phase,
            "template_id": tmpl["template_id"], "template_code": tmpl["sheet_code"],
            "form_session": {"patient_id": p["patient_id"], "visit_no": p["visit_no"],
                             "stage": f"assess_{phase}"},
            "form_record": {"template_id": tmpl["template_id"], "period": phase if tmpl["period_mode"] == "assess_time" else "",
                            "values": values, "values_count": len(values)},
        })
    return phases


def main():
    ap = argparse.ArgumentParser(description="康复医嘱试点导入演练（不写库）")
    ap.add_argument("--files", nargs="+", default=DEFAULT_FILES)
    ap.add_argument("--out-dir", default=DEFAULT_OUT)
    ap.add_argument("--patients", type=int, default=15, help="挑选患者数(10-20)")
    ap.add_argument("--seed", type=int, default=20261217)
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)

    env = load_env()
    templates = load_published_templates(env)
    print(f"已发布模板 {len(templates)} 份")
    name_map = name_to_code_map(templates)
    mapping_rows = build_mapping_rows(name_map)

    picked, totals = scan_clean_patients(args.files, args.patients, args.seed)
    print(f"扫描 {totals['rows']:,} 行 → {totals['patients']:,} 患者，可导入 {totals['clean']:,} 个，选中 {len(picked)} 个")
    assemble_all = [assemble_patient(p, templates, name_map, mapping_rows) for p in picked]
    write_report(assemble_all, totals, args.out_dir)


def write_report(packets: list[dict], totals: dict, out_dir: str):
    """把组装结果写成 JSON + 可读报告。"""
    lines = [
        "康复医嘱试点导入 · 演练报告（未写库）",
        "=" * 68,
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"扫描：{totals['rows']:,} 行 / {totals['patients']:,} 患者；可导入 {totals['clean']:,} 个；选中 {len(packets)} 个",
        "",
        "口径（2026-12-19 修订）：数量=实际治疗次数，频次×D 不再用于剔除；",
        "      小数/单位/合并收费/中途停止/临嘱多记录均按实际数据记录；",
        "      「已执行结束时间为空」「已撤销有收费」按实际状态记录并打异常标记，不剔除。",
        "      本演练不写库。",
        "",
        "患者清单：",
        "-" * 68,
        f"  {'住院号':<10}{'姓名':<8}{'科室':<10}{'医嘱':>4}{'长/临':>7}{'治疗记录':>9}{'评定单':>7}{'填单会话':>9}  诊断",
    ]
    flagged_total = 0
    for p in packets:
        s = p["summary"]
        flags = sorted({f for o in p["orders"] for f in o.get("anomaly_flags", [])})
        flagged_total += len(flags)
        flag_txt = ("[" + "/".join(flags) + "]") if flags else ""
        lines.append(
            f"  {p['patient']:<10}{p['name']:<8}{p['dept'][:8]:<10}"
            f"{s['orders']:>4}{str(s['long_orders'])+'/'+str(s['temp_orders']):>7}"
            f"{s['treat_logs']:>9}{s['assessments']:>7}{s['form_sessions']:>9}  {p['diagnosis'][:20]:<22}{flag_txt}"
        )
    lines += ["", f"本批标记异常合计 {flagged_total} 处（按实际数据记录，不影响导入）。"]
    used = defaultdict(int)
    for p in packets:
        for a in p["assessments"]:
            used[a["anchor"]] += 1
    lines += ["", "评定单模板使用：", "-" * 68]
    for k, v in sorted(used.items(), key=lambda x: -x[1]):
        lines.append(f"  {k:28s} {v:>3} 份")
    if packets:
        sample = packets[0]
        lines += ["", f"样例：患者 {sample['patient']} 首份评定单第1期填充（前10字段）：", "-" * 68]
        for a in sample["assessments"][:1]:
            lines.append(f"  模板：{a['anchor']}  [{a['template_code']}]  阶段数={a['phase_count']}")
            for ph in a["phases"][:1]:
                for i, (k, v) in enumerate(ph.get("form_record", {}).get("values", {}).items()):
                    if i >= 10:
                        break
                    lines.append(f"    {k[:42]:<44} = {str(v)[:22]}")
    lines += [
        "", "说明：", "-" * 68,
        "  - 完整待写入数据见 dry_run_report.json（每患者含 visit/orders/plans/cycles/treat_logs/assessments）。",
        "  - plan_id/cycle_id 为演练序号，正式入库改用数据库自增并回填外键。",
        "  - 表单值为按字段类型生成的占位内容（姓名/住院号/诊断/科室取真实值），仅验证链路完整性。",
        "  - 确认后实现 --write：事务写入 + 外键回填 + 写前备份 + 回滚脚本。",
    ]
    with open(os.path.join(out_dir, "dry_run_report.json"), "w", encoding="utf-8") as f:
        json.dump({"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "totals": totals, "templates_used": dict(used), "patients": packets},
                  f, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "dry_run_report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
