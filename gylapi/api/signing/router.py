"""签名服务 HTTP 路由：对齐原 192.168.3.45:8087 的路径与响应契约。

- ``/signer/opera_sign``：ts_gene / ts_vertify / ts_parse /
  sign_p1 / sign_vertify 五类操作。
- ``/yun_signer/opera_sign``：sign_push / sign_qrcode / get_signimg / get_userinfo。
- ``/hand_signer/opera_sign``：get_signurl / gene_qrcode / upload_face /
  upload_hand / confirm_sign / vertify_pdf。
- ``/signer/store_pdf``：保存签章 PDF。
- ``/receive`` / ``/receiver``：手写签章 PDF 回传与云签通用回调（老签名服务器同路径）。
- ``/receiver/yunsign/verifySignData``：云签回调验签。

响应契约与老服务完全一致：``{'code': ..., 'data'|'res': ...}``，HTTP 200。
路由层只做参数收集与异常到契约的转换，不含业务逻辑。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from ...api.legacy import payload
from ...core.logging import get_logger
from . import service
from .config import get_signing_config
from .errors import SigningError

logger = get_logger("gylapi.signing.router")

router = APIRouter()

# 老契约用特定业务码，HTTP 恒 200；异常统一转成 code=50000。
_CODE_FAIL = 50000


def _body(request: Request) -> dict[str, Any]:
    data = payload(request)
    return data if isinstance(data, dict) else {}


def _ok(code: int, info: Any) -> JSONResponse:
    return JSONResponse(status_code=200, content=service.piece_response(code, info))


def _fail(exc: Exception) -> JSONResponse:
    logger.error("signing_request_failed: %s", type(exc).__name__)
    reason = str(exc)
    if isinstance(exc, SigningError) and exc.code is not None:
        return _ok(exc.code, reason)
    return _ok(_CODE_FAIL, reason)


def _run(action, request: Request) -> JSONResponse:
    try:
        config = get_signing_config()
        return action(config, _body(request))
    except Exception as exc:  # noqa: BLE001 - 契约是 HTTP 200 + code
        return _fail(exc)


@router.post("/signer/opera_sign")
def signer_opera_sign(request: Request) -> JSONResponse:
    def action(config, data):
        op = data.get("type")
        if op == "ts_gene":
            result = service.ts_gene(config, str(data.get("sign_org", "")),
                                     str(data.get("need_ca", "false")))
            return _ok(20000, result)
        if op == "ts_vertify":
            return _ok(20000, service.ts_verify(config, data))
        if op == "ts_parse":
            return _ok(20000, service.ts_parse(config, data))
        if op == "sign_p1":
            return _ok(20000, service.sign_data(config, str(data.get("sign_org", ""))))
        if op == "sign_vertify":
            ok = service.verify_sign(
                config,
                ca_base64=data.get("ca_base64") or config.ca_base64,
                sign_org=str(data.get("sign_org", "")),
                sign_b64=str(data.get("sign_b64", "")),
            )
            return _ok(20000, ok) if ok else _ok(20003, "验签失败")
        raise SigningError(f"未知签名操作: {op}")

    return _run(action, request)


@router.post("/yun_signer/opera_sign")
def yun_signer_opera_sign(request: Request) -> Response:
    data = _body(request)
    op = data.get("type")

    # 二维码是图片响应，单独处理，不套 JSON 契约。
    if op == "sign_qrcode":
        try:
            config = get_signing_config()
            image = service.ysign_qrcode(
                config,
                biz_sn=str(data.get("bizSn", "")),
                msg=str(data.get("msg", "")),
                desc=str(data.get("desc", "")),
            )
            return Response(content=image, media_type="image/png")
        except Exception as exc:  # noqa: BLE001
            return _fail(exc)

    def action(config, data):
        if op == "sign_push":
            result = service.ysign_push(
                config,
                user_id=str(data.get("user_id", "")),
                biz_sn=str(data.get("bizSn", "")),
                msg=str(data.get("msg", "")),
                desc=str(data.get("desc", "")),
            )
            service.put_sign_org(
                str(data.get("bizSn", "")),
                service.build_sign_context(str(data.get("msg", "")), str(data.get("desc", ""))),
            )
            return _ok(20000, result)
        if op == "get_signimg":
            result = service.ysign_img(config, user_id=str(data.get("user_id", "")))
            return _ok(20000, result)
        if op == "get_userinfo":
            result = service.ysign_info(config, user_id=str(data.get("user_id", "")))
            return _ok(20000, result)
        raise SigningError(f"未知云签操作: {op}")

    return _run(action, request)


@router.post("/hand_signer/opera_sign")
def hand_signer_opera_sign(request: Request) -> Response:
    data = _body(request)
    op = data.get("type")

    if op == "gene_qrcode":
        try:
            config = get_signing_config()
            image = service.hand_sign(config, "gene_qrcode", data)
            if isinstance(image, (bytes, bytearray)):
                return Response(content=bytes(image), media_type="image/png")
            return _ok(20003, image)
        except Exception as exc:  # noqa: BLE001
            return _fail(exc)

    def action(config, data):
        if op == "get_signurl":
            return _ok(20000, service.hand_sign_gene_url(config, data))
        if op in ("upload_face", "upload_hand"):
            result = service.hand_sign(config, op, data)
            return _ok(20000, result) if result is True else _ok(20003, result)
        if op == "confirm_sign":
            return _ok(20000, service.hand_sign(config, op, data))
        if op == "vertify_pdf":
            result = service.hand_sign(config, op, data)
            return _ok(20000, result)
        raise SigningError(f"未知手写签名操作: {op}")

    return _run(action, request)


@router.post("/signer/store_pdf")
def signer_store_pdf(request: Request) -> JSONResponse:
    def action(config, data):
        service.store_pdf(config, pdf_b64=str(data.get("pdf", "")),
                          doc_no=str(data.get("document_no", "")))
        return JSONResponse(status_code=200, content={
            "ret_code": 1, "ret_msg": "success",
        })

    return _run(action, request)


def _callback_response(config, data: dict[str, Any]) -> JSONResponse:
    """云医签统一回调：按负载形态分流 PDF 落盘与验签。"""
    if "pdf" in data:
        service.store_pdf(config, pdf_b64=str(data.get("pdf", "")),
                          doc_no=str(data.get("document_no", "")))
        # 老契约固定返回成功，这里保持字段一致。
        return JSONResponse(status_code=200, content={
            "ret_code": 1, "ret_msg": "success",
        })
    if not any(key in data for key in ("cert", "signValue", "bizSn")):
        raise SigningError("回调数据缺少 pdf 或签名数据")
    service.verify_sign_callback(config, data)
    return JSONResponse(status_code=200, content="OK, Received")


@router.post("/receive")
def receive(request: Request) -> JSONResponse:
    """云医签唯一回调地址（原 /receive）。

    同时兼容 PDF 回传与 ``cert``/``signValue`` 验签负载；老签名服务器只有
    ``CONFIG['seal']['return_url']`` 这一个显式回调地址。
    """
    return _run(_callback_response, request)


@router.post("/receiver")
def receiver(request: Request) -> JSONResponse:
    """保留老路径别名，负载处理与 /receive 完全一致。"""
    return _run(_callback_response, request)


@router.post("/receiver/yunsign/verifySignData")
def receiver_verify_sign_data(request: Request) -> JSONResponse:
    def action(config, data):
        service.verify_sign_callback(config, data)
        return JSONResponse(status_code=200, content="OK, Received")

    return _run(action, request)
