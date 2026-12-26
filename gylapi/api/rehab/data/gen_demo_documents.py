#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为演示患者 001（测试患者，含完整基础数据）按最新发布模板各造 1 份带真实感的样例单据。

需求（用户 2026-12-25 确认）：
  - 患者 001「测试患者」：含完整基础数据（就诊/医嘱/计划 + 人口学/科室/诊断）。
  - 最新发布的每个模板（status=published AND deleted=0）各 1 份单据。
  - 单据内按模板类型填真实感数据：
      * 评估单（sheet.kind=assessment）：复用 dry_run_import.build_form_values，
        覆盖 radio_result / computed / computed_grade / bmi() / date / datetime_sec / time
        及 ADL、平衡、单选约束；分期模板填「初期」并写期别标记字段。
      * 康复治疗记录单（sheet.kind=log）：按模板 repeat 块动态生成 7 行（日期递增、
        起止时间、治疗方案、疗效评价、备注），row key 与现有记录单一致（key#i），
        sign 位留空由云签回填。
  - 默认演练（只打印计划，不写库）；--write 才写库（写前 mysqldump 备份 3 张表
    + 生成按主键回滚 SQL）。

用法：
  python3 gen_demo_documents.py            # 演练
  python3 gen_demo_documents.py --write    # 写库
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
    """与 dry_run_import 同源的直连方式。"""
    import pymysql
    return pymysql.connect(
        host=env["GYL_DB_HOST"], port=int(env["GYL_DB_PORT"]), user=env["GYL_DB_USER"],
        password=env["GYL_DB_PASSWORD"], database=env["GYL_DB_NAME"],
        charset="utf8mb4", connect_timeout=5,
    )


OUT_DIR = Path(__file__).resolve().parent / "import_report"

DEMO_PATIENT_ID = "001"
DEMO_VISIT_NO = "DEMO001"
DEMO = {
    "patient_id": DEMO_PATIENT_ID,
    "patient_name": "测试患者",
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

# 001 的基础数据（就诊 + 医嘱 + 计划 + 记录单/评定单共用的完整档案）
DEMO_ORDER = {
    "his_order_id": "DEMO-ORD-001", "his_version": "1", "patient_id": DEMO_PATIENT_ID,
    "visit_no": DEMO_VISIT_NO, "visit_seq": 1, "patient_name": DEMO["patient_name"],
    "order_type": "long", "item_code": "180001", "item_name": "运动疗法（康复）",
    "start_at": "2026-11-02 09:00:00", "end_at": None, "frequency_text": "每日一次",
    "frequency_per_day": 1, "status": "active", "dept_code": DEMO["dept_code"],
    "dept_name": DEMO["dept_name"], "diagnosis": DEMO["diagnosis_admit"],
}
DEMO_PLAN = {
    "patient_id": DEMO_PATIENT_ID, "visit_no": DEMO_VISIT_NO, "his_order_id": DEMO_ORDER["his_order_id"],
    "order_type": "long", "item_code": "180001", "item_name": DEMO_ORDER["item_name"],
    "start_at": DEMO_ORDER["start_at"], "end_at": None, "planned_sessions": 7, "done_sessions": 0,
    "done_days": 0, "is_first": 1, "special_type": "", "status": "active",
}


def load_published(cur):
    cur.execute("SELECT template_id, sheet_code, name, version, schema_json "
                "FROM rehab_form_template WHERE deleted=0 AND status='published' ORDER BY template_id")
    out = []
    for tid, code, name, ver, sj in cur.fetchall():
        sch = json.loads(sj) if isinstance(sj, str) else sj
        out.append({"template_id": tid, "sheet_code": code, "name": name,
                    "version": ver, "schema": sch, "fields": dri.extract_fields(sch)})
    return out


def fill_template(tmpl):
    """评估单：初期 + 完整填值（复用演练脚本的全类型填值 + 单选约束）。"""
    ctx = {"operator": "刘春敏", "assess_date": "2026-11-02"}
    values = dri.build_form_values(tmpl, DEMO, "initial", ctx)
    sheet = tmpl["schema"].get("sheet") or {}
    pf = sheet.get("period_fields") or {}
    if sheet.get("period_mode") == "assess_time" and "initial" in pf:
        values[pf["initial"]] = "initial"
    return values


def fill_log_template(tmpl):
    """康复治疗记录单：按 schema 动态解析字段 key，生成 7 行真实感数据。"""
    schema = tmpl["schema"]
    info_map = {
        "科室": DEMO["dept_name"], "姓名": DEMO["patient_name"], "性别": DEMO["gender"],
        "年龄": DEMO["age"], "住院号": DEMO["patient_id"],
    }
    values: dict = {}
    row_parts: list[tuple[str, str]] = []
    rows_key = None
    for block in schema.get("blocks") or []:
        parts = []
        for r in block.get("rows", []):
            for c in r.get("cells", []):
                parts += c.get("parts", [])
        for c in block.get("cells", []):
            parts += c.get("parts", [])
        if block.get("kind") == "repeat":
            row_parts = [(q.get("label", ""), q["key"]) for q in parts if q.get("key")]
            rows_key = block.get("key", tmpl["sheet_code"] + "_rows") + "#rows"
        else:
            for q in parts:
                if q.get("key"):
                    values[q["key"]] = info_map.get(q.get("label", ""), "")
    plans = ["运动疗法（康复）", "关节松动训练", "作业疗法（康复）", "平衡功能训练",
             "针刺治疗（康复）", "言语训练（康复）", "针灸治疗（康复）"]
    effects = ["初次治疗，患者配合，治疗后无不适。", "治疗后较前好转，继续康复方案。",
               "治疗后较前好转，继续康复方案。", "治疗后较前好转，继续康复方案。",
               "治疗后较前好转，继续康复方案。", "治疗后较前好转，继续康复方案。",
               "经阶段治疗，功能较前改善，嘱坚持训练。"]
    n = 7
    base = date(2026, 11, 2)
    for i in range(n):
        d = base + timedelta(days=i)
        for label, key in row_parts:
            lab = label.strip()
            if lab == "日期":
                val = d.isoformat()
            elif lab == "治疗方案":
                val = plans[i]
            elif lab == "疗效评价":
                val = effects[i]
            elif lab == "开始时间":
                val = d.isoformat() + "T08:30"
            elif lab == "结束时间":
                val = d.isoformat() + "T08:50"
            elif lab == "备注":
                val = f"按医嘱执行{plans[i]}，治疗过程顺利。"
            else:
                val = ""  # 签名字位留空：云签回填
            values[f"{key}#{i}"] = val
    if rows_key:
        values[rows_key] = n
    return values


def build_all(templates):
    out = []
    for tmpl in templates:
        sheet = tmpl["schema"].get("sheet") or {}
        if sheet.get("kind") == "log":
            values = fill_log_template(tmpl)
        else:
            values = fill_template(tmpl)
        out.append({"tmpl": tmpl, "values": values})
    return out


def main():
    ap = argparse.ArgumentParser(description="为演示患者 001 按最新发布模板各造 1 份样例单据（默认演练）")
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

    print(f"=== 演练：{len(docs)} 份样例单据（患者 001） ===")
    for d in docs:
        t = d["tmpl"]
        v = d["values"]
        nonempty = sum(1 for x in v.values() if x not in (None, "", False))
        print(f"  [{t['template_id']:>3}] {t['name'][:22]:<22} 字段 {len(v):>3} 个 / 有值 {nonempty:>3}")

    if not args.write:
        print("\n[演练模式] 未写库。加 --write 生效，写前备份并导出回滚脚本。")
        return

    # ---------- 写库 ----------
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tables = ["rehab_visit", "rehab_order", "rehab_care_plan",
              "rehab_form_session", "rehab_form_record", "rehab_assessment"]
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
            # 幂等保护：演示患者 001 已存在时不再重复造单
            cur.execute("SELECT visit_id FROM rehab_visit WHERE patient_id=%s", (DEMO_PATIENT_ID,))
            exist = cur.fetchone()
            if exist:
                print(f"\n演示患者 {DEMO_PATIENT_ID} 已存在（visit_id={exist[0]}），跳过写入以避免重复。"
                      "如需重建，请先备份并删除该演示患者的旧单据。")
                return
            conn.begin()
            # 1) 就诊
            cur.execute(
                "INSERT INTO rehab_visit (patient_id,visit_no,visit_seq,patient_name,gender,age,"
                "bed_no,ward_name,ward_code,dept_code,dept_name,diagnosis_admit,diagnosis_discharge,"
                "admit_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (DEMO_PATIENT_ID, DEMO_VISIT_NO, 1, DEMO["patient_name"], DEMO["gender"],
                 DEMO["age"], DEMO["bed_no"], DEMO["ward_name"], DEMO["ward_code"],
                 DEMO["dept_code"], DEMO["dept_name"], DEMO["diagnosis_admit"],
                 DEMO["diagnosis_admit"], "2026-11-02"))
            visit_id = cur.lastrowid
            # 2) 医嘱
            cur.execute(
                "INSERT INTO rehab_order (his_order_id, his_version, patient_id, visit_no, order_type, "
                "item_code, item_name, start_at, end_at, frequency_text, frequency_per_day, status, "
                "anomaly_flags, dept_code, dept_name, diagnosis) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (DEMO_ORDER["his_order_id"], DEMO_ORDER["his_version"], DEMO_ORDER["patient_id"],
                 DEMO_ORDER["visit_no"], DEMO_ORDER["order_type"], DEMO_ORDER["item_code"],
                 DEMO_ORDER["item_name"], DEMO_ORDER["start_at"], DEMO_ORDER["end_at"],
                 DEMO_ORDER["frequency_text"], DEMO_ORDER["frequency_per_day"], DEMO_ORDER["status"],
                 "", DEMO_ORDER["dept_code"], DEMO_ORDER["dept_name"], DEMO_ORDER["diagnosis"]))
            order_id = cur.lastrowid
            # 3) 治疗计划
            cur.execute(
                "INSERT INTO rehab_care_plan (patient_id, visit_no, his_order_id, order_type, item_code, "
                "item_name, start_at, end_at, planned_sessions, done_sessions, done_days, is_first, "
                "special_type, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (DEMO_PLAN["patient_id"], DEMO_PLAN["visit_no"], DEMO_PLAN["his_order_id"],
                 DEMO_PLAN["order_type"], DEMO_PLAN["item_code"], DEMO_PLAN["item_name"],
                 DEMO_PLAN["start_at"], DEMO_PLAN["end_at"], DEMO_PLAN["planned_sessions"],
                 DEMO_PLAN["done_sessions"], DEMO_PLAN["done_days"], DEMO_PLAN["is_first"],
                 DEMO_PLAN["special_type"], DEMO_PLAN["status"]))
            plan_id = cur.lastrowid

            created = {"visit_id": visit_id, "order_id": order_id, "plan_id": plan_id,
                       "sessions": [], "records": []}
            for d in docs:
                t = d["tmpl"]
                sheet = t["schema"].get("sheet") or {}
                is_log = sheet.get("kind") == "log"
                if is_log:
                    # 记录单：period 存医嘱 ID（运行期按 visit_no+period 关联医嘱）
                    stage, period = "", DEMO_ORDER["his_order_id"]
                else:
                    stage, period = "assess_initial", "initial"
                cur.execute(
                    "INSERT INTO rehab_form_session (patient_id,visit_no,stage,status,created_by) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (DEMO_PATIENT_ID, DEMO_VISIT_NO, stage, "submitted", "刘春敏"))
                sid = cur.lastrowid
                cur.execute(
                    "INSERT INTO rehab_form_record (session_id,template_id,period,values_json,"
                    "form_version,status,revision,updated_by,submitted_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (sid, t["template_id"], period, json.dumps(d["values"], ensure_ascii=False),
                     t["version"], "submitted", 1, "刘春敏", "2026-11-02 10:00:00"))
                rid = cur.lastrowid
                created["sessions"].append(sid)
                created["records"].append(rid)
            # 4) 评定单实例（通用 1 条，指向最新发布的神经康复评估单模板）
            assess_tmpl = next(
                (t for t in templates if (t["schema"].get("sheet") or {}).get("kind") != "log"
                 and "神经康复" in t["name"]), None)
            if assess_tmpl:
                cur.execute(
                    "INSERT INTO rehab_assessment (patient_id, visit_no, plan_id, kind, special_type, "
                    "template_code, template_candidates, phase_count, pick_mode, guardrail_group, reason, "
                    "need_review, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (DEMO_PATIENT_ID, DEMO_VISIT_NO, plan_id, "general", "",
                     assess_tmpl["sheet_code"], assess_tmpl["sheet_code"], 1, "auto", "",
                     "demo_seed", 0, "submitted"))
                created["assessment_id"] = cur.lastrowid
            conn.commit()

            # 回滚脚本：按主键 DELETE（不触碰现有数据）
            rb = OUT_DIR / f"rollback_demo_documents_{ts}.sql"
            with rb.open("w", encoding="utf-8") as f:
                f.write("-- 回滚：删除本次演示样例单据（按主键精确）\nSET NAMES utf8mb4;\nSTART TRANSACTION;\n")
                if created["records"]:
                    f.write(f"DELETE FROM rehab_form_record WHERE record_id IN ({','.join(map(str, created['records']))});\n")
                if created["sessions"]:
                    f.write(f"DELETE FROM rehab_form_session WHERE session_id IN ({','.join(map(str, created['sessions']))});\n")
                if created.get("assessment_id"):
                    f.write(f"DELETE FROM rehab_assessment WHERE assessment_id={created['assessment_id']};\n")
                f.write(f"DELETE FROM rehab_care_plan WHERE plan_id={plan_id};  -- 本次新建演示患者治疗计划\n")
                f.write(f"DELETE FROM rehab_order WHERE order_id={order_id};  -- 本次新建演示患者医嘱\n")
                f.write(f"DELETE FROM rehab_visit WHERE visit_id={visit_id};  -- 本次新建演示患者就诊\n")
                f.write("COMMIT;\n")
            print(f"回滚: {rb}")
            print(f"\n完成：新建 {len(created['records'])} 份单据（含治疗记录单 1 份 + 评定单 {len(created['records']) - 1} 份），"
                  f"visit_id={visit_id}。")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
