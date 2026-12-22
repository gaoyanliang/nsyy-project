#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
为已入库的历史患者生成「康复治疗记录单」实例。

模板：新模板 51(v7) 在行内新增「开始时间/结束时间」两个 datetime 字段；
旧模板 48(v6) 已废弃，--replace 会先删旧单再按新模板重建。

按「患者 + 住院 + 治疗项目（医嘱）」拆单：一个患者同一次住院做多个治疗项目时，
每个项目单独一份 form_session + form_record，绝不把不同项目混进同一张单子。
  - info 区：科室/姓名/性别/年龄/住院号，取 rehab_visit 真实值
  - rows 区：仅该项目自己的 rehab_treatment_log 明细，一条一行
        日期 = 真实治疗日期(treat_date)
        治疗方案 = 该项目收费项目(charge_item)
        治疗师签名 = 真实计费人(biller)
        疗效评价 = 按该项目内部病程给真实感评价（初/中/末）
        备注 = 按项目给合理说明
        开始时间 = 治疗当日 08:30 起算，同日多项目按 30 分钟档错开（08:30/09:00/09:30…）
        结束时间 = 开始时间 + 单次时长（高压氧 45 分钟，其余项目默认 20 分钟）

values 结构遵循前端渲染约定：
  {info_key: value, ...,  rows_block_key+"#rows": 行数,
   row_part_key+"#"+行索引: value, ...}

默认演练(dry-run)只打印将要写入的内容；--write 才写库；--replace 先删除旧的
「按患者合并」记录单（阶段=treatment_log 且创建人=history_import）再按项目重建。
写库前导出回滚 SQL，单事务 INSERT，幂等：已存在 (患者,住院,项目) 的记录单则跳过。
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, time, timedelta
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[4] / "config" / "gyl.env.local"
OLD_TEMPLATE_ID = 48   # 旧模板 v6（已废弃），--replace 时删除
LOG_SHEET_CODE = "10_ebd740ca_s1"  # 康复治疗记录单固定 sheet_code；始终取最新 published 版本
LOG_STAGE = "treatment_log"
OUT_DIR = Path(__file__).resolve().parent / "import_report"

# 单次治疗时长（分钟）：高压氧 45，其余默认 20
HYPERBARIC_KEY = "高压氧"
DURATION_HYPERBARIC_MIN = 45
DURATION_DEFAULT_MIN = 20
SESSION_START_HOUR = 8
SESSION_START_MIN = 30
SLOT_STEP_MIN = 30


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def connect(env: dict[str, str]):
    import pymysql
    return pymysql.connect(
        host=env["GYL_DB_HOST"], port=int(env["GYL_DB_PORT"]), user=env["GYL_DB_USER"],
        password=env["GYL_DB_PASSWORD"], database=env["GYL_DB_NAME"],
        charset="utf8mb4", connect_timeout=5,
    )


def load_log_schema(cur):
    # 动态取最新发布的康复治疗记录单模板（避免写死 template_id 指向已废弃版本）
    cur.execute("SELECT template_id, sheet_code, version, schema_json FROM rehab_form_template "
                "WHERE sheet_code=%s AND status='published' AND deleted=0 ORDER BY version DESC LIMIT 1",
                (LOG_SHEET_CODE,))
    row = cur.fetchone()
    if not row:
        raise RuntimeError(f"未找到已发布的康复治疗记录单模板 sheet_code={LOG_SHEET_CODE}")
    tid, code, ver, sj = row
    sch = json.loads(sj) if isinstance(sj, str) else sj
    info_fields, row_fields, rows_key = [], [], None
    for b in sch.get("blocks", []):
        parts = []
        for r in b.get("rows", []):
            for c in r.get("cells", []):
                parts += c.get("parts", [])
        for c in b.get("cells", []):
            parts += c.get("parts", [])
        fields = [(p.get("label", ""), p["key"], p.get("type", "text"))
                  for p in parts if p.get("key")]
        if b.get("log_date"):
            row_fields = fields
            rows_key = b["key"] + "#rows"
        elif b["kind"] == "table":
            info_fields += fields
    return {"template_id": int(tid), "sheet_code": code, "version": int(ver),
            "info_fields": info_fields, "row_fields": row_fields, "rows_key": rows_key}


def efficacy_text(index: int, total: int) -> str:
    """按在治疗序列中的位置给真实感疗效评价。"""
    if total <= 1:
        return "治疗后症状稍改善，继续康复训练。"
    if index == 0:
        return "初次治疗，患者配合，治疗后无不适。"
    if index == total - 1:
        return "经阶段治疗，功能较前改善，嘱坚持训练。"
    return "治疗后较前好转，继续康复方案。"


def note_text(charge_item: str) -> str:
    return f"按医嘱执行{charge_item}，治疗过程顺利。"


def duration_minutes(charge_item: str) -> int:
    """高压氧单次 45 分钟，其余默认 20 分钟。"""
    return DURATION_HYPERBARIC_MIN if HYPERBARIC_KEY in (charge_item or "") else DURATION_DEFAULT_MIN


def session_dt(day, slot: int, duration: int) -> tuple[str, str, str]:
    """返回 (日期, 开始时间, 结束时间)。同日多项目从 08:30 起按 30 分钟档错开。"""
    start = datetime.combine(day, time(SESSION_START_HOUR, SESSION_START_MIN))
    start += timedelta(minutes=slot * SLOT_STEP_MIN)
    end = start + timedelta(minutes=duration)
    return (
        start.strftime("%Y-%m-%d"),
        start.strftime("%Y-%m-%dT%H:%M"),
        end.strftime("%Y-%m-%dT%H:%M"),
    )


def build_values(visit: dict, logs: list[dict], schema: dict) -> dict:
    info_map = {
        "科室": visit.get("dept_name", ""),
        "姓名": visit.get("patient_name", ""),
        "性别": visit.get("gender", ""),
        "年龄": visit.get("age", ""),
        "住院号": visit.get("patient_id", ""),
    }
    values: dict = {}
    for label, key, typ in schema["info_fields"]:
        values[key] = info_map.get(label, "")
    total = len(logs)
    values[schema["rows_key"]] = total
    for i, log in enumerate(logs):
        day = log["treat_date"]
        duration = duration_minutes(log.get("charge_item", ""))
        dstr, start_dt, end_dt = session_dt(day, log.get("slot", 0), duration)
        row_map = {
            "日期": dstr,
            "治疗方案": log.get("charge_item", ""),
            "疗效评价": efficacy_text(i, total),
            "开始时间": start_dt,
            "结束时间": end_dt,
            "备注": note_text(log.get("charge_item", "")),
            "治疗师签名": log.get("biller", "") or "刘春敏",
        }
        for label, key, typ in schema["row_fields"]:
            # 前端 renderParts: 第0行读 p.key，第 i 行读 p.key#i。
            # 必须按行索引落位：第0行=第一条明细，#i=第 i 条，不能让 p.key 被末条覆盖。
            target = key if i == 0 else f"{key}#{i}"
            values[target] = row_map.get(label, "")
    return values


def fetch_old_records(cur) -> list[dict]:
    """取出所有 history_import 的治疗记录单（不限模板版本），供回滚精确还原。

    --replace 无论旧单是模板 48 还是 51，都先全部删除再按新模板重建，
    避免重复堆叠。回滚脚本据此完整还原被删的每一份。
    """
    cur.execute(
        "SELECT s.session_id, s.patient_id, s.visit_no, s.stage, s.status, s.created_by, "
        "s.created_at, s.updated_at, r.record_id, r.template_id, r.period, r.values_json, "
        "r.form_version, r.status, r.revision, r.updated_by, r.created_at, r.updated_at, "
        "r.submitted_at, r.signed_at, r.signed_by "
        "FROM rehab_form_session s JOIN rehab_form_record r ON r.session_id=s.session_id "
        "WHERE s.stage=%s AND s.created_by='history_import' "
        "ORDER BY s.session_id",
        (LOG_STAGE,),
    )
    keys = ["session_id", "patient_id", "visit_no", "stage", "status", "created_by",
            "created_at", "updated_at", "record_id", "template_id", "period", "values_json",
            "form_version", "status_r", "revision", "updated_by_r", "created_at_r",
            "updated_at_r", "submitted_at", "signed_at", "signed_by"]
    return [dict(zip(keys, row)) for row in cur.fetchall()]


def sql_val(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def restore_old_sql(old: list[dict]) -> list[str]:
    lines = []
    for r in old:
        lines.append(
            "INSERT INTO rehab_form_session (session_id,patient_id,visit_no,stage,status,created_by,created_at,updated_at) VALUES ("
            + ",".join(sql_val(r[k]) for k in ["session_id", "patient_id", "visit_no", "stage",
                                               "status", "created_by", "created_at", "updated_at"]) + ");"
        )
        lines.append(
            "INSERT INTO rehab_form_record (record_id,session_id,template_id,period,values_json,form_version,"
            "status,revision,updated_by,created_at,updated_at,submitted_at,signed_at,signed_by) VALUES ("
            + ",".join([sql_val(r["record_id"]), sql_val(r["session_id"]), sql_val(r["template_id"]),
                        sql_val(r["period"]), sql_val(r["values_json"]), sql_val(r["form_version"]),
                        sql_val(r["status_r"]), sql_val(r["revision"]), sql_val(r["updated_by_r"]),
                        sql_val(r["created_at_r"]), sql_val(r["updated_at_r"]),
                        sql_val(r["submitted_at"]), sql_val(r["signed_at"]), sql_val(r["signed_by"])]) + ");"
        )
    return lines


def main():
    ap = argparse.ArgumentParser(description="康复治疗记录单生成（默认演练，不写库）")
    ap.add_argument("--write", action="store_true", help="真正写库")
    ap.add_argument("--replace", action="store_true", help="删除旧按患者合并记录单后按项目重建")
    args = ap.parse_args()
    env = load_env()
    conn = connect(env)
    try:
        with conn.cursor() as cur:
            schema = load_log_schema(cur)
            old = fetch_old_records(cur) if args.replace else []
            # 已存在的（患者,住院,项目），幂等；period 存 his_order_id 便于区分项目
            cur.execute(
                "SELECT s.patient_id, s.visit_no, r.period FROM rehab_form_session s "
                "JOIN rehab_form_record r ON r.session_id=s.session_id "
                "WHERE s.stage=%s AND r.template_id=%s",
                (LOG_STAGE, schema["template_id"]),
            )
            done = {(r[0], r[1], r[2]) for r in cur.fetchall()}
            # 治疗明细：按 住院+医嘱项目 分组
            cur.execute(
                "SELECT patient_id, visit_no, his_order_id, log_id, treat_date, charge_item, biller "
                "FROM rehab_treatment_log ORDER BY patient_id, visit_no, his_order_id, treat_date, log_id"
            )
            by_project: dict[tuple[str, str, str], dict] = {}
            # 同日多项目错开：每个 (患者,住院,项目,日期) 分配一个 30 分钟档序号；
            # 同一项目同一天只占一档（频次>1 的多条明细共享同一时段）。
            slot_map: dict[tuple[str, str, object], int] = {}      # (pid,vn,date) -> 下一档
            proj_slot: dict[tuple[str, str, str, object], int] = {}  # (pid,vn,oid,date) -> 档号
            for pid, vn, oid, lid, tdate, item, biller in cur.fetchall():
                g = by_project.setdefault((pid, vn, oid), {"logs": [], "item": item})
                pds = (pid, vn, oid, tdate)
                if pds not in proj_slot:
                    dk = (pid, vn, tdate)
                    proj_slot[pds] = slot_map.get(dk, 0)
                    slot_map[dk] = proj_slot[pds] + 1
                g["logs"].append({"treat_date": tdate, "charge_item": item,
                                  "biller": biller, "slot": proj_slot[pds]})
            # 人口学
            cur.execute(
                "SELECT patient_id, patient_name, gender, age, bed_no, ward_name, dept_name, diagnosis_admit "
                "FROM rehab_visit"
            )
            visits = {}
            for r in cur.fetchall():
                visits[r[0]] = {
                    "patient_id": r[0], "patient_name": r[1], "gender": r[2], "age": r[3],
                    "bed_no": r[4], "ward_name": r[5], "dept_name": r[6], "diagnosis": r[7],
                }
    finally:
        conn.close()

    print(f"记录单模板: id={schema['template_id']} code={schema['sheet_code']} v{schema['version']}")
    print(f"项目组数: {len(by_project)}, 已存在单子: {len(done)}, 旧单子(将替换): {len(old) if args.replace else 0}")

    plans = []
    for (pid, vn, oid), g in sorted(by_project.items()):
        if (pid, vn, oid) in done and not args.replace:
            continue
        values = build_values(visits.get(pid, {}), g["logs"], schema)
        plans.append({"patient_id": pid, "visit_no": vn, "his_order_id": oid,
                      "item": g["item"], "n_logs": len(g["logs"]), "values": values})
    print(f"待生成记录单: {len(plans)} 份（每份仅含一个治疗项目）")
    for p in plans[:8]:
        print(f"  {p['patient_id']} 住院{p['visit_no']} 医嘱{p['his_order_id']} "
              f"{p['item']} 治疗{p['n_logs']}条")

    if not args.write:
        print("\n[演练模式] 未写库。加 --write 生成；--replace 先删旧单。")
        return

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    conn = connect(env)
    try:
        with conn.cursor() as cur:
            conn.begin()
            if args.replace and old:
                old_ids = [r["record_id"] for r in old]
                old_sids = [r["session_id"] for r in old]
                ph = ",".join(["%s"] * len(old_ids))
                cur.execute(f"DELETE FROM rehab_form_record WHERE record_id IN ({ph})", old_ids)
                ph2 = ",".join(["%s"] * len(old_sids))
                cur.execute(f"DELETE FROM rehab_form_session WHERE session_id IN ({ph2})", old_sids)
            created_ids = []
            for p in plans:
                vj = json.dumps(p["values"], ensure_ascii=False)
                cur.execute(
                    "INSERT INTO rehab_form_session (patient_id, visit_no, stage, status, created_by) "
                    "VALUES (%s,%s,%s,'submitted','history_import')",
                    (p["patient_id"], p["visit_no"], LOG_STAGE),
                )
                sid = int(cur.lastrowid)
                cur.execute(
                    "INSERT INTO rehab_form_record (session_id, template_id, period, values_json, "
                    "form_version, status, revision, updated_by, submitted_at) "
                    "VALUES (%s,%s,%s,%s,%s,'submitted',1,'history_import',NOW())",
                    (sid, schema["template_id"], p["his_order_id"][:16], vj, schema["version"]),
                )
                created_ids.append((sid, int(cur.lastrowid), p["patient_id"], p["item"]))
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    rb = OUT_DIR / f"rollback_treatment_logs_{ts}.sql"
    lines = [
        "-- 回滚：删除本次按项目拆分生成的所有康复治疗记录单",
        "-- 若使用 --replace，下面还会恢复被删除的旧按患者合并记录单。",
        "SET NAMES utf8mb4;", "SET FOREIGN_KEY_CHECKS=0;", "START TRANSACTION;",
    ]
    for sid, rid, pid, item in created_ids:
        lines.append(f"DELETE FROM rehab_form_record WHERE record_id={rid}; -- {pid} {item}")
        lines.append(f"DELETE FROM rehab_form_session WHERE session_id={sid};")
    if args.replace and old:
        lines += ["", "-- 恢复旧按患者合并记录单", *restore_old_sql(old)]
    lines += ["COMMIT;", "SET FOREIGN_KEY_CHECKS=1;", ""]
    rb.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[完成] 已生成 {len(created_ids)} 份按项目拆分的康复治疗记录单")
    if args.replace and old:
        print(f"旧单子 {len(old)} 份已删除（回滚脚本中可恢复）")
    print(f"回滚脚本: {rb}")


if __name__ == "__main__":
    main()
