"""康复医嘱抓取 cron 入口（Phase 1，R1）。

运行方式（项目根执行，包上下文）：
    python -m gylapi.api.rehab.record.sync_job

数据源默认从 HIS PG 读康复医嘱（SQL 联调时按实际表/字段调整 FIELD_MAP 与本 SQL）；
也支持从本地 CSV/xlsx 历史数据导入（供历史回填）。HIS 全程只读，凭据走 GYL_HIS_PG_*。
游标只在整批成功后推进；失败不推进，下次重叠窗口重抓。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

from ....common import call_new_his_pg
from ....core.db import configure_database, db, shutdown_database
from ....core.logging import configure_logging, get_logger
from .. import config as rehab_cfg
from .service import sync_orders
from .store import ClinicalStore

logger = get_logger("gylapi.rehab.clinical.sync")

SYNC_KEY = "rehab_order_update_time"
DEFAULT_OPERATOR = rehab_cfg.DEFAULT_OPERATOR

# HIS 康复医嘱抓取 SQL（联调基线：从医嘱表取康复类项目，字段别名对齐 FIELD_MAP 英文键）。
# 实际表名/字段需现场确认；此处给出结构范式，避免硬编码中文列名。
HIS_ORDER_SQL = """
SELECT * FROM (
    SELECT
        zb.bingrenzyid                                        AS bingrenzyid,      -- 病人住院id
        zb.zhuyuanhao                                         AS zhuyuanhao,       -- 住院号
        zb.zhuyuancs                                          AS zhuyuancs,        -- 住院次数
        zb.xingming                                           AS xingming,         -- 姓名
        yz.yizhuid                                            AS yizhuid,          -- 医嘱项目id
        yz.yizhumc                                            AS yizhumc,          -- 医嘱名称
        yz.pincil                                             AS pincl,            -- 频次（字段名联调）
        yz.yizhubz                                            AS yizhubz,          -- 医嘱标志 长/临
        to_char(yz.kaishisj, 'yyyy-mm-dd hh24:mi:ss')        AS kaishisj,
        to_char(yz.jieshusj, 'yyyy-mm-dd hh24:mi:ss')        AS jieshusj,
        yz.yizhuzt                                            AS yizhuzt,          -- 医嘱状态
        zb.dangqianks                                         AS bingrenksmc       -- 科室（字段名联调）
    FROM df_lc_zhuyuan.yz_bingrenyz yz
    JOIN df_jj_zhuyuan.zy_bingrenxx zb ON zb.bingrenzyid = yz.bingrenzyid
    WHERE yz.yizhumc LIKE '%康复%' OR yz.yizhumc LIKE '%吞咽%'
       OR yz.yizhumc LIKE '%言语%' OR yz.yizhumc LIKE '%认知%'
) t
-- 增量游标：联调时放开 WHERE update_time > '<cursor>'，带 5 分钟重叠窗口
-- WHERE t.gengxinsj >= now() - interval '5 minutes'
LIMIT 5000
"""


def _read_local_csv(path: str) -> list[dict[str, Any]]:
    """从本地 CSV 读历史医嘱行（表头即中文列名），供历史回填。"""
    import csv

    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"医嘱 CSV 不存在: {path}")
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def run_sync(rows: Iterable[Mapping[str, Any]], *, operator: str = DEFAULT_OPERATOR) -> dict[str, int]:
    """统一同步入口：统计 → 入库 → 整批成功后推进游标。"""
    store = ClinicalStore(db)
    stats = sync_orders(store, rows, operator=operator, sync_key=SYNC_KEY)
    logger.info(
        "rehab_order_sync_done rows=%s orders_new=%s plans_new=%s",
        stats.get("rows"), stats.get("orders_new"), stats.get("plans_new"),
    )
    return stats


def main(mode: str = "his", source: str = "") -> dict[str, int]:
    """cron 主入口。mode=his 走 PG，mode=csv 走本地文件。"""
    configure_logging()
    configure_database()
    try:
        if mode == "csv":
            if not source:
                raise ValueError("mode=csv 需提供 CSV 路径")
            rows = _read_local_csv(source)
            logger.info("rehab_order_sync_from_csv path=%s rows=%s", source, len(rows))
            return run_sync(rows)
        rows = call_new_his_pg(HIS_ORDER_SQL)
        if not rows:
            logger.info("rehab_order_sync_no_data")
            return {"rows": 0}
        return run_sync(rows)
    finally:
        shutdown_database()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "his"
    source = sys.argv[2] if len(sys.argv) > 2 else ""
    main(mode=mode, source=source)
