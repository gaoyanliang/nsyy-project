"""hospital_class（院内讲座）域路由。

旧路径：``POST /gyl/hosp_class/v1``，body 带 ``type`` 字段分发 12 种操作。
老实现的响应是手写 jsonify，字段组合因操作而异：
- 成功必有 ``code=20000`` 与 ``res``；``data`` / ``total`` 视操作而定；
- 失败为 ``{"code":50000,"res":"..."}``（**无 data 字段**）。

这与 full / compact 两套通用 schema 都不同，故本域用 LegacyJSONResponse
逐字段构造，保持前端契约完全一致。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ...core.db import db
from ...core.logging import get_logger
from ..legacy import CODE_FAIL, CODE_OK, LegacyJSONResponse, payload
from .service import HospitalClassError, hosp_class

logger = get_logger("gylapi.hospital_class")

router = APIRouter(tags=["hospital_class"])


def _response(result: dict[str, Any]) -> LegacyJSONResponse:
    """按老 jsonify 字段顺序构造成功响应：code, res, data, total。"""
    content: dict[str, Any] = {"code": CODE_OK, "res": result.get("res", "")}
    if "data" in result:
        content["data"] = result["data"]
    if "total" in result:
        content["total"] = result["total"]
    return LegacyJSONResponse(content)


@router.post("/hosp_class/v1")
def hosp_class_endpoint(request: Request) -> LegacyJSONResponse:
    json_data = payload(request)
    try:
        result = hosp_class(db, json_data)
        return _response(result)
    except HospitalClassError as exc:
        return LegacyJSONResponse({"code": CODE_FAIL, "res": exc.message})
    except Exception as exc:  # noqa: BLE001 - 对齐老路由的兜底：code=50000 + 异常文案
        logger.error("hosp_class_failed reason=%s", type(exc).__name__)
        return LegacyJSONResponse({"code": CODE_FAIL, "res": str(exc)})
