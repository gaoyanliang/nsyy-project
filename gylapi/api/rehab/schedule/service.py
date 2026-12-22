"""康复排班核心算法（纯函数，不访问数据库）。

输入是人员档案 + 日期区间 + 节假日/补班日历，输出是可直接入库的排班行、
调休额度行与统计。所有中间状态都是函数局部变量，不占用 worker 内存，
同一批输入必然得到同一批输出（便于历史回填重跑与对账）。

排班口径：
1. 行政班按"部门全员"生成：工作日上午+下午，周六仅上午；调休消费时把
   对应行政班行替换为 comp_leave，净出勤仍为每周 5.5 天。
2. 值班按"半天 2 名治疗师 / 半天 1 名评估师"生成。周六下午只占 PM；
   周日与节假日占 AM+PM，同一组人覆盖两个半天，因此值班一天得一天调休。
3. 调休额度以半天计，值班次日起 1 个自然月内有效且不超过当年 12/31
   （跨年清零）；优先按整天（2 个半天）消费，否则按半天消费。
   消费只替换行政班行，不影响值班行。
4. 年假按人可配（默认 5 天 = 10 个半天），历史 2025-2026 数据全年均匀
   分散到工作日；年假不产生也不消耗调休，将来由管理员在页面上自行排。
5. 人员按入职日期过滤，离职日期之后不再排班；未收录年份按普通周末处理。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from .. import config as cfg

SLOT_ORDER = cfg.SLOTS


class RehabError(ValueError):
    """排班业务校验失败（路由转成 code=50000）。"""


@dataclass(frozen=True, slots=True)
class Staff:
    staff_id: int
    dept_code: str
    staff_name: str
    role: str
    hire_date: date
    leave_date: date | None = None
    annual_leave_days: int = cfg.DEFAULT_ANNUAL_LEAVE_DAYS


@dataclass(frozen=True, slots=True)
class ScheduleRow:
    cal_date: date
    slot: str
    dept_code: str
    staff_id: int
    role: str
    slot_type: str
    season: str
    time_range: str
    holiday_name: str
    credit_key: str = ""
    source: str = cfg.SOURCE_GENERATED

    def as_params(self) -> tuple[Any, ...]:
        return (
            self.cal_date.isoformat(), self.slot, self.dept_code, self.staff_id,
            self.role, self.slot_type, self.season, self.time_range,
            self.holiday_name, self.credit_key, self.source,
        )


@dataclass(frozen=True, slots=True)
class CompCredit:
    credit_key: str
    staff_id: int
    dept_code: str
    role: str
    source_date: date
    source_type: str
    earned_half_days: int
    remaining_half_days: int
    valid_from: date
    valid_until: date

    def as_params(self) -> tuple[Any, ...]:
        return (
            self.credit_key, self.staff_id, self.dept_code, self.role,
            self.source_date.isoformat(), self.source_type, self.earned_half_days,
            self.remaining_half_days, self.valid_from.isoformat(),
            self.valid_until.isoformat(),
        )


def validate_slot_type(value: Any) -> str:
    """校验单元格班次类型；空值表示删除该半天的排班。"""
    text = str(value or "").strip()
    if text not in cfg.SLOT_TYPES:
        raise RehabError(f"未知班次类型: {text or '(空)'}")
    return text


def validate_slot(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text not in SLOT_ORDER:
        raise RehabError(f"时段只能是 AM/PM: {text}")
    return text


def manual_credit_key(day: date, staff_id: int) -> str:
    """人工值班的调休额度键；与生成逻辑同格式（日期|岗位|人员），便于对账。"""
    return f"{day.isoformat()}|manual|{staff_id}"


def generated_credit_key(day: date, dept_code: str, role: str, staff_id: int) -> str:
    """生成逻辑的额度键，用于人工改值班时回收原额度。"""
    return f"{day.isoformat()}|{dept_code}|{role}|{staff_id}"


def credit_window(day: date) -> tuple[date, date]:
    """值班次日起 1 个自然月的调休有效区间，且不超过当年 12/31。

    例：3/15 值班 → 3/16~4/15 可用；12/20 值班 → 12/21~12/31 可用；
    12/31 值班 → valid_from > valid_until，额度当年作废（跨年不累积）。
    """
    valid_from = day + timedelta(days=1)
    year = day.year + (1 if day.month == 12 else 0)
    month = 1 if day.month == 12 else day.month + 1
    next_same_day = date(year, month, min(day.day, calendar.monthrange(year, month)[1]))
    valid_until = min(next_same_day, date(day.year, 12, 31))
    return valid_from, valid_until


def make_manual_credit(
    staff_id: int,
    dept_code: str,
    role: str,
    day: date,
    source_type: str,
    duty_half_days: int,
) -> CompCredit:
    """按人工修改后的值班半天数构造一条调休额度。"""
    if duty_half_days <= 0:
        raise RehabError("值班半天数必须为正")
    valid_from, valid_until = credit_window(day)
    return CompCredit(
        credit_key=manual_credit_key(day, staff_id),
        staff_id=staff_id,
        dept_code=dept_code,
        role=role,
        source_date=day,
        source_type=source_type,
        earned_half_days=duty_half_days,
        remaining_half_days=duty_half_days,
        valid_from=valid_from,
        valid_until=valid_until,
    )


def plan_credit_consumption(
    admin_slots_in_window: Iterable[tuple[date, str]],
    need_half_days: int,
) -> tuple[tuple[date, str], ...]:
    """在调休有效期内挑选要替换成 comp_leave 的行政班（整天优先）。

    输入是窗口内该人仍为 admin 的 (日期, 时段) 列表，输出要占用的格子；
    纯函数，不访问数据库。与生成逻辑的「优先整天、再按半天」口径一致。
    """
    if need_half_days <= 0:
        return ()
    slots = sorted(set(admin_slots_in_window), key=lambda item: (item[0], item[1]))
    by_day: dict[date, set[str]] = {}
    for day, slot in slots:
        by_day.setdefault(day, set()).add(slot)
    chosen: list[tuple[date, str]] = []
    remaining = need_half_days
    for day in sorted(by_day):
        if remaining >= 2 and cfg.SLOT_AM in by_day[day] and cfg.SLOT_PM in by_day[day]:
            chosen.extend([(day, cfg.SLOT_AM), (day, cfg.SLOT_PM)])
            remaining -= 2
    if remaining > 0:
        for day, slot in slots:
            if remaining <= 0:
                break
            if (day, slot) in chosen:
                continue
            chosen.append((day, slot))
            remaining -= 1
    return tuple(chosen)


def parse_date(value: Any, field: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError as exc:
            raise RehabError(f"{field} 日期格式错误，应为 YYYY-MM-DD") from exc
    raise RehabError(f"{field} 日期缺失")


def parse_annual_leave_days(value: Any) -> int:
    """年假天数：空值默认 5 天；支持按人覆盖，范围 0~30 天。"""
    if value in (None, ""):
        return cfg.DEFAULT_ANNUAL_LEAVE_DAYS
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise RehabError("年假天数必须是整数") from exc
    if days < 0 or days > cfg.MAX_ANNUAL_LEAVE_DAYS:
        raise RehabError(f"年假天数必须在 0~{cfg.MAX_ANNUAL_LEAVE_DAYS} 之间")
    return days


def staff_from_dict(row: Mapping[str, Any]) -> Staff:
    """把数据库行/导入行转成不可变 Staff。staff_id 允许字符串形式。"""
    raw_id = row.get("staff_id")
    if raw_id is None:
        raise RehabError("人员缺少 staff_id")
    try:
        staff_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise RehabError("staff_id 必须为整数") from exc
    role = str(row.get("role") or "").strip()
    if role not in cfg.ROLES:
        raise RehabError(f"未知岗位: {role}")
    dept_code = str(row.get("dept_code") or "").strip()
    if dept_code not in cfg.DEPT_CODES:
        raise RehabError(f"未知科室: {dept_code}")
    leave_raw = row.get("leave_date")
    return Staff(
        staff_id=staff_id,
        dept_code=dept_code,
        staff_name=str(row.get("staff_name") or "").strip(),
        role=role,
        hire_date=parse_date(row.get("hire_date"), "hire_date"),
        leave_date=parse_date(leave_raw, "leave_date") if leave_raw not in (None, "") else None,
        annual_leave_days=parse_annual_leave_days(row.get("annual_leave_days")),
    )


def season_of(day: date) -> str:
    return cfg.SEASON_SUMMER if day.month in cfg.SUMMER_MONTHS else cfg.SEASON_WINTER


def time_range_of(day: date, slot: str) -> str:
    return cfg.TIME_RANGES[season_of(day)][slot]


def day_info(
    day: date,
    holidays: Mapping[date, str],
    makeup_days: frozenset[date],
) -> tuple[str, str]:
    """返回 (日类型, 节日名称)。调休补班优先于节假日与周末。"""
    if day in makeup_days:
        return cfg.DAY_MAKEUP, ""
    holiday_name = holidays.get(day)
    if holiday_name:
        return cfg.DAY_HOLIDAY, holiday_name
    if day.weekday() == 5:
        return cfg.DAY_SATURDAY, ""
    if day.weekday() == 6:
        return cfg.DAY_SUNDAY, ""
    return cfg.DAY_WORKDAY, ""


def admin_slots(day_type: str) -> tuple[str, ...]:
    if day_type in (cfg.DAY_WORKDAY, cfg.DAY_MAKEUP):
        return SLOT_ORDER
    if day_type == cfg.DAY_SATURDAY:
        return (cfg.SLOT_AM,)
    return ()


def duty_slots(day_type: str, role: str) -> tuple[str, ...]:
    if role == cfg.ROLE_ASSESSOR:
        return SLOT_ORDER if day_type == cfg.DAY_HOLIDAY else ()
    if day_type == cfg.DAY_SATURDAY:
        return (cfg.SLOT_PM,)
    if day_type in (cfg.DAY_SUNDAY, cfg.DAY_HOLIDAY):
        return SLOT_ORDER
    return ()


def duty_quota(role: str) -> int:
    return (
        cfg.THERAPIST_DUTY_PER_SLOT
        if role == cfg.ROLE_THERAPIST
        else cfg.ASSESSOR_DUTY_PER_SLOT
    )


def is_active(staff: Staff, day: date) -> bool:
    if day < staff.hire_date:
        return False
    return staff.leave_date is None or day <= staff.leave_date


def person_key(staff: Staff) -> str:
    """同一自然人可能同时登记治疗师与评估师两条档案，排班时按人去重。"""
    return f"{staff.dept_code}|{staff.staff_name}"


def _stable_offset(key: str, span: int) -> int:
    """由人员键生成 0~span-1 的确定性偏移（FNV-1a 散列）。

    用于年假/调休的「错峰」：不同自然人拿到不同的起始偏移，避免同一天
    全员休息。纯函数、与顺序无关，同一批输入必然得到同一批输出，保证
    历史回填重跑对账结果一致。
    """
    if span <= 1:
        return 0
    h = 0x811C9DC5
    for ch in key:
        h ^= ord(ch)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h % span


def week_bounds(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def _pick_duty_staff(
    candidates: Iterable[Staff],
    need: int,
    duty_load: dict[str, int],
    last_duty: dict[str, date],
    day: date,
) -> tuple[Staff, ...]:
    """按"近期未值班优先 → 累计值班少优先 → 人员键"稳定排序挑人。

    累计与近期均以自然人为单位（兼岗者两条档案只算一人），避免同一人
    同一天同时被治疗师池与评估师池选中。最近 2 天内值过班的人排后面。
    """
    def sort_key(staff: Staff) -> tuple[int, int, str]:
        key = person_key(staff)
        previous = last_duty.get(key)
        recent = 1 if previous is not None and 0 <= (day - previous).days < 3 else 0
        return (recent, duty_load.get(key, 0), key)

    return tuple(sorted(candidates, key=sort_key)[:need])


def build_calendar_rows(
    start: date,
    end: date,
    holidays: Mapping[date, str],
    makeup_days: frozenset[date],
) -> list[dict[str, Any]]:
    """只生成日历「例外日」：节假日 + 调休补班日。

    普通工作日/周末由 weekday() 推导，不入库；这样 730 天的日历表缩减为
    数十行，新的一年只需维护内置节假日常量（或补几条例外），无需重建全年。
    """
    rows: list[dict[str, Any]] = []
    current = start
    while current <= end:
        day_type, holiday_name = day_info(current, holidays, makeup_days)
        if day_type in (cfg.DAY_HOLIDAY, cfg.DAY_MAKEUP):
            rows.append({
                "cal_date": current.isoformat(),
                "day_type": day_type,
                "holiday_name": holiday_name,
            })
        current += timedelta(days=1)
    return rows


def generate_schedule(
    staff: Iterable[Staff],
    start: date,
    end: date,
    holidays: Mapping[date, str],
    makeup_days: frozenset[date],
    *,
    dept_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """按规则生成区间内的排班行、调休额度行和统计。"""
    start = parse_date(start, "start_date")
    end = parse_date(end, "end_date")
    if start > end:
        raise RehabError("start_date 不能晚于 end_date")

    chosen_depts = (
        tuple(cfg.DEPT_CODES) if dept_codes is None else tuple(dict.fromkeys(dept_codes))
    )
    for code in chosen_depts:
        if code not in cfg.DEPT_CODES:
            raise RehabError(f"未知科室: {code}")

    people = tuple(staff)
    # 兼岗者（同姓名+科室多条档案）统一到 staff_id 最小的主档案：
    # 行政班、值班、调休都落在主档案上，避免调休挂在一处、可休行政班却在另一处。
    primary_by_person: dict[str, Staff] = {}
    for p in people:
        key = person_key(p)
        cur = primary_by_person.get(key)
        if cur is None or p.staff_id < cur.staff_id:
            primary_by_person[key] = p
    days: list[date] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)

    # 1) 行政班：部门内所有在职人员全员排班；兼岗者一人只排一个班。
    schedule_map: dict[tuple[int, date, str], ScheduleRow] = {}
    seen_admin: set[tuple[str, date, str]] = set()
    info_by_day: dict[date, tuple[str, str]] = {
        day: day_info(day, holidays, makeup_days) for day in days
    }
    for dept_code in chosen_depts:
        dept_people = tuple(p for p in people if p.dept_code == dept_code)
        for day in days:
            day_type, holiday_name = info_by_day[day]
            for slot in admin_slots(day_type):
                slot_time = time_range_of(day, slot)
                for person in dept_people:
                    person_id = person_key(person)
                    main = primary_by_person[person_id]
                    if not is_active(main, day):
                        continue
                    if (person_id, day, slot) in seen_admin:
                        continue
                    seen_admin.add((person_id, day, slot))
                    schedule_map[(main.staff_id, day, slot)] = ScheduleRow(
                        cal_date=day,
                        slot=slot,
                        dept_code=dept_code,
                        staff_id=main.staff_id,
                        role=main.role,
                        slot_type=cfg.SLOT_TYPE_ADMIN,
                        season=season_of(day),
                        time_range=slot_time,
                        holiday_name=holiday_name,
                    )

    # 2) 值班：同一天同一岗位按组挑人，覆盖该岗位当天全部值班半天。
    duty_load: dict[str, int] = {}
    last_duty: dict[str, date] = {}
    warnings: list[str] = []
    for dept_code in chosen_depts:
        dept_people = tuple(p for p in people if p.dept_code == dept_code)
        if not dept_people:
            warnings.append(f"{dept_code} 无人员，无法安排值班")
            continue
        for day in days:
            day_type, holiday_name = info_by_day[day]
            duty_today: set[str] = set()
            for role in cfg.ROLES:
                slots = duty_slots(day_type, role)
                if not slots:
                    continue
                candidates = tuple(
                    p for p in dept_people
                    if p.role == role and is_active(p, day)
                    and person_key(p) not in duty_today
                )
                need = duty_quota(role)
                chosen = _pick_duty_staff(candidates, need, duty_load, last_duty, day)
                if len(chosen) < need:
                    warnings.append(
                        f"{day.isoformat()} {dept_code} {role} 值班人数不足: "
                        f"需要 {need}，实际 {len(chosen)}"
                    )
                for person in chosen:
                    person_id = person_key(person)
                    duty_today.add(person_id)
                    main = primary_by_person[person_id]
                    for slot in slots:
                        key = (main.staff_id, day, slot)
                        # 节假日没有行政班；若配置与日历冲突，值班覆盖行政班。
                        previous = schedule_map.get(key)
                        schedule_map[key] = ScheduleRow(
                            cal_date=day,
                            slot=slot,
                            dept_code=dept_code,
                            staff_id=main.staff_id,
                            role=main.role,
                            slot_type=cfg.SLOT_TYPE_DUTY,
                            season=season_of(day),
                            time_range=time_range_of(day, slot),
                            holiday_name=holiday_name,
                        )
                        if previous is None or previous.slot_type != cfg.SLOT_TYPE_DUTY:
                            duty_load[person_id] = duty_load.get(person_id, 0) + 1
                    last_duty[person_id] = day

    # 3) 值班折算调休额度（按实际值班半天数），次日起 1 个自然月内有效。
    credits: list[CompCredit] = []
    for dept_code in chosen_depts:
        for day in days:
            day_type, _ = info_by_day[day]
            seen_credit_people: set[str] = set()
            for person in (p for p in people if p.dept_code == dept_code):
                pkey = person_key(person)
                if pkey in seen_credit_people:
                    continue
                seen_credit_people.add(pkey)
                main = primary_by_person[pkey]
                earned = sum(
                    1
                    for slot in SLOT_ORDER
                    if (main.staff_id, day, slot) in schedule_map
                    and schedule_map[(main.staff_id, day, slot)].slot_type == cfg.SLOT_TYPE_DUTY
                )
                if earned == 0:
                    continue
                valid_from, valid_until = credit_window(day)
                credits.append(CompCredit(
                    credit_key=f"{day.isoformat()}|{dept_code}|{main.role}|{main.staff_id}",
                    staff_id=main.staff_id,
                    dept_code=dept_code,
                    role=main.role,
                    source_date=day,
                    source_type=day_type,
                    earned_half_days=earned,
                    remaining_half_days=earned,
                    valid_from=valid_from,
                    valid_until=valid_until,
                ))
    credits.sort(key=lambda c: (c.staff_id, c.source_date, c.credit_key))

    # 4) 调休消费：只替换下周的行政班行，整天优先；同周多次值班逐笔消耗。
    #    错峰：valid_days 按人员偏移「轮转」后再顺序消费，使不同值班人的
    #    首选调休日错开，避免同批值班的人挤在同一天调休；轮转不减少可选
    #    格数，只要窗口内行政班格充足，仍能全部休完（保证不丢额度）。
    remaining_by_key = {c.credit_key: c.remaining_half_days for c in credits}
    consumed_by_key: dict[str, int] = {}
    for credit in credits:
        if remaining_by_key[credit.credit_key] <= 0:
            continue
        valid_days = [
            d for d in days if credit.valid_from <= d <= credit.valid_until
        ]
        # 偏移结合「值班日 + 人员」，同一天值班的人拿到不同偏移、不同值班日
        # 的人也尽量错开，避免假期密集值班后调休挤在同一周。
        offset = _stable_offset(f"{credit.source_date.isoformat()}|{credit.staff_id}", len(valid_days))
        if offset:
            valid_days = valid_days[offset:] + valid_days[:offset]
        while remaining_by_key[credit.credit_key] > 0:
            remaining = remaining_by_key[credit.credit_key]
            full_day = None
            if remaining >= 2:
                full_day = next(
                    (
                        d for d in valid_days
                        if all(
                            (credit.staff_id, d, s) in schedule_map
                            and schedule_map[(credit.staff_id, d, s)].slot_type == cfg.SLOT_TYPE_ADMIN
                            for s in SLOT_ORDER
                        )
                    ),
                    None,
                )
            if full_day is not None:
                target_slots = SLOT_ORDER
                take = 2
            else:
                pair = next(
                    (
                        (d, s) for d in valid_days for s in SLOT_ORDER
                        if (credit.staff_id, d, s) in schedule_map
                        and schedule_map[(credit.staff_id, d, s)].slot_type == cfg.SLOT_TYPE_ADMIN
                    ),
                    None,
                )
                if pair is None:
                    break
                full_day, _ = pair
                target_slots = (pair[1],)
                take = 1
            for slot in target_slots:
                key = (credit.staff_id, full_day, slot)
                row = schedule_map[key]
                schedule_map[key] = replace(
                    row, slot_type=cfg.SLOT_TYPE_COMP_LEAVE,
                    credit_key=credit.credit_key,
                )
            remaining_by_key[credit.credit_key] -= take
            consumed_by_key[credit.credit_key] = (
                consumed_by_key.get(credit.credit_key, 0) + take
            )

    final_credits = tuple(
        replace(c, remaining_half_days=remaining_by_key[c.credit_key]) for c in credits
    )

    # 4.5) 年假：排在调休消费之后，让调休优先占用行政班格；年假只替换剩余
    #      工作日行政班，不产生也不消耗调休。按人每年固定天数（默认 5 天），
    #      四舍五入月度配额，全年均匀分散；兼岗同一自然人同日只排一次。
    annual_seen: set[tuple[str, date]] = set()
    for dept_code in chosen_depts:
        dept_people = tuple(p for p in people if p.dept_code == dept_code)
        for year in sorted({d.year for d in days}):
            year_days = tuple(d for d in days if d.year == year)
            seen_annual_people: set[str] = set()
            for person in dept_people:
                pkey = person_key(person)
                if pkey in seen_annual_people:
                    continue
                seen_annual_people.add(pkey)
                main = primary_by_person[pkey]
                total_half = main.annual_leave_days * 2
                if total_half <= 0:
                    continue
                for month in range(1, 13):
                    need = (round(total_half * month / 12)
                            - round(total_half * (month - 1) / 12))
                    if need <= 0:
                        continue
                    # 错峰：该月工作日按人员偏移轮转，避免同一部门所有人
                    # 都挤在该月第一个工作日休年假；轮转不减少可选日。
                    month_days = [
                        d for d in year_days
                        if d.month == month and is_active(main, d)
                        and info_by_day[d][0] in (cfg.DAY_WORKDAY, cfg.DAY_MAKEUP)
                    ]
                    m_offset = _stable_offset(pkey + f"|{month}", len(month_days))
                    if m_offset:
                        month_days = month_days[m_offset:] + month_days[:m_offset]
                    for day in month_days:
                        if need <= 0:
                            break
                        day_type, _ = info_by_day[day]
                        if day_type not in (cfg.DAY_WORKDAY, cfg.DAY_MAKEUP):
                            continue
                        if (pkey, day) in annual_seen:
                            continue
                        for slot in admin_slots(day_type):
                            key = (main.staff_id, day, slot)
                            row = schedule_map.get(key)
                            if row is None or row.slot_type != cfg.SLOT_TYPE_ADMIN:
                                continue
                            schedule_map[key] = replace(row, slot_type=cfg.SLOT_TYPE_ANNUAL_LEAVE)
                            annual_seen.add((pkey, day))
                            need -= 1
                            break

    rows = tuple(
        schedule_map[key]
        for key in sorted(schedule_map, key=lambda k: (k[1], k[2], k[0]))
    )
    counts = {
        cfg.SLOT_TYPE_ADMIN: sum(1 for r in rows if r.slot_type == cfg.SLOT_TYPE_ADMIN),
        cfg.SLOT_TYPE_DUTY: sum(1 for r in rows if r.slot_type == cfg.SLOT_TYPE_DUTY),
        cfg.SLOT_TYPE_COMP_LEAVE: sum(
            1 for r in rows if r.slot_type == cfg.SLOT_TYPE_COMP_LEAVE
        ),
        cfg.SLOT_TYPE_ANNUAL_LEAVE: sum(
            1 for r in rows if r.slot_type == cfg.SLOT_TYPE_ANNUAL_LEAVE
        ),
    }
    stats = {
        "days": len(days),
        "staff": len(people),
        "schedule_rows": len(rows),
        "credit_rows": len(final_credits),
        "earned_half_days": sum(c.earned_half_days for c in final_credits),
        "consumed_half_days": sum(c.earned_half_days - c.remaining_half_days for c in final_credits),
        "annual_leave_half_days": counts[cfg.SLOT_TYPE_ANNUAL_LEAVE],
        "counts": counts,
        "warnings": tuple(warnings),
    }
    return {
        "schedule_rows": rows,
        "credit_rows": final_credits,
        "calendar_rows": build_calendar_rows(start, end, holidays, makeup_days),
        "stats": stats,
    }
