"""app_version 域路由。

旧路径：``/app_version/query_app_version/<type>/<detail>``（GET + POST）。
新服务保留同一路径别名，响应契约与旧系统一致。

路由采用同步 ``def``：底层 Database / PyMySQL 是同步依赖，FastAPI 会把整个路由
放进线程池执行，不阻塞事件循环。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from ...core.db import db
from ..legacy import LegacyBizError, ok
from .service import query_app_version

router = APIRouter(tags=["app_version"])


@router.api_route(
    "/app_version/query_app_version/{type_}/{detail}",
    methods=["GET", "POST"],
)
def query_app_version_endpoint(type_: str, detail: str, request: Request):
    try:
        version_info = query_app_version(db, type_, detail)
    except Exception as exc:  # noqa: BLE001 - 统一转旧契约失败响应
        raise LegacyBizError("app 版本信息查询失败：" + str(exc)) from exc
    return ok(version_info, res="app 版本信息查询成功")
