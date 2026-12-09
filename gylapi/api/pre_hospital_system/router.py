"""pre_hospital_system（院前急救）域路由。

旧路径 ``/gyl/phs/*``，9 个路径 / 15 个 method 组合。
老实现统一经 ``@api_response`` 包装，契约为：
- 成功 ``{"code":20000,"data":...}``（无 res，None 转 {}）
- 失败 ``{"code":50000,"res":"..."}``（无 data，HTTP 200）

对应公共层 ``schema=compact``，但缺参文案保留老 ``validate_params`` 的
``Missing parameter: 'Missing params: ...'`` 形态（KeyError 的 str 自带引号）。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ...core.db import db
from ...core.logging import get_logger
from ..legacy import SCHEMA_COMPACT, fail, ok, payload
from . import service

logger = get_logger("gylapi.pre_hospital_system.router")

router = APIRouter(tags=["pre_hospital_system"])


def _respond(action: Callable[[], Any]) -> JSONResponse:
    """按老 api_response 的异常分支生成 compact 契约响应。"""
    try:
        result = action()
        return ok(result, schema=SCHEMA_COMPACT)
    except json.JSONDecodeError:
        return fail("Invalid JSON format", schema=SCHEMA_COMPACT)
    except KeyError as exc:
        # 老实现：except KeyError -> f"Missing parameter: {e}"；KeyError.__str__
        # 会带引号，故这里用 f-string 插值而非 exc.args[0]，逐字保真。
        return fail(f"Missing parameter: {exc}", schema=SCHEMA_COMPACT)
    except Exception as exc:  # noqa: BLE001 - 对齐老路由兜底：code=50000 + 异常文案
        logger.error("phs_request_failed reason=%s", type(exc).__name__)
        return fail(str(exc), schema=SCHEMA_COMPACT)


def _require(data: dict[str, Any], *names: str) -> None:
    service._require(data, *names)


@router.api_route("/phs/register", methods=["POST"])
def patient_register(request: Request) -> JSONResponse:
    data = payload(request)
    return _respond(lambda: service.patient_registration(db, data))


@router.api_route("/phs/delete_register", methods=["POST"])
def delete_register(request: Request) -> JSONResponse:
    data = payload(request)
    return _respond(lambda: service.delete_patient_registration(db, data.get("register_id")))


@router.api_route("/phs/update_patient_info", methods=["POST"])
def update_patient_info(request: Request) -> JSONResponse:
    data = payload(request)

    def action() -> None:
        _require(data, "register_id")
        register_id = data.pop("register_id")
        service.update_patient_info(db, data, register_id)

    return _respond(action)


@router.api_route("/phs/query_patient_info", methods=["POST", "GET"])
def query_patient_info(request: Request) -> JSONResponse:
    data = payload(request)
    return _respond(lambda: service.query_patient_info(db, data.get("register_id"), data.get("record_id")))


@router.api_route("/phs/query_patient_list", methods=["POST", "GET"])
def query_patient_list(request: Request) -> JSONResponse:
    data = payload(request)

    def action() -> dict[str, Any]:
        _require(data, "start_date", "end_date")
        return service.query_patient_list(
            db,
            data.get("key"),
            data.get("start_date"),
            data.get("end_date"),
            data.get("page_number"),
            data.get("page_size"),
        )

    return _respond(action)


@router.api_route("/phs/query_record_list", methods=["POST", "GET"])
def query_record_list(request: Request) -> JSONResponse:
    return _respond(lambda: service.query_record_list(db))


@router.api_route("/phs/query_patient_record_list", methods=["POST", "GET"])
def query_patient_record_list(request: Request) -> JSONResponse:
    data = payload(request)
    return _respond(lambda: service.query_patient_record_list(db, data.get("register_id")))


@router.api_route("/phs/create_patient_record", methods=["POST", "GET"])
def create_patient_record(request: Request) -> JSONResponse:
    data = payload(request)

    def action() -> None:
        _require(data, "register_id", "record_id")
        service.create_patient_record(
            db,
            data.get("register_id"),
            data.get("record_id"),
            data.get("record_data") or [],
        )

    return _respond(action)


@router.api_route("/phs/car_no_list", methods=["POST", "GET"])
def car_no_list(request: Request) -> JSONResponse:
    return _respond(service.car_no_list)
