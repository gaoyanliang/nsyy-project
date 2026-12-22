#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
康复医嘱试点患者【正式入库】：读 dry_run_import 的演练 JSON，按外键依赖单事务写入。

这是 data/ 目录下的离线一次性数据迁移工具（不在 gunicorn worker 内运行），
沿用 dry_run_import 的 pymysql 直连 + 显式单事务方式；全部 SQL 参数化。

关键约束（务必保持）：
  - 演练 JSON 里的 plan_id / cycle_id 是【患者内序号】，跨患者重复；
    入库必须用真实自增 id 回填所有外键（cycle.plan_id / log.cycle_id / assessment.plan_id）。
  - done_sessions 以「数量」为准（合并收费口径），因此直接写演练值，
    不调用 store.add_treatment_log（它会把 done_sessions 覆写成记录条数）。
  - 表单 form_version 取已发布模板的真实 version。

安全：
  - 默认演练（只校验映射、打印计划，不写库）；--write 才写。
  - --write 前：mysqldump 备份相关表到 out-dir；预检重复（已导入则拒绝）。
  - 单事务：任何一步失败整体回滚；写入成功生成 rollback_<ts>.sql（按真实 id 精准删除）。

用法：
  python3 import_patients.py                      # 演练
  python3 import_patients.py --write              # 正式写库 + 备份 + 回滚脚本
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from dry_run_import import load_env, load_published_templates, name_to_code_map

DEFAULT_REPORT = str(Path(__file__).resolve().parent / "dry_run_report" / "dry_run_report.json")
DEFAULT_OUT = str(Path(__file__).resolve().parent / "import_report")

# 写入顺序即外键依赖顺序；备份/回滚也覆盖这些表。
WRITE_TABLES = [
    "rehab_visit", "rehab_order", "rehab_care_plan", "rehab_treatment_cycle",
    "rehab_treatment_log", "rehab_assessment",
    "rehab_form_session", "rehab_form_record",
]
SEED_TABLES = ["rehab_assess_mapping"]  # 特殊项目已改为常量，无表


def connect(env: dict[str, str]):
    import pymysql
    return pymysql.connect(
        host=env["GYL_DB_HOST"], port=int(env["GYL_DB_PORT"]), user=env["GYL_DB_USER"],
        password=env["GYL_DB_PASSWORD"], database=env["GYL_DB_NAME"],
        charset="utf8mb4", connect_timeout=5, autocommit=False,
    )


def dump_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def backup_tables(env: dict[str, str], out_dir: str, ts: str) -> str:
    """mysqldump 备份写入表 + 配置表（结构+数据），密码经环境变量传递。"""
    dest = os.path.join(out_dir, f"backup_{ts}.sql")
    cmd = [
        "mysqldump",
        "-h", env["GYL_DB_HOST"], "-P", env["GYL_DB_PORT"],
        "-u", env["GYL_DB_USER"],
        "--single-transaction", "--default-character-set=utf8mb4",
        env["GYL_DB_NAME"],
    ] + WRITE_TABLES + SEED_TABLES
    child_env = dict(os.environ)
    child_env["MYSQL_PWD"] = env["GYL_DB_PASSWORD"]
    with open(dest, "w", encoding="utf-8") as f:
        proc = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, env=child_env)
    if proc.returncode != 0:
        raise RuntimeError("mysqldump 失败: " + proc.stderr.decode("utf-8", "replace")[:500])
    return dest


def precheck(cur, packets: list[dict]) -> None:
    """重复导入保护：本次任一患者/医嘱已存在则拒绝，要求先回滚。"""
    visit_nos = [p["visit_no"] for p in packets]
    his_ids = [o["his_order_id"] for p in packets for o in p["orders"]]
    ph = ",".join(["%s"] * len(visit_nos))
    cur.execute(f"SELECT COUNT(*) FROM rehab_visit WHERE visit_no IN ({ph})", visit_nos)
    n_visit = cur.fetchone()[0]
    ph2 = ",".join(["%s"] * len(his_ids))
    cur.execute(f"SELECT COUNT(*) FROM rehab_order WHERE his_order_id IN ({ph2})", his_ids)
    n_order = cur.fetchone()[0]
    if n_visit or n_order:
        raise RuntimeError(
            f"预检失败：rehab_visit 命中 {n_visit} 条、rehab_order 命中 {n_order} 条已存在。"
            "可能已导入过；请先执行 rollback SQL 再重试。"
        )


def ensure_schema(cur) -> None:
    """schema 修复/迁移（DDL，须在事务外执行，全部幂等）：
      1) icd_prefixes 原 VARCHAR(255)，骨病/肿瘤完整 ICD 枚举达 391 字符会触发 1406，扩到 512；
      2) rehab_visit 新增 5 个人口学字段（性别/年龄/床号/病区名/病区id），2026-12-18 新CSV带来；
      3) rehab_treatment_log 新增执行科室/收费数量/计价单位，2026-12-18 历史明细展示需要；
      4) rehab_order 新增 anomaly_flags 异常标记，2026-12-19 口径：按实际记录+标记异常。
    不改数据、不删列，线上重建已在 rehab_clinical_schema.sql 同步。"""
    cur.execute(
        "ALTER TABLE rehab_assess_mapping MODIFY COLUMN icd_prefixes VARCHAR(512) NOT NULL DEFAULT '' "
        "COMMENT 'ICD 前缀，逗号分隔（骨病/肿瘤全量枚举约 391 字符）'"
    )
    # rehab_visit 人口学字段：先查 information_schema 判空，缺列才 ADD（幂等可重跑）
    add_cols = [
        ("gender", "VARCHAR(8) NOT NULL DEFAULT '' COMMENT '性别（男/女）' AFTER patient_name"),
        ("age", "VARCHAR(16) NOT NULL DEFAULT '' COMMENT '年龄原文' AFTER gender"),
        ("bed_no", "VARCHAR(32) NOT NULL DEFAULT '' COMMENT '床号' AFTER age"),
        ("ward_name", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '病人病区名称' AFTER bed_no"),
        ("ward_code", "VARCHAR(32) NOT NULL DEFAULT '' COMMENT '病人病区ID' AFTER ward_name"),
    ]
    for col, definition in add_cols:
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='rehab_visit' AND COLUMN_NAME=%s",
            (col,),
        )
        if cur.fetchone()[0] == 0:
            cur.execute(f"ALTER TABLE rehab_visit ADD COLUMN {col} {definition}")
    # rehab_treatment_log：CSV 原始收费明细字段，历史患者详情页需要展示
    log_cols = [
        ("exec_dept", "VARCHAR(128) NOT NULL DEFAULT '' COMMENT '执行科室' AFTER charge_item"),
        ("charge_qty", "DECIMAL(10,2) NULL COMMENT '收费数量' AFTER exec_dept"),
        ("charge_unit", "VARCHAR(32) NOT NULL DEFAULT '' COMMENT '计价单位' AFTER charge_qty"),
    ]
    for col, definition in log_cols:
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='rehab_treatment_log' AND COLUMN_NAME=%s",
            (col,),
        )
        if cur.fetchone()[0] == 0:
            cur.execute(f"ALTER TABLE rehab_treatment_log ADD COLUMN {col} {definition}")
    # rehab_order：历史导入异常标记（2026-12-19 口径：按实际记录+标记）
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='rehab_order' AND COLUMN_NAME='anomaly_flags'"
    )
    if cur.fetchone()[0] == 0:
        cur.execute("ALTER TABLE rehab_order ADD COLUMN anomaly_flags VARCHAR(255) NOT NULL DEFAULT '' "
                    "COMMENT '历史导入异常标记，逗号分隔，供人工核查' AFTER status")


def seed_config(cur, env: dict[str, str]) -> dict[str, int]:
    """配置种子（复用演练同款映射种子 + 真实 sheet_code 回填），与线上匹配规则一致。

    特殊项目（吞咽/言语/认知）已改为 clinical_config 常量，不再写 rehab_special_item 表。
    """
    from dry_run_import import build_mapping_rows  # noqa

    templates = load_published_templates(env)
    name_map = name_to_code_map(templates)
    rows = build_mapping_rows(name_map)  # sheet_code 已是真实 code
    for r in rows:
        cur.execute(
            "INSERT INTO rehab_assess_mapping "
            "(sheet_code, sheet_name, clinical_group, icd_prefixes, diag_keywords, dept_keywords, priority) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE sheet_name=VALUES(sheet_name), clinical_group=VALUES(clinical_group), "
            "icd_prefixes=VALUES(icd_prefixes), diag_keywords=VALUES(diag_keywords), "
            "dept_keywords=VALUES(dept_keywords), priority=VALUES(priority)",
            (r["sheet_code"], r["sheet_name"], r["clinical_group"], r["icd_prefixes"],
             r["diag_keywords"], r["dept_keywords"], r["priority"]),
        )
    return {"mappings": len(rows)}


def load_template_versions(env: dict[str, str]) -> dict[int, int]:
    templates = load_published_templates(env)
    return {t["template_id"]: t["version"] for t in templates}


def insert_patient(cur, pkt: dict, versions: dict[int, int], manifest: dict) -> None:
    v = pkt["visit"]
    # 1. 住院（含 2026-12-18 新增人口学字段）
    cur.execute(
        "INSERT INTO rehab_visit (patient_id, visit_no, visit_seq, patient_name, gender, age, "
        "bed_no, ward_name, ward_code, dept_code, dept_name, "
        "diagnosis_admit, diagnosis_discharge, admit_date) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (v["patient_id"], v["visit_no"], v["visit_seq"], v["patient_name"],
         v.get("gender", ""), v.get("age", ""), v.get("bed", ""),
         v.get("ward_name", ""), v.get("ward_code", ""),
         v["dept_code"], v["dept_name"], v["diagnosis_admit"],
         v["diagnosis_discharge"], v["admit_date"]),
    )
    manifest["visit_ids"].append(int(cur.lastrowid))

    # 2. 医嘱
    for o in pkt["orders"]:
        cur.execute(
            "INSERT INTO rehab_order (his_order_id, his_version, patient_id, visit_no, order_type, "
            "item_code, item_name, start_at, end_at, frequency_text, frequency_per_day, status, "
            "anomaly_flags, dept_code, dept_name, diagnosis) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (o["his_order_id"], o["his_version"], o["patient_id"], o["visit_no"], o["order_type"],
             o["item_code"], o["item_name"], o["start_at"], o["end_at"], o["frequency_text"],
             o["frequency_per_day"], o["status"], ",".join(o.get("anomaly_flags", [])),
             o["dept_code"], o["dept_name"], o["diagnosis"]),
        )
        manifest["order_ids"].append(int(cur.lastrowid))

    # 3. 计划：演练 plan_id(患者内序号) -> 真实 plan_id
    plan_map: dict[int, int] = {}
    for p in pkt["plans"]:
        cur.execute(
            "INSERT INTO rehab_care_plan (patient_id, visit_no, his_order_id, order_type, item_code, "
            "item_name, start_at, end_at, planned_sessions, done_sessions, done_days, is_first, "
            "special_type, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (p["patient_id"], p["visit_no"], p["his_order_id"], p["order_type"], "",
             p["item_name"], p["start_at"], p["end_at"], p["planned_sessions"],
             p["done_sessions"], p["done_days"], p["is_first"], p["special_type"], p["status"]),
        )
        real_pid = int(cur.lastrowid)
        plan_map[p["plan_id"]] = real_pid
        manifest["plan_ids"].append(real_pid)

    # 4. 记录单周期：演练 cycle_id(患者内序号) -> 真实 cycle_id；plan_id 用真实值
    cycle_map: dict[int, int] = {}
    for c in pkt["cycles"]:
        real_pid = plan_map[c["plan_id"]]
        cur.execute(
            "INSERT INTO rehab_treatment_cycle (plan_id, seq, start_date, end_date) VALUES (%s,%s,%s,%s)",
            (real_pid, c["seq"], c["start_date"], c["end_date"]),
        )
        real_cid = int(cur.lastrowid)
        cycle_map[c["cycle_id"]] = real_cid
        manifest["cycle_ids"].append(real_cid)

    # 5. 治疗记录：cycle_id 用真实值
    for log in pkt["treat_logs"]:
        real_cid = cycle_map.get(log["cycle_id"])
        if real_cid is None:
            raise RuntimeError(f"治疗记录 cycle_id={log['cycle_id']} 未映射，患者 {pkt['patient']}")
        cur.execute(
            "INSERT INTO rehab_treatment_log (cycle_id, visit_no, his_order_id, patient_id, treat_date, "
            "charge_item, exec_dept, biller, charge_qty, charge_unit, charge_date, source, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (real_cid, log["visit_no"], log["his_order_id"], log["patient_id"], log["treat_date"],
             log["charge_item"], log.get("exec_dept", ""), log["biller"], log.get("charge_qty"),
             log.get("charge_unit", ""), log.get("charge_date"), log["source"], log["status"]),
        )
        manifest["log_ids"].append(int(cur.lastrowid))

    # 6. 评定单 + 阶段会话 + 表单会话/记录
    for a in pkt["assessments"]:
        real_pid = plan_map.get(a["plan_id"])
        if real_pid is None:
            raise RuntimeError(f"评定单 plan_id={a['plan_id']} 未映射，患者 {pkt['patient']}")
        cur.execute(
            "INSERT INTO rehab_assessment (patient_id, visit_no, plan_id, kind, special_type, "
            "template_code, template_candidates, phase_count, pick_mode, guardrail_group, reason, "
            "need_review, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (a["patient_id"], a["visit_no"], real_pid, a["kind"], a.get("special_type", ""),
             a["template_code"], a["template_code"], a["phase_count"], "auto",
             a.get("guardrail_group", ""), a["reason"], a.get("need_review", 0), "submitted"),
        )
        aid = int(cur.lastrowid)
        manifest["assessment_ids"].append(aid)

        for ph in a["phases"]:
            fs = ph.get("form_session")
            fr = ph.get("form_record")
            if not fs or not fr:
                continue
            # 表单会话
            cur.execute(
                "INSERT INTO rehab_form_session (patient_id, visit_no, stage, status, created_by) "
                "VALUES (%s,%s,%s,%s,%s)",
                (fs["patient_id"], fs["visit_no"], fs["stage"], "submitted", "history_import"),
            )
            fsid = int(cur.lastrowid)
            manifest["form_session_ids"].append(fsid)
            # 表单记录：form_version 取真实模板版本（期别直接存 period，无中间会话表）
            tid = fr["template_id"]
            version = versions.get(tid, 1)
            values_json = json.dumps(fr["values"], ensure_ascii=False)
            cur.execute(
                "INSERT INTO rehab_form_record (session_id, template_id, period, values_json, "
                "form_version, status, revision, updated_by, submitted_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())",
                (fsid, tid, fr["period"], values_json, version, "submitted", 1, "history_import"),
            )
            manifest["form_record_ids"].append(int(cur.lastrowid))


def write_report(out_dir: str, ts: str, packets: list[dict], manifest: dict,
                 seeded: dict, backup: str, rollback: str) -> None:
    lines = [
        "康复医嘱试点患者 · 正式入库报告", "=" * 68,
        f"完成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"导入患者：{len(packets)} 个",
        f"配置种子：评定单映射 {seeded['mappings']} 条（幂等 ON DUPLICATE KEY；特殊项目走常量无表）",
        "", "实写入行数：",
    ]
    for tbl, key in [("rehab_visit", "visit_ids"), ("rehab_order", "order_ids"),
                     ("rehab_care_plan", "plan_ids"), ("rehab_treatment_cycle", "cycle_ids"),
                     ("rehab_treatment_log", "log_ids"), ("rehab_assessment", "assessment_ids"),
                     ("rehab_form_session", "form_session_ids"), ("rehab_form_record", "form_record_ids")]:
        lines.append(f"  {tbl:26s} {len(manifest[key]):>5}")
    lines += [
        "", "患者清单：",
        f"  {'住院号':<10}{'姓名':<8}{'科室':<10}{'医嘱':>4}{'治疗记录':>9}{'评定单':>7}",
    ]
    for p in packets:
        s = p["summary"]
        lines.append(f"  {p['patient']:<10}{p['name']:<8}{p['dept'][:8]:<10}"
                     f"{s['orders']:>4}{s['treat_logs']:>9}{s['assessments']:>7}")
    lines += [
        "", "恢复与回滚：", "-" * 68,
        f"  写前备份：{backup}",
        f"  回滚脚本：{rollback}  （按本次真实 id 精准删除，含外键逆序）",
        "", "说明：", "-" * 68,
        "  - 全部写入在单一事务完成，任一步失败已整体回滚。",
        "  - plan_id/cycle_id 等外键均由真实自增 id 回填，不使用演练序号。",
        "  - done_sessions 以数量为准（合并收费口径），未被治疗记录条数覆写。",
    ]
    with open(os.path.join(out_dir, "import_report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    dump_json(os.path.join(out_dir, "import_manifest.json"), {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "patients": len(packets), "seeded": seeded, "manifest": manifest,
        "backup_sql": backup, "rollback_sql": rollback,
    })
    print("\n".join(lines))


def write_rollback(out_dir: str, ts: str, manifest: dict) -> str:
    """按真实 id 生成外键逆序删除脚本。"""
    dest = os.path.join(out_dir, f"rollback_{ts}.sql")
    def clause(col: str, ids: list[int]) -> str:
        if not ids:
            return "-- (无记录)"
        return f"{col} IN ({','.join(str(i) for i in ids)});"
    steps = [
        ("rehab_form_record", "record_id", manifest["form_record_ids"]),
        ("rehab_form_session", "session_id", manifest["form_session_ids"]),
        ("rehab_assessment", "assessment_id", manifest["assessment_ids"]),
        ("rehab_treatment_log", "log_id", manifest["log_ids"]),
        ("rehab_treatment_cycle", "cycle_id", manifest["cycle_ids"]),
        ("rehab_care_plan", "plan_id", manifest["plan_ids"]),
        ("rehab_order", "order_id", manifest["order_ids"]),
        ("rehab_visit", "visit_id", manifest["visit_ids"]),
    ]
    lines = [
        "-- 康复医嘱试点导入回滚（按本次真实 id 精准删除，外键逆序）",
        f"-- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "-- 警告：执行前请确认库中 id 未被其它业务复用；更稳妥用 backup SQL 整表恢复。",
        "SET FOREIGN_KEY_CHECKS = 0;", "START TRANSACTION;", "",
    ]
    for table, col, ids in steps:
        lines.append(f"DELETE FROM {table} WHERE {clause(col, ids)}")
    lines += ["", "COMMIT;", "SET FOREIGN_KEY_CHECKS = 1;",
              "", "-- 配置种子 rehab_assess_mapping 为全局幂等配置，通常保留；",
              "-- 特殊项目（吞咽/言语/认知）走 clinical_config 常量，无表可回滚。"]
    with open(dest, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return dest


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="康复医嘱试点患者正式入库")
    ap.add_argument("--report", default=DEFAULT_REPORT)
    ap.add_argument("--out-dir", default=DEFAULT_OUT)
    ap.add_argument("--write", action="store_true", help="正式写库；不带则仅演练校验")
    args = ap.parse_args()
    with open(args.report, encoding="utf-8") as f:
        data = json.load(f)
    packets = data["patients"]
    env = load_env()
    versions = load_template_versions(env)
    os.makedirs(args.out_dir, exist_ok=True)

    if not args.write:
        print(f"[演练] 读取 {len(packets)} 个患者，'{args.report}'")
        n_plans = sum(len(p["plans"]) for p in packets)
        n_cycles = sum(len(p["cycles"]) for p in packets)
        n_logs = sum(len(p["treat_logs"]) for p in packets)
        n_assess = sum(len(p["assessments"]) for p in packets)
        n_phases = sum(len(a["phases"]) for p in packets for a in p["assessments"])
        print(f"  预计写入：plan {n_plans} / cycle {n_cycles} / log {n_logs} / assess {n_assess} / phases {n_phases}")
        print("  外键映射校验：")
        ok = True
        for p in packets:
            plan_ids = {pl["plan_id"] for pl in p["plans"]}
            cycle_ids = {c["cycle_id"] for c in p["cycles"]}
            for c in p["cycles"]:
                if c["plan_id"] not in plan_ids:
                    print(f"    [ERR] {p['patient']} cycle.plan_id={c['plan_id']} 无对应计划"); ok = False
            for lg in p["treat_logs"]:
                if lg["cycle_id"] not in cycle_ids:
                    print(f"    [ERR] {p['patient']} log.cycle_id={lg['cycle_id']} 无对应周期"); ok = False
            for a in p["assessments"]:
                if a["plan_id"] not in plan_ids:
                    print(f"    [ERR] {p['patient']} assess.plan_id={a['plan_id']} 无对应计划"); ok = False
        print("  结果：", "全部外键映射有效，可执行 --write" if ok else "存在无效映射，请先修复")
        raise SystemExit(0 if ok else 1)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = backup_tables(env, args.out_dir, ts)
    print("已备份：", backup)
    conn = connect(env)
    manifest = {k: [] for k in ["visit_ids", "order_ids", "plan_ids", "cycle_ids", "log_ids",
                                "assessment_ids", "form_session_ids", "form_record_ids"]}
    try:
        # DDL 在事务外单独执行（MySQL DDL 会隐式提交），扩列幂等
        with conn.cursor() as cur:
            ensure_schema(cur)
        conn.commit()
        with conn.cursor() as cur:
            precheck(cur, packets)
            seeded = seed_config(cur, env)
            for pkt in packets:
                insert_patient(cur, pkt, versions, manifest)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    rollback = write_rollback(args.out_dir, ts, manifest)
    write_report(args.out_dir, ts, packets, manifest, seeded, backup, rollback)
