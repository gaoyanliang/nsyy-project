"""历史排班回填（2025-01-01 ~ 2027-01-03）：按名单入职日期与规则生成可追溯数据。

区间末日取 2027-01-03，使 2026 年最后一周（12/28~1/3）完整；元旦按节假日、
1/2-1/3 按自然周末处理。默认只演练不落库；必须显式 ``--write``（或 API
``confirm=true``）才写库。写入按「日期区间」重建：先删区间内 generated
排班/调休/例外日历再插入，天然幂等；人工维护行（source=manual）不会被覆盖。

用法：
    python -m gylapi.api.rehab.schedule.backfill --dry-run
    python -m gylapi.api.rehab.schedule.backfill --write --start 2025-01-01 --end 2027-01-03
"""

from __future__ import annotations

import sys
from typing import Any, Iterable

from . import calendar_data
from .. import config as cfg
from .service import RehabError, generate_schedule, parse_date, staff_from_dict
from .store import RehabStore


def run_backfill(
    store: RehabStore,
    start: Any,
    end: Any,
    *,
    dept_codes: Iterable[str] | None = None,
    dry_run: bool = True,
    operator: str = cfg.DEFAULT_OPERATOR,
) -> dict[str, Any]:
    """生成并（可选）落库历史排班；dry_run=True 时不产生任何写操作。"""
    start_date = parse_date(start, "start_date")
    end_date = parse_date(end, "end_date")
    if start_date > end_date:
        raise RehabError("start_date 不能晚于 end_date")

    staff_rows = store.list_staff()
    people = tuple(staff_from_dict(row) for row in staff_rows)
    if not people:
        raise RehabError("人员名单为空，请先导入康复科工作人员名单")

    years = tuple(range(start_date.year, end_date.year + 1))
    result = generate_schedule(
        people,
        start_date,
        end_date,
        calendar_data.holiday_map(years),
        calendar_data.makeup_set(years),
        dept_codes=dept_codes,
    )
    response: dict[str, Any] = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "dry_run": dry_run,
        "stats": result["stats"],
    }
    if dry_run:
        return response

    counts = store.replace_range(
        start_date,
        end_date,
        result["schedule_rows"],
        result["credit_rows"],
        result["calendar_rows"],
        operator=operator,
    )
    response["persisted"] = counts
    return response


if __name__ == "__main__":
    import argparse

    from ...core.db import configure_database, db as global_db, shutdown_database
    from ...core.logging import configure_logging

    parser = argparse.ArgumentParser(description="康复排班历史数据回填")
    parser.add_argument("--start", default="2025-01-01")
    parser.add_argument("--end", default="2027-01-03")
    parser.add_argument("--dept", action="append", dest="depts", choices=cfg.DEPT_CODES)
    parser.add_argument(
        "--write", action="store_true", help="实际写库；不传时只演练不写入"
    )
    args = parser.parse_args()

    configure_logging()
    configure_database()
    try:
        summary = run_backfill(
            RehabStore(global_db),
            args.start,
            args.end,
            dept_codes=args.depts,
            dry_run=not args.write,
        )
        print(f"backfill_ok={summary['stats']['schedule_rows']} dry_run={summary['dry_run']}")
    except Exception as exc:  # noqa: BLE001 - CLI 顶层失败必须以非零码退出
        print(f"backfill_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        shutdown_database()
