#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为 19 个已发布文书模板各造 1 份带真实感的样例单据，供查看真实渲染效果。

需求（用户 2026-12-19 确认）：
  - 19 个 published 模板各 1 份单据，只做初期。
  - 挂到专用演示患者（patient_id=DEMO_TEMPLATE_SHOW，姓名“演示患者”），不污染现有数据。
  - 单据内填真实感数据：患者信息取演示患者档案，其余按临床常识；选项类按单选约束。
  - 默认为查看/展示用途：status=submitted，渲染走现有 renderTemplate(view)。

填值复用 dry_run_import.py 的成熟逻辑（gen_field_value/约束函数），并补齐
  radio_result / computed / computed_grade / date / datetime_sec / time 等类型：
  - radio_result：存选中项文字（查看态显示该文字）。
  - computed：按 schema.computed 规则预填（查看态不重算）。
  - computed_grade：按 grade_rules/grade_mode 预填分级文字（查看态不重算）。
  - 康复治疗记录单(template 62) 是 repeat 动态行，专门生成 7 行（日期递增、起止时间、
    治疗方案、疗效评价、备注、签名），key 规则与现有记录单一致（无后缀=第1行，#N=后续）。

安全：默认演练；--write 才写库。写前 mysqldump 备份 3 张表 + 生成按主键回滚脚本。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import dry_run_import as dri
from dry_run_import import load_env


def connect(env: dict):
    """与 dry_run_import 同源的直连方式（原 gen_treatment_logs 已清理）。"""
    import pymysql
    return pymysql.connect(
        host=env["GYL_DB_HOST"], port=int(env["GYL_DB_PORT"]), user=env["GYL_DB_USER"],
        password=env["GYL_DB_PASSWORD"], database=env["GYL_DB_NAME"],
        charset="utf8mb4", connect_timeout=5,
    )


OUT_DIR = Path(__file__).resolve().parent / "import_report"

DEMO_PATIENT_ID = "DEMO_TEMPLATE_SHOW"
DEMO_VISIT_NO = "DEMO20261101"
DEMO = {
    "patient_id": DEMO_PATIENT_ID,
    "patient_name": "演示患者",
    "gender": "男",
    "age": "58岁",
    "bed": "28",
    "bed_no": "28",
    "ward_name": "康复医学科病区护理单元",
    "dept_name": "康复医学科",
    "dept_code": "180",
    "ward_code": "1002001",
    "diagnosis_admit": "脑梗死恢复期(I69.300x001)",
    "diagnosis": "脑梗死恢复期(I69.300x001)",
    "biller": "刘春敏",
}

LOG_TEMPLATE_SHEET = "10_ebd740ca_s1"  # 康复治疗记录单的 sheet_code


def load_published(cur):
    cur.execute("SELECT template_id, sheet_code, name, version, schema_json "
                "FROM rehab_form_template WHERE deleted=0 AND status='published' ORDER BY template_id")
    out = []
    for tid, code, name, ver, sj in cur.fetchall():
        sch = json.loads(sj) if isinstance(sj, str) else sj
        out.append({"template_id": tid, "sheet_code": code, "name": name,
                    "version": ver, "schema": sch, "fields": dri.extract_fields(sch)})
    return out


def all_parts(schema):
    """按 schema 顺序产出所有 part（覆盖 table rows.cells.parts 与 repeat cells.parts）。"""
    for block in schema.get("blocks") or []:
        if block.get("kind") == "repeat":
            for cell in block.get("cells") or []:
                for part in cell.get("parts") or []:
                    yield block, None, None, part
        else:
            for ri, row in enumerate(block.get("rows") or []):
                for ci, cell in enumerate(row.get("cells") or []):
                    for part in cell.get("parts") or []:
                        yield block, ri, ci, part


# ---- 补齐 dry_run_import 未覆盖的控件类型 ----

def eval_computed(expr, values, schema):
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
    # 四则表达式：把字段名替换为对应数值，再安全求值（仅允许数字/运算符/括号）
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


def gen_extra_value(part, values, schema):
    """为 dry_run_import 未覆盖的类型生成值。"""
    typ = part.get("type")
    label = str(part.get("label") or "")
    key = part.get("key") or ""
    opts = part.get("options") or []
    if typ == "radio_result":
        if not opts:
            return ""
        # 优先选“正常/无”，否则确定性取一个
        for prefer in ("正常", "无", "阴性", "未见异常"):
            if prefer in opts:
                return prefer
        return opts[dri._stable(DEMO, key, len(opts))]
    if typ == "date":
        return "2026-11-02"
    if typ == "datetime_sec":
        return "2026-11-02 09:30:00"
    if typ == "time":
        return "09:30"
    if typ == "check_other":
        return False
    if typ == "signature":
        return "刘春敏"
    if typ in ("computed", "computed_grade"):
        return ""  # 稍后按全量 values 统一计算
    return None  # 交给 dry_run_import.gen_field_value


def fill_template(tmpl):
    """为单个模板生成完整 values_json（初期；含 computed 回填）。"""
    schema = tmpl["schema"]
    p = DEMO
    ctx = {"operator": "刘春敏", "assess_date": "2026-11-02"}
    values = {}
    # 第一遍：所有有 key 的 part
    for block, ri, ci, part in all_parts(schema):
        key = part.get("key")
        if not key:
            continue
        typ = part.get("type")
        # 交给补齐函数的类型
        if typ in ("radio_result", "date", "datetime_sec", "time", "check_other", "signature",
                   "computed", "computed_grade"):
            extra = gen_extra_value(part, values, schema)
            values[key] = extra if extra is not None else ""
        else:
            # 复用 dry_run_import 的字段值生成
            f = {"type": typ, "label": part.get("label", ""), "key": key,
                 "options": part.get("options") or [], "computed": part.get("computed", "")}
            if f["computed"]:
                continue  # computed 不手工填
            values[key] = dri.gen_field_value(f, p, "initial", ctx)
    # 第二遍：computed 字段按规则回填（查看态不重算，必须预填）
    # 多轮迭代至收敛：computed 之间可能互相依赖（如 AQ 指数依赖多个子项 computed）。
    comp_parts = [part for _, _, _, part in all_parts(schema)
                  if part.get("type") in ("computed", "computed_grade") and part.get("key")]
    for _ in range(6):
        for part in comp_parts:
            key = part["key"]
            if part.get("type") == "computed":
                values[key] = eval_computed(part.get("computed"), values, schema)
            else:
                values[key] = eval_computed_grade(part, values, schema)
    return values


def eval_computed_grade(part, values, schema):
    """复刻前端 evalGrade：count 模式统计目标值个数，value 模式按区间映射。"""
    rules_raw = str(part.get("grade_rules") or "")
    rules = []
    import re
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
        for block, ri, ci, pp in all_parts(schema):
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


def fill_log_template(tmpl):
    """康复治疗记录单：repeat 动态行，生成 7 行真实感数据。"""
    schema = tmpl["schema"]
    p = DEMO
    code = tmpl["sheet_code"]
    values = {
        f"{code}.info0.科室.1": p["dept_name"],
        f"{code}.info0.姓名.2": p["patient_name"],
        f"{code}.info0.性别.3": p["gender"],
        f"{code}.info0.年龄.4": p["age"],
        f"{code}.info0.住院号.5": p["patient_id"],
    }
    row_defs = []
    for block in schema.get("blocks") or []:
        if block.get("kind") == "repeat":
            for cell in block.get("cells") or []:
                for part in cell.get("parts") or []:
                    if part.get("key"):
                        row_defs.append(part)
            rows_key = block.get("key", code + "_rows") + "#rows"
    plans = ["普通针刺", "关节松动训练", "运动疗法", "作业疗法", "言语训练", "平衡功能训练", "针灸治疗"]
    effects = ["初次治疗，患者配合，治疗后无不适。", "治疗后较前好转，继续康复方案。",
               "治疗后较前好转，继续康复方案。", "治疗后较前好转，继续康复方案。",
               "治疗后较前好转，继续康复方案。", "治疗后较前好转，继续康复方案。",
               "经阶段治疗，功能较前改善，嘱坚持训练。"]
    n = 7
    base = date(2026, 11, 2)
    for i in range(n):
        d = base + timedelta(days=i)
        suffix = "" if i == 0 else f"#{i}"
        rowvals = {
            f"{code}.row.日期.1": d.isoformat(),
            f"{code}.row.治疗方案.2": plans[i],
            f"{code}.row.疗效评价.3": effects[i],
            f"{code}.custom__": d.isoformat() + "T08:30",
            f"{code}.custom___1": d.isoformat() + "T08:50",
            f"{code}.row.备注.4": f"按医嘱执行{plans[i]}，治疗过程顺利。",
            f"{code}.row.治疗师签名.5": "庞小苗",
        }
        for k, v in rowvals.items():
            values[k + suffix] = v
    values[rows_key] = n
    return values


def build_all(templates):
    out = []
    for tmpl in templates:
        sheet = tmpl["schema"].get("sheet") or {}
        if sheet.get("kind") == "log" or tmpl["sheet_code"] == LOG_TEMPLATE_SHEET:
            values = fill_log_template(tmpl)
        else:
            values = fill_template(tmpl)
        out.append({"tmpl": tmpl, "values": values})
    return out


def main():
    ap = argparse.ArgumentParser(description="为19个发布模板各造1份样例单据（默认演练）")
    ap.add_argument("--write", action="store_true", help="真正写库")
    args = ap.parse_args()

    env = load_env()
    conn = connect(env)
    try:
        with conn.cursor() as cur:
            templates = load_published(cur)
            docs = build_all(templates)
    finally:
        conn.close()

    print(f"=== 演练：{len(docs)} 份样例单据 ===")
    for d in docs:
        t = d["tmpl"]
        v = d["values"]
        nonempty = sum(1 for x in v.values() if x not in (None, "", False))
        print(f"  [{t['template_id']:>3}] {t['name'][:20]:<20} 字段 {len(v):>3} 个 / 有值 {nonempty:>3}")
    # 抽取几个字段样例
    print("\n=== 填充样例（骨病评估单前若干字段）===")
    for d in docs:
        if d["tmpl"]["template_id"] == 29:
            for k, val in list(d["values"].items())[:12]:
                print(f"   {k} = {val!r}")
            break
    print("\n=== 沟通/认知类（radio_result / computed_grade）样例 ===")
    for tid in (65, 63, 60):
        for d in docs:
            if d["tmpl"]["template_id"] == tid:
                sp = {k: v for k, v in d["values"].items()
                      if any(x in k.lower() for x in ("rr_", "grade", "computed"))}
                print(f"   [{tid}] {list(sp.items())[:6]}")
                break

    if not args.write:
        print("\n[演练模式] 未写库。加 --write 生效，写前备份并导出回滚脚本。")
        return

    # ---------- 写库 ----------
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tables = ["rehab_visit", "rehab_form_session", "rehab_form_record"]
    bak = OUT_DIR / f"backup_demo_documents_{ts}.sql"
    child_env = os.environ.copy()
    child_env["MYSQL_PWD"] = env["GYL_DB_PASSWORD"]
    with bak.open("w", encoding="utf-8") as f:
        subprocess.run([
            "mysqldump", "-h", env["GYL_DB_HOST"], "-P", env["GYL_DB_PORT"],
            "-u", env["GYL_DB_USER"], "--single-transaction", "--default-character-set=utf8mb4",
            env["GYL_DB_NAME"], *tables,
        ], stdout=f, check=True, env=child_env)
    print(f"\n备份: {bak}")

    conn = connect(env)
    try:
        with conn.cursor() as cur:
            # 幂等：若演示患者已存在则先记录其主键用于回滚，不改现有
            cur.execute("SELECT visit_id FROM rehab_visit WHERE patient_id=%s AND visit_no=%s",
                        (DEMO_PATIENT_ID, DEMO_VISIT_NO))
            exist = cur.fetchone()
            conn.begin()
            if exist:
                visit_id = exist[0]
            else:
                cur.execute(
                    "INSERT INTO rehab_visit (patient_id,visit_no,visit_seq,patient_name,gender,age,"
                    "bed_no,ward_name,ward_code,dept_code,dept_name,diagnosis_admit,diagnosis_discharge,"
                    "admit_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (DEMO_PATIENT_ID, DEMO_VISIT_NO, 1, DEMO["patient_name"], DEMO["gender"],
                     DEMO["age"], DEMO["bed_no"], DEMO["ward_name"], DEMO["ward_code"],
                     DEMO["dept_code"], DEMO["dept_name"], DEMO["diagnosis_admit"],
                     DEMO["diagnosis_admit"], "2026-11-02"))
                visit_id = cur.lastrowid

            created = {"visit_id": visit_id, "sessions": [], "records": []}
            for d in docs:
                t = d["tmpl"]
                cur.execute(
                    "INSERT INTO rehab_form_session (patient_id,visit_no,stage,status,created_by) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (DEMO_PATIENT_ID, DEMO_VISIT_NO, "assess_initial", "submitted", "刘春敏"))
                sid = cur.lastrowid
                cur.execute(
                    "INSERT INTO rehab_form_record (session_id,template_id,period,values_json,"
                    "form_version,status,revision,updated_by,submitted_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (sid, t["template_id"], "initial", json.dumps(d["values"], ensure_ascii=False),
                     t["version"], "submitted", 1, "刘春敏", "2026-11-02 10:00:00"))
                rid = cur.lastrowid
                created["sessions"].append(sid)
                created["records"].append(rid)
            conn.commit()

            # 回滚脚本：按主键 DELETE（不触碰现有数据）
            rb = OUT_DIR / f"rollback_demo_documents_{ts}.sql"
            with rb.open("w", encoding="utf-8") as f:
                f.write("-- 回滚：删除本次演示样例单据（按主键精确）\nSET NAMES utf8mb4;\nSTART TRANSACTION;\n")
                if created["records"]:
                    f.write(f"DELETE FROM rehab_form_record WHERE record_id IN ({','.join(map(str, created['records']))});\n")
                if created["sessions"]:
                    f.write(f"DELETE FROM rehab_form_session WHERE session_id IN ({','.join(map(str, created['sessions']))});\n")
                # 仅当本次新建 visit 才删；用注释标注让人工判断
                if not exist:
                    f.write(f"DELETE FROM rehab_visit WHERE visit_id={visit_id};  -- 本次新建演示患者就诊\n")
                f.write("COMMIT;\n")
            print(f"回滚: {rb}")
            print(f"\n完成：新建 {len(created['records'])} 份单据，visit_id={visit_id}。")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
