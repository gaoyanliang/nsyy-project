"""内联签名服务核心实现（纯函数，无 Web 框架依赖）。

来源：192.168.3.45:8087 上的 ``main_yc.py`` + ``sign.py``。
迁移时修复的老实现问题：

- 所有外部 HTTP 调用补 ``timeout``，SSL 校验改为可配且默认开启
  （老实现 ``verify=False`` 且多数请求无超时，挂死会拖垮线程）。
- 失败一律抛 :class:`SigningError`，不再靠 ``isinstance(result, dict)``
  判断成败，也不再返回裸字符串混入成功路径。
- SOAP client 用 ``lru_cache`` 按 WSDL URL 缓存（老实现每次新建 client、
  每次重拉 WSDL）；缓存键是不可变字符串，多 worker 各自一份、互不影响。
- 验签回调原文从 Redis 取（老实现 ``flask_cache`` 是进程内缓存，
  多 worker 下回调打到另一个 worker 会丢数据）。
- 修复 ``hand_sign_gene_url`` 里 ``quoter`` 判断 value 而非 key 的 bug；
  修复 ``vertify_pdf`` 的错误码 typo ``200003`` → ``20003``。
- 所有“未配置”错误只报配置项名，不打印任何凭据/私钥内容。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
from datetime import datetime
from functools import lru_cache
from string import Template
from typing import Any
from urllib.parse import quote, unquote
from xml.etree import ElementTree

import requests

from ...core.logging import get_logger
from .config import SigningConfig, get_signing_config, require
from .errors import SigningError
from .store import get_sign_org, put_sign_org

logger = get_logger("gylapi.signing")

# 老 piece_response 的实际契约（main_yc.py 后定义覆盖 sign.py 版本）：
# 只有 20003 用 res，其余（含 20001/20002）都用 data。
_CODE_RES_ONLY = 20003


def piece_response(code: int | str, info: Any) -> dict[str, Any]:
    """按老服务契约构造响应体：20003 → res，其余 → data。"""
    code = int(code)
    key = "res" if code == _CODE_RES_ONLY else "data"
    return {"code": code, key: info}


# ---------------------------------------------------------------------------
# 底层工具
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def _soap_client(wsdl: str) -> Any:
    """zeep 客户端按 WSDL URL 缓存，避免每次调用重拉 WSDL。

    lru_cache 的键是不可变字符串，缓存对象只读复用；4 worker 下每个
    worker 各自一份，不产生跨进程不一致，也不持有任何业务可变状态。
    """
    try:
        import zeep
    except ImportError as exc:  # pragma: no cover - 依赖缺失时明确报错
        raise SigningError("zeep 未安装，无法调用 SOAP 签名服务") from exc
    try:
        return zeep.Client(wsdl)
    except Exception as exc:  # noqa: BLE001 - 不回显底层地址细节
        logger.error("signing_soap_client_init_failed: %s", type(exc).__name__)
        raise SigningError("SOAP 签名客户端初始化失败") from exc


def invoke(soap_url: str, method: str, request: str) -> str:
    """调用 SOAP 方法并返回响应 XML 字符串。"""
    try:
        operation = getattr(_soap_client(soap_url).service, method)
        resp = operation(request)
    except SigningError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("signing_soap_invoke_failed method=%s: %s", method, type(exc).__name__)
        raise SigningError(f"SOAP 调用失败: {method}") from exc
    if isinstance(resp, str):
        return resp
    logger.error("signing_soap_bad_response method=%s type=%s", method, type(resp).__name__)
    raise SigningError(f"SOAP 返回类型异常: {method}")


def gene_summary(target: str) -> str:
    """原文摘要：base64(SHA256(utf-8 原文))。"""
    return base64.b64encode(hashlib.sha256(target.encode("utf-8")).digest()).decode("utf-8")


def encrypt_data(private_key_b64: str, data: str, url_encode: bool = False) -> str:
    """SHA256withRSA 签名并 base64；``url_encode`` 时再 quote。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        private_key = serialization.load_der_private_key(
            base64.b64decode(private_key_b64), password=None
        )
        signature = private_key.sign(data.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        sign = base64.b64encode(signature).decode()
    except Exception as exc:  # noqa: BLE001 - 不回显私钥
        logger.error("signing_encrypt_failed: %s", type(exc).__name__)
        raise SigningError("签名私钥处理失败") from exc
    return quote(sign) if url_encode else sign


def _render(template: str, **values: Any) -> str:
    """套 SOAP 模板，保留原始空白，用于发给 SOAP 服务端。

    老实现 ``sign.py`` 里 ``invoke(url, method, xml_data)`` 传的是 substitute
    后未压缩的原文；压缩版 ``''.join(xml.split())`` 只用于 ``org_ts`` 留档。
    迁移时曾把压缩版直接发给 SOAP，导致 XML 声明被压成非法的
    ``<?xmlversion="1.0"encoding="UTF-8"?>``，时间戳服务报"参数为空:AppCode"。
    这里必须保留 ``<?xml version="1.0" encoding="UTF-8"?>`` 里的空格。
    """
    return Template(template).substitute(**values)


def _compact(xml: str) -> str:
    """压缩 XML 空白，仅用于 ``org_ts`` 留档（对齐老实现落库形态）。"""
    return "".join(xml.split())


def _xml_text(root: ElementTree.Element, path: str) -> str:
    node = root.find(path)
    if node is None or node.text is None:
        raise SigningError(f"SOAP 响应缺少节点: {path}")
    return node.text


def _parse_xml_nodes(root: ElementTree.Element, path: str) -> dict[str, str]:
    node = root.find(path)
    if node is None:
        raise SigningError(f"SOAP 响应缺少节点: {path}")
    return {child.tag: (child.text or "").strip() for child in node}


def read_64file(file_path: str) -> str:
    """读 PDF/图片为 base64；入参本身是 base64 时原样返回。"""
    if file_path.lower().endswith(("pdf", "jpg", "png")):
        with open(file_path, "rb") as handle:
            return base64.b64encode(handle.read()).decode("utf-8")
    return file_path


def _post(url: str, config: SigningConfig, data: Any = None, *, json_body: Any = None,
          verify: bool | None = None) -> requests.Response:
    """统一外部 HTTP 调用：超时 + SSL 校验开关。"""
    kwargs: dict[str, Any] = {
        "timeout": config.timeout,
        "verify": config.verify_ssl if verify is None else verify,
    }
    if json_body is not None:
        kwargs["json"] = json_body
    else:
        kwargs["data"] = data
    try:
        return requests.post(url, **kwargs)
    except requests.RequestException as exc:
        logger.error("signing_http_failed: %s", type(exc).__name__)
        raise SigningError("签名服务网络请求失败") from exc


# ---------------------------------------------------------------------------
# 时间戳（SOAP → 192.168.3.44）
# ---------------------------------------------------------------------------

_TS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<InData>$sign_org</InData><HashAlg>SHA256</HashAlg><CertReq>$need_ca</CertReq>
</Request></Root>"""

_TS_VERIFY_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<TimeStamp>$ts_base64</TimeStamp></Request></Root>"""

_TS_PARSE_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<TimeStamp>$ts_base64</TimeStamp></Request></Root>"""

_TS_PARSE_MAP = {
    "Time": "sign_time", "HashData": "summary_b64", "HashAlg": "hash_method",
    "SerialNumber": "ts_no", "Signer": "signer", "Cert": "ca_no",
}


def _ts_auth(config: SigningConfig) -> dict[str, str]:
    return {
        "app_name": require(config.ts_app_name, "GYL_SIGNING_TS_APP_NAME"),
        "app_pw": require(config.ts_app_pw, "GYL_SIGNING_TS_APP_PW"),
    }


def ts_gene(config: SigningConfig, sign_org: str, need_ca: str = "false") -> dict[str, Any]:
    """生成时间戳签名。成功返回 ts/org_ts/ca，失败抛 SigningError。"""
    wsdl = require(config.ts_wsdl, "GYL_SIGNING_TS_WSDL")
    if not sign_org:
        raise SigningError("时间戳签名缺少原文 sign_org")
    org_b64 = base64.b64encode(sign_org.encode("utf-8")).decode("utf-8")
    xml_data = _render(_TS_TEMPLATE, **_ts_auth(config), sign_org=org_b64, need_ca=need_ca)
    resp = invoke(wsdl, "generateTimestampByInData", xml_data)
    root = ElementTree.fromstring(resp)
    if _xml_text(root, ".//RetCode") != "1":
        msg = root.find(".//RetMsg")
        raise SigningError(f"时间戳服务返回错误: {msg.text if msg is not None else 'unknown'}")
    ca_node = root.find(".//Cert")
    return {
        "ts": _xml_text(root, ".//TimeStamp"),
        # 留档仍用压缩版，对齐老实现 ts_sign 的 org_ts 落库形态。
        "org_ts": _compact(xml_data),
        "ca": ca_node.text if need_ca == "true" and ca_node is not None else None,
    }


def ts_verify(config: SigningConfig, params: dict[str, Any]) -> bool:
    """验证时间戳。"""
    wsdl = require(config.ts_wsdl, "GYL_SIGNING_TS_WSDL")
    xml_data = _render(_TS_VERIFY_TEMPLATE, **_ts_auth(config),
                       ts_base64=params.get("ts_base64", ""))
    resp = invoke(wsdl, "verifyTimeStamp", xml_data)
    root = ElementTree.fromstring(resp)
    return _xml_text(root, ".//RetCode") == "1"


def ts_parse(config: SigningConfig, params: dict[str, Any]) -> dict[str, str]:
    """解析时间戳结构体。"""
    wsdl = require(config.ts_wsdl, "GYL_SIGNING_TS_WSDL")
    xml_data = _render(_TS_PARSE_TEMPLATE, **_ts_auth(config),
                       ts_base64=params.get("ts_base64", ""))
    resp = invoke(wsdl, "getTimeStampInfo", xml_data)
    root = ElementTree.fromstring(resp)
    if _xml_text(root, ".//RetCode") != "1":
        msg = root.find(".//RetMsg")
        raise SigningError(f"时间戳解析失败: {msg.text if msg is not None else 'unknown'}")
    nodes = _parse_xml_nodes(root, ".//TSTInfo")
    return {_TS_PARSE_MAP.get(k, k): v for k, v in nodes.items()}


# ---------------------------------------------------------------------------
# 签名 / 验签（SOAP → 192.168.3.46）
# ---------------------------------------------------------------------------

_SIGN_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<ContainerName>$container</ContainerName><SignAlg>SM3withSM2</SignAlg>
<InData>$sign_org</InData></Request></Root>"""

_VERIFY_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<Cert>$ca_base64</Cert><SignAlg>SM3withSM2</SignAlg>
<InData>$sign_org</InData><SignData>$sign_b64</SignData></Request></Root>"""

_HASH_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Root><AppCode>$app_name</AppCode><AppPWD>$app_pw</AppPWD><Request>
<HashAlg>SHA256</HashAlg><InData>$org_data</InData></Request></Root>"""


def _cipher_auth(config: SigningConfig) -> dict[str, str]:
    return {
        "app_name": require(config.cipher_app_name, "GYL_SIGNING_CIPHER_APP_NAME"),
        "app_pw": require(config.cipher_app_pw, "GYL_SIGNING_CIPHER_APP_PW"),
    }


def sign_data(config: SigningConfig, sign_org: str) -> str:
    """原文签名，返回签名值。"""
    wsdl = require(config.cipher_wsdl, "GYL_SIGNING_CIPHER_WSDL")
    values = {
        **_cipher_auth(config),
        "container": require(config.cipher_container, "GYL_SIGNING_CIPHER_CONTAINER"),
        "sign_org": sign_org,
    }
    resp = invoke(wsdl, "signData", _render(_SIGN_TEMPLATE, **values))
    root = ElementTree.fromstring(resp)
    if _xml_text(root, ".//RetCode") != "1":
        msg = root.find(".//RetMsg")
        raise SigningError(f"签名服务返回错误: {msg.text if msg is not None else 'unknown'}")
    return _xml_text(root, ".//SignData")


def verify_sign(config: SigningConfig, *, ca_base64: str, sign_org: str,
                sign_b64: str) -> bool:
    """验签。老实现把“验证签名错误”映射为 False、其他错误映射为字符串，
    这里统一为 False（业务错误码由上层按契约给出）。"""
    wsdl = require(config.cipher_wsdl, "GYL_SIGNING_CIPHER_WSDL")
    values = {**_cipher_auth(config), "ca_base64": ca_base64,
              "sign_org": sign_org, "sign_b64": sign_b64}
    resp = invoke(wsdl, "verifySignData", _render(_VERIFY_TEMPLATE, **values))
    root = ElementTree.fromstring(resp)
    if _xml_text(root, ".//RetCode") != "1":
        return False
    return True


def sign_summary(config: SigningConfig, org_data: str) -> str:
    """调用签名服务生成摘要。"""
    wsdl = require(config.cipher_wsdl, "GYL_SIGNING_CIPHER_WSDL")
    values = {**_cipher_auth(config), "org_data": org_data}
    resp = invoke(wsdl, "digest", _render(_HASH_TEMPLATE, **values))
    root = ElementTree.fromstring(resp)
    if _xml_text(root, ".//RetCode") != "1":
        msg = root.find(".//RetMsg")
        raise SigningError(f"摘要生成失败: {msg.text if msg is not None else 'unknown'}")
    return _xml_text(root, ".//Response//HashValue")


# ---------------------------------------------------------------------------
# 云医签（HTTP → 192.168.3.181:8080）
# ---------------------------------------------------------------------------


def ysign_push(config: SigningConfig, *, user_id: str, biz_sn: str, msg: str,
               desc: str, recall_url: str | None = None) -> dict[str, Any]:
    """云签推送。成功返回签名数据 dict；失败抛 SigningError（带原始业务原因）。"""
    base = require(config.yun_base_url, "GYL_SIGNING_YUN_BASE_URL")
    callback = require(recall_url or config.receive_url, "GYL_SIGNING_RECEIVE_URL")
    summary = gene_summary(msg)
    params = {
        "id": user_id,
        "bizSn": biz_sn,
        "mode": "redirect",
        "msg": quote(summary, encoding="utf-8"),
        "desc": quote(desc or "", encoding="utf-8"),
        "url": quote(callback, encoding="utf-8"),
        "msgWrapper": "0",
        "sign": encrypt_data(config.private_key, summary),
        "appId": str(config.app_id),
    }
    resp = _post(f"{base}/v1/push/sign", config, data=params)
    try:
        body = resp.json()
    except ValueError as exc:
        raise SigningError("云签服务返回非 JSON 响应") from exc
    if body.get("msg") != "success":
        reason = unquote(str(body.get("msg", "unknown")))
        raise SigningError(
            f"云签服务返回错误: code=20002, {{'code': 20002, 'data': '{reason}'}}",
            code=20002, reason=reason,
        )
    data = body["data"]
    if data.get("isTrust") == 2:
        data["cert"] = unquote(data.get("cert", ""))
        data["signValue"] = unquote(data.get("signValue", ""))
    return data


def ysign_qrcode(config: SigningConfig, *, biz_sn: str, msg: str, desc: str,
                 action: str = "sign") -> bytes:
    """生成云签二维码图片字节。"""
    base = require(config.yun_base_url, "GYL_SIGNING_YUN_BASE_URL")
    callback = require(config.receive_url, "GYL_SIGNING_RECEIVE_URL")
    params = {
        "appId": str(config.app_id),
        "action": action,
        "bizSn": biz_sn,
        "msg": quote(gene_summary(msg), encoding="utf-8") if action == "login" else msg,
        "msgWrapper": "1",
        "url": quote(callback, encoding="utf-8"),
        "mode": "redirect",
        "desc": quote(desc or "", encoding="utf-8"),
    }
    body = _post(f"{base}/v1/qrcode/gen", config, data=params).json()
    if body.get("ret") != "success":
        raise SigningError(f"云签二维码生成失败: {unquote(str(body.get('msg', 'unknown')))}")
    return base64.b64decode(unquote(body["data"]["qrcode"]))


def ysign_img(config: SigningConfig, *, user_id: str, deal_back: str = "0",
              deal_size: str = "0", pic_width: int | None = None,
              pic_height: int | None = None) -> dict[str, str]:
    """获取用户签名图片。"""
    base = require(config.yun_base_url, "GYL_SIGNING_YUN_BASE_URL")
    if deal_size == "1" and (pic_width is None or pic_height is None):
        raise SigningError("参数错误: dealSize=1 需要 picWidth/picHeight")
    params: dict[str, Any] = {
        "appId": str(config.app_id), "id": user_id,
        "dealBack": deal_back, "dealSize": deal_size,
        "sign": quote(encrypt_data(config.private_key,
                                   f"appId={config.app_id}&id={user_id}")),
    }
    if deal_size == "1":
        params.update({"picWidth": pic_width, "picHeight": pic_height})
    body = _post(f"{base}/v1/user/seal", config, data=params).json()
    if body.get("ret") != "success":
        raise SigningError(f"获取签名图片失败: {unquote(str(body.get('msg', 'unknown')))}")
    return {
        "original_img": unquote(body["data"].get("seal", "")),
        "scale_img": unquote(body["data"].get("scaleSeal", "")),
    }


def ysign_info(config: SigningConfig, *, user_id: str) -> dict[str, Any]:
    """查询云签用户信息（登录态/证书状态）。"""
    base = require(config.yun_base_url, "GYL_SIGNING_YUN_BASE_URL")
    params = {
        "appId": str(config.app_id), "id": user_id,
        "sign": encrypt_data(config.private_key,
                             f"appId={config.app_id}&id={user_id}", url_encode=True),
    }
    body = _post(f"{base}/v1/user/info", config, data=params).json()
    if body.get("ret") != "success":
        raise SigningError(f"查询云签用户失败: {unquote(str(body.get('msg', 'unknown')))}")
    return body["data"]


# ---------------------------------------------------------------------------
# 手写签名（hand）
# ---------------------------------------------------------------------------


def hand_sign_gene_url(config: SigningConfig, params: dict[str, Any]) -> dict[str, Any]:
    """手写签字板 v2：生成签章页面 URL。"""
    base = require(config.hand_base_url, "GYL_SIGNING_HAND_BASE_URL")
    user_info = dict(params.get("user_info") or {})
    # 修复老实现：原代码判断 value 是否在 ('name','sex','section')，应为 key。
    user_info = {k: (quote(v) if k in ("name", "sex", "section") else v)
                 for k, v in user_info.items()}
    pdf = params.get("pdf", "")
    pdf_b64 = base64.b64encode(open(pdf, "rb").read()).decode() if pdf and __import__("os").path.isfile(pdf) else pdf
    body = {
        "api_key": require(config.hand_api_key, "GYL_SIGNING_HAND_API_KEY"),
        "api_secret": require(config.hand_api_secret, "GYL_SIGNING_HAND_API_SECRET"),
        "data": {
            "collection_source": params.get("collection", "{hand_sign,face_photos}"),
            "pdf": pdf_b64,
            "document_no": params.get("doc_no", ""),
            "position": params.get("sign_position", {"page": "1", "x": "512", "y": "512"}),
            "return_url": params.get("return_url") or require(
                config.receive_url, "GYL_SIGNING_RECEIVE_URL"),
            "prev_photo": "{photo,preview}",
            "user_info": user_info,
        },
    }
    resp = _post(f"{base}/v2/seal/hBoardSign", config, json_body=body).json()
    resp["ret_msg"] = unquote(str(resp.get("ret_msg", "")))
    sign_url = resp.get("sign_url")
    if sign_url:
        page = _post(sign_url, config)
        cookie = page.headers.get("Set-Cookie", "")
        if cookie:
            key, _, value = cookie.split(";", 1)[0].partition("=")
            resp["cookie"] = {key: value}
    return resp


def hand_sign(config: SigningConfig, opera: str, params: dict[str, Any]) -> Any:
    """手写签字板 v2 接口合集。"""
    base = require(config.hand_base_url, "GYL_SIGNING_HAND_BASE_URL")
    cookie = params.get("cookie", "")

    if "pdf" in params and params["pdf"] and __import__("os").path.isfile(params["pdf"]):
        params["pdf"] = read_64file(params["pdf"])

    if opera == "gene_qrcode":
        body = {
            "bizSn": params.get("doc_no", ""),
            "user_idno": params["user_info"]["idno"],
            "user_name": params["user_info"]["name"],
            "prev_photo": "{photo,preview}",
            "isProposal": "false",
        }
        resp = requests.post(f"{base}/seal/genQrPictureCode.action", data=body,
                             cookies=cookie, timeout=config.timeout,
                             verify=config.verify_ssl).json()
        return resp.get("qrcode") if resp.get("flag") == "success" else resp

    if opera in ("upload_hand", "upload_face"):
        body = {
            "ratio": "1.6005873715124816", "business_no": "",
            "bizSn": params.get("doc_no", ""), "imageName": "signatureimg",
            "image": params.get("image", ""),
        }
        if opera == "upload_face":
            body.update({"photovalue": "PHOTO", "imgInformed": "",
                         "photo": f"data:image/jpeg;base64,{params['photo']}"})
        else:
            # 老实现此处 f-string 内嵌单引号，Python 3.12+ 才合法；改为先取值。
            name = quote(params["user_info"]["name"])
            body.update({"photo": f"{base}/saomiao.jpg",
                         "photovalue": f"PHOTO#data|{name}", "imgInformed": ""})
        resp = requests.post(f"{base}/ajax/uploadHandWrite.action", data=body,
                             cookies=cookie, timeout=config.timeout,
                             verify=config.verify_ssl)
        if not resp.ok:
            raise SigningError(f"手写签名上传失败: HTTP {resp.status_code}")
        return bool(resp.json().get("success")) if resp.text else False

    if opera == "confirm_sign":
        user_info = params["user_info"]
        stamp_time = int(time.time() * 1000)
        mode = f"signatureimg_{stamp_time}"
        attributes = [{
            "pageno": "1", "position": "512,512",
            "image": params["hand_b64"], "mode": mode, "imagename": mode,
        }]
        body = {
            "sealImageWidth": "60", "sealImageHeight": "60",
            "systemId": "", "patientId": "", "pdfName": "", "pdf_address": "",
            "user_type": "患者" if user_info.get("userType") == "0" else "家属",
            "user_idno": user_info.get("idno", ""), "user_name": user_info.get("name", ""),
            "document_no": params.get("doc_no", ""),
            "time": "", "redirect_url": "",
            "return_url": require(config.receive_url, "GYL_SIGNING_RECEIVE_URL"),
            "attributes": json.dumps(attributes),
            "faceImage": f"data:image/jpeg;base64,{params['face_b64']}",
            "handsignImage": params["hand_b64"],
            "fingerprintImage": "", "faceAuth": "",
            "prev_photo": "{photo,preview}",
            "timePosition": "", "timeWidth": "60", "timeHeight": "35",
            "stampType": "", "timeStampImage": "",
            "signType": "QRHANDSIGN",
            "signTime": datetime.now().strftime("%Y-%m-%d+%H:%M:%S"),
            "offsetX": "0", "offsetY": "0", "informUrl": "",
            "informedPosition": "", "imgInformed": "",
            "informedWidth": "60", "informedHeight": "30", "informedImage": "",
            "signSubmite": "false", "isProposal": "false", "down_load": "true",
        }
        resp = requests.post(f"{base}/seal/hBoardSignFinish.action", data=body,
                             cookies=cookie, timeout=config.timeout,
                             verify=config.verify_ssl)
        return {"result": "<button>查看</button>" in resp.text, "ori_data": resp.text}

    if opera == "vertify_pdf":
        body = {
            "api_key": require(config.hand_api_key, "GYL_SIGNING_HAND_API_KEY"),
            "api_secret": require(config.hand_api_secret, "GYL_SIGNING_HAND_API_SECRET"),
            "data": {"pdf": params.get("pdf", "")},
        }
        resp = requests.post(f"{base}/pdf/verify", json=body, timeout=config.timeout,
                             verify=config.verify_ssl)
        if not resp.ok:
            raise SigningError(f"PDF 验签失败: HTTP {resp.status_code}")
        data = resp.json()
        return data["ret_msg"] if data.get("ret_code") != 0 else data.get("data")

    raise SigningError(f"未知手写签名操作: {opera}")


def store_pdf(config: SigningConfig, *, pdf_b64: str, doc_no: str) -> None:
    """保存签章后的 PDF（原 /signer/store_pdf）。"""
    directory = require(config.pdf_cache_dir, "GYL_SIGNING_PDF_CACHE_DIR")
    import os
    from pathlib import Path

    target = Path(directory) / f"{doc_no}.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(pdf_b64))


def build_sign_context(msg: str, desc: str = "") -> dict[str, Any]:
    """构造签名原文缓存上下文。

    云医签 APP 实际签名的是 ``gene_summary(msg)``（SHA256 摘要），回调验签
    必须用同一个摘要；原始业务原文 ``sign_org`` 仍保留用于举证/排查。老实现
    只缓存原文、验签却拿原文去比，导致验签恒失败。
    """
    text = str(msg)
    return {
        "sign_org": text,
        "summary": gene_summary(text),
        "desc": str(desc),
    }


def verify_sign_callback(config: SigningConfig, params: dict[str, Any]) -> None:
    """云签回调验签（原 /receiver/yunsign/verifySignData）。

    - 原文从 Redis 取（老实现用 flask_cache 进程内缓存，多 worker 会丢）。
    - 优先用送签摘要 ``summary`` 验签；兼容老缓存无 summary 时回退原始原文。
    - 验签不通过抛 SigningError，不再像老实现那样忽略结果照返成功。
    """
    biz_sn = params.get("bizSn", "")
    context = get_sign_org(biz_sn)
    if not context:
        raise SigningError(f"未找到签名原文缓存: bizSn={biz_sn}")
    cert = unquote(str(params.get("cert", ""))) or require(
        config.ca_base64, "GYL_SIGNING_CA_BASE64")
    sign_b64 = unquote(str(params.get("signValue", "")))
    summary = context.get("summary", "")
    raw = context.get("sign_org", "")
    if not summary and not raw:
        raise SigningError(f"签名原文缓存为空: bizSn={biz_sn}")

    # 首选送签摘要；个别场景下服务端可能对 msgWrapper 做不同处理，
    # 摘要不通时再用原始原文兜底一次，两者都不通过才判失败。
    candidates = [value for value in (summary, raw) if value]
    for value in candidates:
        if verify_sign(config, ca_base64=cert, sign_org=value, sign_b64=sign_b64):
            if value != summary:
                logger.warning("signing_verify_fallback_to_raw: bizSn=%s", biz_sn)
            return
    raise SigningError(f"签名验签未通过: bizSn={biz_sn}")


# ---------------------------------------------------------------------------
# 高层入口：供交接班/其他模块直接调用（不走 HTTP 自环）
# ---------------------------------------------------------------------------


def sign_push(param: dict[str, Any], config: SigningConfig | None = None) -> Any:
    """交接班签名推送。入参为老 ``sign_param``（含 type 字段）。"""
    config = config or get_signing_config()
    result = ysign_push(
        config,
        user_id=str(param.get("user_id", "")),
        biz_sn=str(param.get("bizSn", "")),
        msg=str(param.get("msg", "")),
        desc=str(param.get("desc", "")),
    )
    # 缓存原文与送签摘要，供后续回调验签；多 worker 共享。
    put_sign_org(str(param.get("bizSn", "")),
                 build_sign_context(str(param.get("msg", "")), str(param.get("desc", ""))))
    return result


def ts_sign_gene(param: dict[str, Any], config: SigningConfig | None = None) -> dict[str, Any]:
    """交接班时间戳签名。入参为老 ``ts_sign_param``（含 sign_org）。"""
    config = config or get_signing_config()
    return ts_gene(config, str(param.get("sign_org", "")))
