#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
康复医嘱 CSV 预处理 + 分层校验（流式读取、不入库）。

口径（2026-12-19 业务口径修订）：
  1. 日期统一输出 ISO 秒级：YYYY-MM-DD HH:MM:SS（源为 D/M/YYYY H:M:S[.fff]）
  2. D = 不同「发生日期」的天数（按日期去重，不看时刻），仅作统计，不再判异常
  3. 【核心】数量 = 实际治疗次数，以源数据实际执行记录为准。
     频次系数 × D 这套「理论次数」不再用于判异常：患者中途好转/加重不再继续、
     合并收费、少计/多计、体位（躺=1.5 坐=1）/加时导致小数、各设备自带计价单位
     全部属正常业务形态，只统计不判异常。
  4. 临嘱：全部只做一次治疗/一次评估，不创建治疗记录单。
  5. 只保留两类「标记异常」（按实际数据记录，但打标记供人工核查）：
     - 已执行但结束时间为空（近期未结束 / 历史忘记关医嘱）
     - 已撤销但有收费数量
  其余行级硬错误（列数/关键字段/数量非数字/日期无法解析/发生早于开始/结束早于开始）
  仍为真异常。

输出（out-dir）：
  summary.json            各层校验计数、分布、口径统计
  row_anomalies.csv       行级硬异常明细（每类限量样例）
  order_anomalies.csv     医嘱级硬异常明细
  flagged_anomalies.csv   标记异常明细（按实际记录，供核查）
  allowed_business.csv    正常业务形态（仅统计，不判异常）
  anomalies_report.txt    可直接阅读的分层异常清单
  console                 分层摘要

用法：
  python preprocess_orders.py
  python preprocess_orders.py --files a.csv b.csv --out-dir /tmp/report --sample 20
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache

DEFAULT_FILES = [
    "/Users/gaoyanliang/Downloads/25年康复类医嘱.csv",
    "/Users/gaoyanliang/Downloads/26年康复类医嘱.csv",
]
DEFAULT_OUT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "preprocess_report"
)

# 2026-12-18 数据列从 23 扩到 29：新增 年龄/性别/床号/医嘱id/病人病区/病人病区id。
# 关键：医嘱id 是「一次医嘱开立」的全局唯一号（实测 183,215 个、零空值、零跨住院id/项目/开始时间），
# 作为 his_order_id 唯一键；原「医嘱项目id」降为 item_code（项目字典编码，跨患者重复）。
COLUMNS = [
    "病人住院id", "住院号", "年龄", "性别", "床号", "住院次数", "病人姓名",
    "医嘱id", "医嘱项目id", "医嘱名称", "频次", "医嘱标志", "医嘱开始执行时间",
    "医嘱结束时间", "医嘱状态", "收费项目名称", "数量", "计价单位", "发生日期",
    "病人科室id", "病人科室", "病人病区", "病人病区id", "开单科室", "执行科室",
    "计费人", "计费日期", "入院诊断", "出院诊断",
]
IDX = {name: i for i, name in enumerate(COLUMNS)}

# 频次 → 同一治疗日内的次数系数（一次治疗一次扣费；None 表示无法量化）
# D 已吸收频次间隔语义：隔日一次/每48小时一次/三日一次/每周六次，
# 只要发生了就是一个 D 日、扣费一次，故系数统一为 1。
# 只有「每日N次」表示同一天做 N 次，系数才是 N。
FREQ_PER_DAY = {
    "每日一次": 1.0, "每日二次": 2.0, "每日三次": 3.0,
    "每日四次": 4.0, "每日六次": 6.0,
    "一次": 1.0, "持续性/日": 1.0,
    "隔日一次": 1.0, "每48小时一次": 1.0, "三日一次": 1.0,
    "每周六次": 1.0,
    "需要时": None, "不定时": None,
}
COUNT_UNIT = "次"  # 唯一适用「次数=系数×D」的计价单位

KEY_FIELDS = ["病人住院id", "住院号", "住院次数", "医嘱id", "医嘱项目id", "医嘱名称",
              "频次", "发生日期"]


@lru_cache(maxsize=200_000)
def parse_dt(s: str):
    """把 D/M/YYYY H:M:S[.fff] 或 YYYY-MM-DD HH:MM:SS 解析为 datetime。"""
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S",
                "%d/%m/%Y", "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def iso(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


class Collector:
    """异常收集：全量计数 + 每类限量样例。"""

    def __init__(self, sample_n: int):
        self.sample_n = sample_n
        self.count = Counter()
        self.samples = defaultdict(list)

    def add(self, code: str, payload: dict):
        self.count[code] += 1
        if len(self.samples[code]) < self.sample_n:
            self.samples[code].append(payload)

    def as_dict(self):
        return {
            "count": dict(self.count.most_common()),
            "samples": {k: v for k, v in self.samples.items()},
        }


# 异常码说明（用于可读报告）
# 行级/医嘱级硬错误：数据本身矛盾，需人工核查
ROW_LABELS = {
    "R01_COL_COUNT": "列数不等于29列",
    "R02_EMPTY_KEY": "关键字段为空",
    "R03_QTY_NOT_POSITIVE": "数量≤0",
    "R05_QTY_NOT_NUMBER": "数量非数字",
    "R06_DATE_PARSE_FAIL": "日期无法解析",
    "R07_OCCUR_BEFORE_START": "发生日期早于医嘱开始",
    "HDR_COLUMN_MISMATCH": "表头与预期不符",
}
ORDER_LABELS = {
    "O03_TIME_END_BEFORE_START": "结束时间早于开始时间",
}

# 标记异常：按实际数据记录医嘱状态，但打标记供人工核查（2026-12-19 口径）
FLAGGED_LABELS = {
    "F01_END_EMPTY_EXECUTED": "长嘱已执行但结束时间为空（近期未结束/历史忘关，按实际记录+标记）",
    "F02_CANCELLED_WITH_QTY": "已撤销但有收费数量（按实际记录+标记）",
}

# 正常业务形态：只统计、不算异常（2026-12-19 口径大幅扩充）
# 核心：数量=实际治疗次数，频次×D 等式、小数、单位、临嘱多记录均属正常
ALLOWED_LABELS = {
    "A01_OCCUR_AFTER_END_LATE_FEE": "行级：发生日期晚于医嘱结束（隔天扣费，正常）",
    "A02_D_GT_SPAN_LATE_FEE": "医嘱级：D>有效期跨度（同源隔天扣费，正常）",
    "R04_QTY_FRACTIONAL": "行级：数量为小数（体位/加时，如躺位1.5，正常）",
    "R08_OCCUR_AFTER_END": "行级：发生日期晚于医嘱结束（正常）",
    "R09_FREQ_UNKNOWN": "行级：频次不在已知字典（不影响按实际数量记录）",
    "Q01_QTY_EQ_EXPECTED": "数量 == 次数系数×D（正常）",
    "Q02_QTY_LT_EXPECTED": "数量 < 次数系数×D（少计，中途停止，正常）",
    "Q03_QTY_GT_EXPECTED": "数量 > 次数系数×D（多计，正常）",
    "Q04_ROWS_LT_QTY_MERGED": "记录数 < 数量（合并收费，正常）",
    "Q05_ROWS_GT_QTY_SPLIT": "记录数 > 数量（拆分收费，正常）",
    "Q06_ROWS_NE_EXPECTED": "记录数 ≠ 次数系数×D（按实际治疗次数记录，正常）",
    "U01_NON_COUNT_UNIT": "非「次」计价单位（各设备自有单位，以数量为准，正常）",
    "U02_MULTI_UNIT": "同一医嘱多种计价单位（正常）",
    "U03_FREQ_NOT_QUANTIFIABLE": "频次无法量化（需要时/不定时，按实际记录，正常）",
    "O02_TIME_END_EMPTY_OTHER": "长嘱结束时间为空（非已执行，近期未结束，正常）",
    "S02_MULTI_CHARGE_NAME": "同一医嘱多个收费项目名（正常）",
    "S03_CROSS_YEAR_ORDER": "同一医嘱跨两个年度文件（正常）",
    "T01_TEMP_MULTI_ROWS": "临嘱多条执行记录（一次治疗分部位收费，正常）",
    "T03_TEMP_SPAN_GT_ONE_DAY": "临嘱跨多日（按实际记录，正常）",
}


def main():
    ap = argparse.ArgumentParser(description="康复医嘱流式预处理与分层校验（不入库）")
    ap.add_argument("--files", nargs="+", default=DEFAULT_FILES)
    ap.add_argument("--out-dir", default=DEFAULT_OUT)
    ap.add_argument("--sample", type=int, default=8, help="每类异常保留的样例条数")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    row = Collector(args.sample)       # 行级硬错误
    order = Collector(args.sample)     # 医嘱级硬错误
    flagged = Collector(args.sample)   # 标记异常（按实际记录+标记）
    allowed = Collector(args.sample)   # 正常业务形态（仅统计）

    total_rows = 0
    flag_counter, status_counter = Counter(), Counter()
    unit_counter, freq_counter = Counter(), Counter()
    d_hist, qty_hist, span_hist = Counter(), Counter(), Counter()
    ratio_hist = Counter()
    long_orders = temp_orders = 0
    orders = {}

    for path in args.files:
        fname = os.path.basename(path)
        with open(path, encoding="utf-8-sig", newline="") as f:
            rd = csv.reader(f)
            header = next(rd)
            if header != COLUMNS:
                row.add("HDR_COLUMN_MISMATCH", {"file": fname, "header": str(header)})
            for lineno, r in enumerate(rd, start=2):
                total_rows += 1
                base = {"file": fname, "line": lineno, "row": r}
                if len(r) != len(COLUMNS):
                    row.add("R01_COL_COUNT", base)
                    continue

                g = lambda name: r[IDX[name]].strip()
                p_id, visit, pid = g("病人住院id"), g("住院次数"), g("医嘱id")
                item_code = g("医嘱项目id")  # 项目字典编码（不唯一，仅作 item_code）
                name, flag, freq = g("医嘱名称"), g("医嘱标志"), g("频次")
                status = g("医嘱状态")
                start_s, end_s = g("医嘱开始执行时间"), g("医嘱结束时间")
                occur_s, qty_s, unit = g("发生日期"), g("数量"), g("计价单位")
                charge = g("收费项目名称")
                dept = g("病人科室")

                flag_counter[flag] += 1
                status_counter[status] += 1
                freq_counter[freq] += 1
                unit_counter[unit] += 1

                # ---- 行级基础校验 ----
                for k in KEY_FIELDS:
                    if not g(k):
                        row.add("R02_EMPTY_KEY", {**base, "field": k})
                try:
                    qty = float(qty_s)
                    if qty <= 0:
                        row.add("R03_QTY_NOT_POSITIVE", base)
                    if qty != int(qty):
                        # 小数=体位（躺1.5/坐1）/加时，正常业务形态（2026-12-19 口径）
                        allowed.add("R04_QTY_FRACTIONAL", base)
                except ValueError:
                    qty = 0.0
                    row.add("R05_QTY_NOT_NUMBER", base)

                start, end, occur = parse_dt(start_s), parse_dt(end_s), parse_dt(occur_s)
                for tag, raw, dt in (("start", start_s, start),
                                     ("end", end_s, end),
                                     ("occur", occur_s, occur)):
                    if raw and dt is None:
                        row.add("R06_DATE_PARSE_FAIL", {**base, "field": tag, "raw": raw})
                if occur is not None and start is not None and occur.date() < start.date():
                    row.add("R07_OCCUR_BEFORE_START", base)
                if occur is not None and end is not None and occur.date() > end.date():
                    # 隔天扣费导致发生日期晚于结束，正常业务形态
                    allowed.add("A01_OCCUR_AFTER_END_LATE_FEE", base)
                if freq not in FREQ_PER_DAY:
                    # 频次不影响按实际数量记录，正常
                    allowed.add("R09_FREQ_UNKNOWN", base)

                # ---- 医嘱聚合：以全局唯一的「医嘱id」为键（2026-12-18 新增字段）----
                key = (p_id, pid)  # (病人住院id, 医嘱id)
                o = orders.get(key)
                if o is None:
                    o = {
                        "patient_id": g("住院号"), "visit": visit, "visit_no": p_id,
                        "pid": pid, "item_code": item_code, "name": name,
                        "flag": flag, "freq": freq,
                        "gender": g("性别"), "age": g("年龄"),
                        "ward": g("病人病区"), "bed": g("床号"),
                        "status": set(), "unit": set(), "charge_name": set(),
                        "start": iso(start), "end": iso(end),
                        "start_dt": start, "end_dt": end,
                        "rows": 0, "qty": 0.0, "dates": set(),
                        "dept": dept, "files": set(),
                    }
                    orders[key] = o
                o["status"].add(status)
                o["unit"].add(unit)
                o["charge_name"].add(charge)
                o["dept"] = o["dept"] or dept
                o["files"].add(fname)
                if end is not None and (o["end_dt"] is None or end > o["end_dt"]):
                    o["end_dt"] = end
                    o["end"] = iso(end)
                o["rows"] += 1
                o["qty"] += qty
                if occur is not None:
                    o["dates"].add(occur.date())

    # ---- 医嘱级分层校验 ----
    for key, o in orders.items():
        flag, dates = o["flag"], o["dates"]
        d = len(dates)
        d_hist[d] += 1
        qty_hist[int(o["qty"])] += 1
        start, end = o["start_dt"], o["end_dt"]
        span = (end.date() - start.date()).days + 1 if (start and end) else None
        if span is not None:
            span_hist[span] += 1

        units = sorted(o["unit"])
        payload = {
            "patient_id": o["patient_id"], "visit": o["visit"],
            "visit_no": o["visit_no"], "pid": o["pid"], "name": o["name"],
            "flag": flag, "freq": o["freq"], "status": "/".join(sorted(o["status"])),
            "gender": o.get("gender", ""), "age": o.get("age", ""), "ward": o.get("ward", ""),
            "start": o["start"], "end": o["end"], "D": d,
            "span_days": span, "rows": o["rows"], "qty": o["qty"],
            "unit": "/".join(units), "charge_name": "/".join(sorted(o["charge_name"])),
            "files": "/".join(sorted(o["files"])), "dept": o["dept"],
            "expected": "",
        }

        if flag == "长嘱":
            long_orders += 1
            # L1 时间逻辑：只有「结束早于开始」是硬错误；结束为空按状态分流
            if end is None:
                if "已执行" in o["status"]:
                    # 标记异常：按实际数据记录，但打标记供人工核查
                    flagged.add("F01_END_EMPTY_EXECUTED", payload)
                else:
                    # 非已执行（近期未结束），正常业务形态
                    allowed.add("O02_TIME_END_EMPTY_OTHER", payload)
            elif end < start:
                order.add("O03_TIME_END_BEFORE_START", payload)
            if span is not None and d > span:
                # D>跨度同源于隔天扣费，正常
                allowed.add("A02_D_GT_SPAN_LATE_FEE", payload)

            coeff = FREQ_PER_DAY.get(o["freq"])
            expected = coeff * d if (coeff is not None and d) else None
            if expected is not None:
                payload["expected"] = round(expected, 2)
                ratio_hist[round(o["qty"] / expected, 1)] += 1

            # L2 次数口径：数量=实际治疗次数，全部改为正常统计，不再判异常
            if units == [COUNT_UNIT]:
                if expected is not None:
                    if abs(o["qty"] - expected) < 1e-6:
                        allowed.add("Q01_QTY_EQ_EXPECTED", payload)
                    elif o["qty"] < expected:
                        allowed.add("Q02_QTY_LT_EXPECTED", payload)
                    else:
                        allowed.add("Q03_QTY_GT_EXPECTED", payload)
                if o["rows"] < o["qty"]:
                    allowed.add("Q04_ROWS_LT_QTY_MERGED", payload)
                elif o["rows"] > o["qty"]:
                    allowed.add("Q05_ROWS_GT_QTY_SPLIT", payload)
                if expected is not None and abs(o["rows"] - expected) > 1e-6:
                    allowed.add("Q06_ROWS_NE_EXPECTED", payload)
            else:
                allowed.add("U01_NON_COUNT_UNIT", payload)
            if len(units) > 1:
                allowed.add("U02_MULTI_UNIT", payload)
            if coeff is None:
                allowed.add("U03_FREQ_NOT_QUANTIFIABLE", payload)

            # L3 其他：撤销有收费=标记异常；多项目名/跨年=正常
            if "已撤销" in o["status"] and o["qty"] > 0:
                flagged.add("F02_CANCELLED_WITH_QTY", payload)
            if len(o["charge_name"]) > 1:
                allowed.add("S02_MULTI_CHARGE_NAME", payload)
            if len(o["files"]) > 1:
                allowed.add("S03_CROSS_YEAR_ORDER", payload)
        else:
            # 临嘱：一次治疗分部位/多记录/跨日均属正常，只统计不判异常
            temp_orders += 1
            if o["rows"] > 1:
                allowed.add("T01_TEMP_MULTI_ROWS", payload)
            if span is not None and span > 1:
                allowed.add("T03_TEMP_SPAN_GT_ONE_DAY", payload)

    summary = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "files": [os.path.basename(p) for p in args.files],
        "total_rows": total_rows,
        "total_orders": len(orders),
        "long_orders": long_orders,
        "temp_orders": temp_orders,
        "row_anomalies": row.as_dict(),
        "order_anomalies": order.as_dict(),
        "flagged_anomalies": flagged.as_dict(),
        "allowed_business": allowed.as_dict(),
        "distributions": {
            "flag": dict(flag_counter), "status": dict(status_counter),
            "unit": dict(unit_counter.most_common()),
            "freq": dict(freq_counter.most_common()),
            "D": dict(sorted(d_hist.items())),
            "qty_per_order": dict(sorted(qty_hist.items())[:60]),
            "span_days": dict(sorted(span_hist.items())[:60]),
            "qty_over_expected_ratio": dict(sorted(ratio_hist.items())),
        },
    }
    with open(os.path.join(args.out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    def write_detail(path, collector, fields):
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["异常码", "样例序号"] + fields)
            for code in sorted(collector.samples):
                for i, s in enumerate(collector.samples[code], 1):
                    w.writerow([code, i] + [s.get(k, "") for k in fields])

    write_detail(
        os.path.join(args.out_dir, "row_anomalies.csv"), row,
        ["file", "line", "field", "raw", "医嘱名称", "频次", "医嘱标志",
         "医嘱开始执行时间", "医嘱结束时间", "数量", "计价单位", "发生日期"],
    )
    order_fields = ["patient_id", "visit_no", "visit", "pid", "name", "flag",
                    "freq", "status", "start", "end", "D", "span_days", "rows",
                    "qty", "expected", "unit", "charge_name", "dept", "files",
                    "gender", "age", "ward"]
    write_detail(os.path.join(args.out_dir, "order_anomalies.csv"), order, order_fields)
    write_detail(os.path.join(args.out_dir, "flagged_anomalies.csv"), flagged, order_fields)
    write_detail(
        os.path.join(args.out_dir, "allowed_business.csv"), allowed,
        ["file", "line", "patient_id", "name", "freq", "start", "end",
         "D", "span_days", "rows", "qty", "expected", "unit", "发生日期", "计价单位"],
    )

    # 可读报告
    lines = [
        "康复医嘱数据分层校验报告（不入库，仅校验）",
        "=" * 64,
        f"生成时间：{summary['generated_at']}",
        f"数据文件：{', '.join(summary['files'])}",
        f"扫描行数：{total_rows:,}   聚合医嘱：{len(orders):,}（长嘱 {long_orders:,} / 临嘱 {temp_orders:,}）",
        "",
        "口径（2026-12-19 修订）：数量=实际治疗次数，以源数据实际执行为准。",
        "      频次系数×D 不再用于判异常（中途停止/合并收费/少计多计/小数体位加时/",
        "      各设备自有单位均属正常）；只保留 2 类标记异常需人工核查。",
        "",
        "【层1】数据硬错误（行级/医嘱级，需人工核查）",
        "-" * 64,
    ]
    for k, v in row.count.most_common():
        lines.append(f"  {ROW_LABELS.get(k, k):32s} {v:>9,}  ({k})")
    for k, v in order.count.most_common():
        lines.append(f"  {ORDER_LABELS.get(k, k):36s} {v:>9,}  ({k})")
    if not row.count and not order.count:
        lines.append("  无")
    lines += ["", "【层2】标记异常（按实际数据记录 + 打标记，供人工核查）", "-" * 64]
    for k, v in flagged.count.most_common():
        lines.append(f"  {FLAGGED_LABELS.get(k, k):44s} {v:>9,}  ({k})")
    if not flagged.count:
        lines.append("  无")
    lines += ["", "【层3】正常业务形态（仅统计，不判异常）", "-" * 64]
    for k, v in allowed.count.most_common():
        lines.append(f"  {ALLOWED_LABELS.get(k, k):42s} {v:>9,}  ({k})")
    if not allowed.count:
        lines.append("  无")
    lines += [
        "",
        "说明：",
        "  - 数量小数（R04）：体位（躺1.5/坐1）/加时导致，正常，按实际数量记录。",
        "  - 非「次」单位（U01/U02）：各治疗设备自有计价单位，以校验数量为准。",
        "  - Q 系列：数量/记录数与 次数系数×D 不符一律正常，以实际治疗次数记录；",
        "    患者中途好转/加重不再继续治疗属正常业务形态。",
        "  - 隔天扣费：发生日期晚于结束（含 D>跨度）均为正常，只统计。",
        "  - F01 已执行但结束时间为空：近期医嘱可能治疗未结束；历史数据可能医生忘关，",
        "    按实际状态记录并标记。F02 已撤销但有收费：按实际记录并标记。",
        "  - O02 结束时间为空（非已执行）：近期医嘱未结束，正常。",
        "  - 临嘱：一次治疗分部位/多记录/跨日均正常，不建治疗记录单。",
        "  - 明细见 row_anomalies.csv / order_anomalies.csv / flagged_anomalies.csv /",
        "    allowed_business.csv；完整计数见 summary.json。",
    ]
    with open(os.path.join(args.out_dir, "anomalies_report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    # 控制台
    print("\n".join(lines))


if __name__ == "__main__":
    main()
