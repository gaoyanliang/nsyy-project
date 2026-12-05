"""交接班医生职称同步定时任务（独立进程）。

替代老系统 ``gylmodules/gylschedule_task.py`` 的 APScheduler job：

    gylmodule_scheduler.add_job(fetch_doctor_title, 'cron', hour='0,12,20', minute=15)

新入口由普通用户 crontab 拉起，每天 00:15 / 12:15 / 20:15 执行一次：

    python -m gylapi.api.shift_change.doctor_title_task

切流铁律：**启用本任务前必须先注释老系统里的 add_job**，否则新旧进程
会同时写 Redis 的 ``doctor_title:{工号}``，虽然幂等但会造成无谓的重复查询。

依赖：外部 HIS PG + Redis，均由 ``GYL_*`` 配置显式控制；未启用时明确失败退出码 1。
不依赖业务 MySQL，因此不需要 configure_database()。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    __package__ = "gylapi.api.shift_change"


from ...core.config import get_settings
from ...core.logging import configure_logging
from .server import fetch_doctor_title

logger = logging.getLogger(__name__)


def main() -> int:
    """执行一次医生职称同步；成功返回 0，失败返回 1。"""
    configure_logging()
    settings = get_settings()

    if not settings.his_pg_enabled:
        logger.error("doctor_title_sync_failed reason=HIS_PG_DISABLED")
        return 1
    if not settings.redis_enabled:
        logger.error("doctor_title_sync_failed reason=REDIS_DISABLED")
        return 1

    try:
        fetch_doctor_title()
    except Exception as exc:  # noqa: BLE001 - cron 顶层失败必须以非零码退出
        # 只记异常类名，避免把 HIS 返回的业务数据写进日志。
        logger.error("doctor_title_sync_failed reason=%s", type(exc).__name__)
        return 1

    logger.info("doctor_title_sync_ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
