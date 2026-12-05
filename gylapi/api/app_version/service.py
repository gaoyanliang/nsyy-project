"""app_version 域数据访问。

对应旧 ``gylmodules/app_version/app_version_router.py:query_app_version_from_db``。
修复点：SQL 参数化（旧实现用 f-string 拼接 type/detail，存在注入风险）。

遵循新架构同步 I/O 规范：`Database` / PyMySQL 是同步依赖，service 保持同步函数；
由 FastAPI 把同步路由放进线程池执行，不在 async 路由里直接查库。
"""

from __future__ import annotations

from typing import Any

from ...core.db import Database, DatabaseError
from ...core.logging import get_logger

logger = get_logger("gylapi.app_version")

# 旧实现 select * from nsyy_gyl.app_version；库名由连接池配置绑定，此处不写死库名前缀。
_QUERY = (
    "SELECT * FROM app_version WHERE type = %s AND detail = %s "
    "ORDER BY update_time DESC LIMIT 1"
)


def query_app_version(db: Database, type_: str, detail: str) -> dict[str, Any] | None:
    """同步查询；调用它的路由是 def，FastAPI 会在线程池中执行。"""
    try:
        return db.query_one(_QUERY, (type_, detail))
    except DatabaseError as exc:
        logger.error("app_version_query_failed reason=%s", type(exc).__name__)
        raise
