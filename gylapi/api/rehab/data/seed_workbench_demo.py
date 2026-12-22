"""康复工单演示数据：最近 4 天，覆盖全部状态组合，供整页功能测试。

默认只演练；必须显式 --write 才写库。所有演示数据使用 DEMO 前缀的
就诊号/医嘱号，与真实历史数据隔离；写入放在一个事务里，并把自增 ID
记录到 demo_workbench_ids.json（重复执行先清理，天然幂等），同时生成
回滚 SQL 到 import_report/。

覆盖（默认人员 staff_id=2 牛威，一部治疗师）：
- 治疗分配：未开始/已开始/已执行 × 有/无治疗流水 × 有/无 form_record_id
  × 有/无已提交评定单；今天 16 条（触发分组分页），近 3 天各 2 条（折叠分组）。
- 评定待办：todo / doing / done / overdue / template_pick 五种状态。
- 调班申请：待本人确认 pending 两条（统计卡 swap_pending）。
- 调休额度：主人今天有效 2 天（统计卡 comp_leave_days）。
- 第二人 staff_id=62 高欣也有少量数据，便于切换人员测试。

用法：
    GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python -m gylapi.api.rehab.data.seed_workbench_demo
    GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python -m gylapi.api.rehab.data.seed_workbench_demo --write
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_ID_FILE = _HERE / "demo_workbench_ids.json"
_REPORT_DIR = _HERE / "import_report"

_STAFF_MAIN = 2    # 牛威（一部治疗师）
_STAFF_OTHER = 62  # 高欣
_MAIN_NAME = "牛威"
_BILLER = "DEMO"

# (day_offset, slot, demo plan序号, start_status, 有流水, 流水带记录单, 该visit有评定单, 分配人)
SPECS: tuple[tuple[int, str, int, str, bool, bool, bool, int], ...] = (
    (0, "AM", 0, "未开始", False, False, False, _STAFF_MAIN),
    (0, "PM", 1, "已执行", True,  True,  True,  _STAFF_MAIN),
    (0, "AM", 2, "已执行", True,  False, False, _STAFF_MAIN),
    (0, "PM", 3, "未开始", False, False, True,  _STAFF_MAIN),
    (0, "AM", 4, "已执行", True,  True,  True,  _STAFF_MAIN),
    (0, "PM", 5, "已执行", False, False, True,  _STAFF_MAIN),
    (0, "AM", 6, "已开始", False, False, False, _STAFF_MAIN),
    (0, "PM", 7, "未开始", False, False, True,  _STAFF_MAIN),
    (0, "AM", 8, "已执行", True,  True,  False, _STAFF_MAIN),
    (0, "PM", 9, "已执行", True,  False, True,  _STAFF_MAIN),
    (0, "AM", 10, "未开始", False, False, False, _STAFF_MAIN),
    (0, "PM", 11, "已执行", True,  True,  True,  _STAFF_MAIN),
    (0, "AM", 12, "已开始", False, False, True,  _STAFF_MAIN),
    (0, "PM", 13, "未开始", False, False, False, _STAFF_MAIN),
    (0, "AM", 14, "已执行", True,  True,  False, _STAFF_MAIN),
    (0, "PM", 15, "未开始", False, False, True,  _STAFF_OTHER),
    (-1, "AM", 3, "已执行", True,  True,  True,  _STAFF_MAIN),
    (-1, "PM", 4, "未开始", False, False, False, _STAFF_MAIN),
    (-2, "AM", 5, "已执行", True,  False, True,  _STAFF_MAIN),
    (-2, "PM", 6, "已执行", False, False, False, _STAFF_MAIN),
    (-3, "AM", 7, "未开始", False, False, True,  _STAFF_MAIN),
    (-3, "PM", 8, "已执行", True,  True,  False, _STAFF_OTHER),
)

# (day_offset, time, type, status, demo plan序号, 备注)
TASK_SPECS: tuple[tuple[int, str, str, str, int, str], ...] = (
    (0, "10:00", "assessment_initial", "todo", 0, "首次评定待完成"),
    (0, "14:30", "assessment_mid", "doing", 1, "中期评定填写中"),
    (-1, "09:00", "assessment_final", "done", 2, "末期评定已完成"),
    (-2, "16:00", "assessment_initial", "overdue", 3, "首次评定已逾期"),
    (-3, "11:00", "template_pick", "todo", 4, "待选定评估单模板"),
)

_KEYS = ("visits", "plans", "cycles", "assessments", "assigns", "logs",
         "tasks", "swaps", "credits")


def _source_rows(db: Any) -> tuple[list[dict[str, Any]], list[int]]:
    # 排除既往演示行（DEMO 前缀），否则重复执行会把演示数据当真实源再生成一遍。
    visits = db.query_all(
        "SELECT patient_id, visit_no, patient_name, gender, age, dept_code, dept_name "
        "FROM rehab_visit WHERE visit_no NOT LIKE 'D%' ORDER BY visit_no LIMIT 17"
    )
    plans = db.query_all(
        "SELECT visit_no, patient_id, his_order_id, item_name FROM rehab_care_plan "
        "WHERE his_order_id NOT LIKE 'DEMO%' ORDER BY plan_id"
    )
    seen: set[str] = set()
    plans = [p for p in plans if not (p["visit_no"] in seen or seen.add(p["visit_no"]))]
    if len(visits) < 17 or len(plans) < 17:
        raise RuntimeError("现有就诊/计划不足 17 条，请先导入历史医嘱数据")
    records = [int(r["record_id"]) for r in db.query_all(
        "SELECT record_id FROM rehab_form_record ORDER BY record_id LIMIT 10"
    )]
    if not records:
        raise RuntimeError("rehab_form_record 无数据，无法演示「治疗记录已写」")
    return (visits, plans), records


def build(visits: list[dict[str, Any]], plans: list[dict[str, Any]],
          records: list[int], today: date) -> dict[str, Any]:
    """纯函数：构造全部待插入行。"""
    demo_visits: list[tuple[Any, ...]] = []
    demo_plans: list[tuple[Any, ...]] = []
    demo_cycles: list[tuple[Any, ...]] = []
    demo: list[dict[str, Any]] = []
    # 按 visit_no 精确关联：visits 按 visit_no 排序、plans 按 plan_id 去重，两者顺序不同，
    # zip 按位置配对会把甲患者姓名配到乙患者编号（曾导致同一 patient_id 下挂两个不同姓名）。
    visit_by_no = {str(v.get("visit_no") or ""): v for v in visits}
    for p in plans:
        v = visit_by_no.get(str(p.get("visit_no") or ""), {})
        # 演示行用独立 DEMO 前缀 patient_id，绝不沿用真实住院号，避免污染历史患者聚合。
        demo_pid = "DEMO" + str(p["patient_id"])
        dno = "D" + str(p["visit_no"])
        dorder = "DEMO" + str(p["his_order_id"])
        demo_visits.append((
            demo_pid, dno, v.get("patient_name") or "", v.get("gender") or "",
            v.get("age") or "", v.get("dept_code") or "", v.get("dept_name") or "",
        ))
        demo_plans.append((
            demo_pid, dno, dorder, "long", "", p["item_name"],
            None, None, 0, 0, 0, 0, None, 0, "", "active",
        ))
        demo_cycles.append((len(demo) + 1,))  # 占位：插入 plans 后按序号映射真实 plan_id
        demo.append({"no": dno, "order": dorder, "pid": demo_pid,
                     "item": p["item_name"]})

    assigns: list[tuple[Any, ...]] = []
    logs: list[tuple[Any, ...]] = []
    tasks: list[tuple[Any, ...]] = []
    swaps: list[tuple[Any, ...]] = []
    assessments: list[tuple[Any, ...]] = []
    credits: list[tuple[Any, ...]] = []
    need_assess: dict[int, dict[str, Any]] = {}
    record_seq = 0
    for offset, slot, pidx, start_status, has_log, has_form, has_assess, staff_id in SPECS:
        p = demo[pidx]
        day = today + timedelta(days=offset)
        assigns.append((
            day.isoformat(), slot, p["pid"], p["no"], pidx + 1,
            staff_id, "therapist", "manual", 0, start_status,
        ))
        if has_log:
            form_id = None
            if has_form:
                form_id = records[record_seq % len(records)]
                record_seq += 1
            logs.append((
                pidx + 1, p["no"], p["order"], p["pid"], day.isoformat(), staff_id,
                None, form_id, "manual", p["item"], "康复科", 1, "次", _BILLER,
                day.isoformat(), "submitted",
            ))
        if has_assess:
            need_assess[pidx] = p
    for i, (pidx, p) in enumerate(sorted(need_assess.items())):
        assessments.append((
            p["pid"], p["no"], pidx + 1, "general", "", "moca_demo", "",
            1, "auto", "", "manual_pick", 0, "submitted" if i % 2 else "signed",
        ))
    for offset, tm, task_type, status, pidx, remark in TASK_SPECS:
        p = demo[pidx]
        due = datetime.combine(today + timedelta(days=offset), datetime.min.time())
        hh, mm = (int(x) for x in tm.split(":"))
        due = due.replace(hour=hh, minute=mm)
        tasks.append((
            task_type, "assessment", str(pidx + 1), p["pid"], p["no"],
            _MAIN_NAME, due.strftime("%Y-%m-%d %H:%M:%S"), status, "[DEMO] " + remark,
        ))
    swaps.append((today.isoformat(), _STAFF_OTHER, _STAFF_MAIN, "", "pending", "高欣"))
    swaps.append(((today - timedelta(days=1)).isoformat(), 1, _STAFF_MAIN, "", "pending", "刘春敏"))
    # 主人今天有效的调休额度（2 天 = 4 个半天）
    credits.append((
        "DEMO|2026-12-19|2", _STAFF_MAIN, "12496", "therapist",
        (today - timedelta(days=3)).isoformat(), "holiday", 4, 4,
        (today - timedelta(days=2)).isoformat(),
        (today + timedelta(days=27)).isoformat(),
    ))
    return {"visits": demo_visits, "plans": demo_plans, "cycles": demo_cycles,
            "assessments": assessments, "assigns": assigns, "logs": logs,
            "tasks": tasks, "swaps": swaps, "credits": credits}


def _insert(cur: Any, sql: str, params: tuple[Any, ...]) -> int:
    cur.execute(sql, params)
    return int(cur.lastrowid or 0)


def _cleanup(cur: Any, ids: dict[str, list[int]]) -> None:
    for table, column, key in (
        ("rehab_swap_request", "swap_id", "swaps"),
        ("rehab_task", "task_id", "tasks"),
        ("rehab_comp_credit", "credit_id", "credits"),
        ("rehab_treatment_log", "log_id", "logs"),
        ("rehab_assignment", "assign_id", "assigns"),
        ("rehab_assessment", "assessment_id", "assessments"),
        ("rehab_treatment_cycle", "cycle_id", "cycles"),
        ("rehab_care_plan", "plan_id", "plans"),
        ("rehab_visit", "visit_id", "visits"),
    ):
        for rid in ids.get(key, []):
            cur.execute(f"DELETE FROM {table} WHERE {column} = %s", (rid,))


def run(*, write: bool, today: date) -> dict[str, Any]:
    from ....core.db import configure_database, db as g, shutdown_database

    configure_database()
    try:
        (visits, plans), records = _source_rows(g)
        data = build(visits, plans, records, today)
        summary = {k: len(v) for k, v in data.items()}
        old_ids = {k: [] for k in _KEYS}
        if write:
            if _ID_FILE.exists():
                try:
                    saved = json.loads(_ID_FILE.read_text(encoding="utf-8"))
                    for k in _KEYS:
                        old_ids[k] = [int(x) for x in saved.get(k, [])]
                except (ValueError, OSError):
                    pass
            if not any(old_ids.values()):
                old_tasks = g.query_all(
                    "SELECT task_id FROM rehab_task WHERE remark LIKE '[DEMO]%'"
                )
                old_ids["tasks"] = [int(r["task_id"]) for r in old_tasks]
        if not write:
            return {"dry_run": True, "today": today.isoformat(), "counts": summary}

        ids: dict[str, list[int]] = {k: [] for k in _KEYS}
        with g.transaction() as cur:
            if any(old_ids.values()):
                _cleanup(cur, old_ids)
            specs = (
                ("visits", "INSERT INTO rehab_visit (patient_id, visit_no, patient_name, gender, age, dept_code, dept_name) VALUES (%s,%s,%s,%s,%s,%s,%s)", "visit_id"),
                ("plans", "INSERT INTO rehab_care_plan (patient_id, visit_no, his_order_id, order_type, item_code, item_name, start_at, end_at, planned_sessions, done_sessions, done_days, is_first, owner_staff_id, need_review, special_type, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", "plan_id"),
                ("cycles", "INSERT INTO rehab_treatment_cycle (plan_id) VALUES (%s)", "cycle_id"),
                ("assessments", "INSERT INTO rehab_assessment (patient_id, visit_no, plan_id, kind, special_type, template_code, template_candidates, phase_count, pick_mode, guardrail_group, reason, need_review, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", "assessment_id"),
                ("assigns", "INSERT INTO rehab_assignment (assign_date, slot, patient_id, visit_no, plan_id, staff_id, role, source, score, start_status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", "assign_id"),
                ("logs", "INSERT INTO rehab_treatment_log (cycle_id, visit_no, his_order_id, patient_id, treat_date, staff_id, content_json, form_record_id, source, charge_item, exec_dept, charge_qty, charge_unit, biller, charge_date, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", "log_id"),
                ("tasks", "INSERT INTO rehab_task (type, source_type, source_id, patient_id, visit_no, assignee, due_at, status, remark) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", "task_id"),
                ("swaps", "INSERT INTO rehab_swap_request (assign_date, from_staff, to_staff, assign_ids, status, created_by) VALUES (%s,%s,%s,%s,%s,%s)", "swap_id"),
            )
            # plan/cycle 在库里是自增 ID，build() 里用序号占位；插入真实
            # plan 后必须把序号换成真实 ID，否则 assignment/assessment/task
            # 会指向库里已有的老计划，导致 his_order_id 与流水对不上。
            def real_plan(seq: int) -> int:
                return int(ids["plans"][int(seq) - 1])

            def mapped(key: str, params: tuple[Any, ...], idx: int) -> tuple[Any, ...]:
                p = list(params)
                if key in ("assigns", "assessments"):
                    p[4 if key == "assigns" else 2] = real_plan(p[4 if key == "assigns" else 2])
                elif key == "tasks":
                    p[2] = str(real_plan(int(p[2])))
                return tuple(p)

            for key, sql, _ in specs:
                if key == "cycles":
                    continue  # cycle 依赖真实 plan_id，单独处理
                for params in data[key]:
                    ids[key].append(_insert(cur, sql, mapped(key, params, len(ids[key]))))
            # cycle 的占位序号 → 真实 plan_id → 自增 cycle_id；
            # logs 里 cycle_id 原本存的是序号+1，这里一并映射为真实 cycle_id。
            for seq, in data["cycles"]:
                ids["cycles"].append(_insert(cur,
                    "INSERT INTO rehab_treatment_cycle (plan_id, seq) VALUES (%s, %s)",
                    (ids["plans"][seq - 1], 1),
                ))
            if ids["cycles"]:
                for i, params in enumerate(data["logs"]):
                    real_cycle = ids["cycles"][params[0] - 1]
                    cur.execute(
                        "UPDATE rehab_treatment_log SET cycle_id=%s WHERE log_id=%s",
                        (real_cycle, ids["logs"][i]),
                    )
            for params in data["credits"]:
                cur.execute(
                    "INSERT INTO rehab_comp_credit (credit_key, staff_id, dept_code, role, "
                    "source_date, source_type, earned_half_days, remaining_half_days, "
                    "valid_from, valid_until) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE remaining_half_days=VALUES(remaining_half_days)",
                    params,
                )
        _ID_FILE.write_text(json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8")
        _REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        rb = _REPORT_DIR / f"rollback_workbench_demo_{stamp}.sql"
        lines = ["-- 康复工单演示数据回滚（按本次插入的自增 ID 精确删除）",
                 "-- 注意：credits 按 credit_key 删除"]
        for table, column, key in (
            ("rehab_swap_request", "swap_id", "swaps"),
            ("rehab_task", "task_id", "tasks"),
            ("rehab_treatment_log", "log_id", "logs"),
            ("rehab_assignment", "assign_id", "assigns"),
            ("rehab_assessment", "assessment_id", "assessments"),
            ("rehab_treatment_cycle", "cycle_id", "cycles"),
            ("rehab_care_plan", "plan_id", "plans"),
            ("rehab_visit", "visit_id", "visits"),
        ):
            for rid in ids[key]:
                lines.append(f"DELETE FROM {table} WHERE {column} = {rid};")
        lines.append("DELETE FROM rehab_comp_credit WHERE credit_key = 'DEMO|2026-12-19|2';")
        rb.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"dry_run": False, "today": today.isoformat(), "counts": summary,
                "ids_file": str(_ID_FILE), "rollback_sql": str(rb)}
    finally:
        shutdown_database()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="康复工单演示数据（近4天全状态）")
    parser.add_argument("--write", action="store_true", help="实际写库；不传只演练")
    parser.add_argument("--date", default=date.today().isoformat(), help="基准日期，默认今天")
    args = parser.parse_args()
    try:
        out = run(write=args.write, today=date.fromisoformat(args.date))
        print(json.dumps(out, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - CLI 顶层失败必须非零退出
        print(f"seed_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
