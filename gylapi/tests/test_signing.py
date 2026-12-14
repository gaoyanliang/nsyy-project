"""内联签名服务测试：迁移保真 + 新架构优化点。"""

from __future__ import annotations

from unittest.mock import MagicMock, PropertyMock

import pytest
from fastapi.testclient import TestClient

from gylapi.api.signing import service
from gylapi.api.signing.config import SigningConfig, require
from gylapi.api.signing.errors import SigningError
from gylapi.api.signing.router import router as signing_router
from gylapi.core.config import reload_settings
from gylapi.core.redis import redis_client


def _config(**overrides: object) -> SigningConfig:
    base = {
        "enabled": True,
        "private_key": "",
        "app_id": 11,
        "ts_wsdl": "http://ts.test/wsdl",
        "cipher_wsdl": "http://cipher.test/wsdl",
        "yun_base_url": "http://yun.test/openapi",
        "hand_base_url": "http://hand.test",
        "receive_url": "http://recv.test/receive",
        "pdf_cache_dir": "/tmp/signing-test-pdf",
        "ts_app_name": "app",
        "ts_app_pw": "pw",
        "cipher_app_name": "app",
        "cipher_app_pw": "pw",
        "cipher_container": "Cont1",
        "seal_api_key": "key",
        "seal_api_secret": "secret",
        "hand_api_key": "key",
        "hand_api_secret": "secret",
        "ca_base64": "ca",
        "verify_ssl": True,
        "timeout": 5,
    }
    base.update(overrides)
    return SigningConfig(**base)  # type: ignore[arg-type]


def test_piece_response_contract() -> None:
    """老契约：只有 20003 用 res，其余（含 20001/20002）用 data。"""
    assert service.piece_response(20000, {"x": 1}) == {"code": 20000, "data": {"x": 1}}
    assert service.piece_response(20001, "err") == {"code": 20001, "data": "err"}
    assert service.piece_response(20002, "未登录") == {"code": 20002, "data": "未登录"}
    assert service.piece_response(20003, "bad") == {"code": 20003, "res": "bad"}


def test_require_rejects_unreplaced_callback_placeholder() -> None:
    """上线前必须替换 __GYL_BASE_URL__，否则回调会打到无效地址。"""
    with pytest.raises(ValueError, match="占位符"):
        require("__GYL_BASE_URL__/gyl/receive", "GYL_SIGNING_RECEIVE_URL")
    assert require("http://yun.test/receive", "GYL_SIGNING_RECEIVE_URL") == \
        "http://yun.test/receive"


def test_gene_summary_matches_legacy() -> None:
    """摘要算法必须与老实现一致：base64(SHA256(原文 utf-8))。"""
    import base64
    import hashlib

    text = "测试原文"
    expected = base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()
    assert service.gene_summary(text) == expected


def test_ysign_push_success_and_business_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """云签推送成功返回签名数据；业务失败抛 SigningError 且携带 reason。"""
    config = _config()
    captured: dict[str, object] = {}

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self._body = body

        def json(self) -> dict[str, object]:
            return self._body

    def fake_post(url: str, cfg: object, **kwargs: object) -> FakeResponse:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return FakeResponse({"msg": "success", "data": {"isTrust": 2, "cert": "a", "signValue": "b"}})

    monkeypatch.setattr(service, "_post", fake_post)
    monkeypatch.setattr(service, "encrypt_data", lambda *a, **k: "signed")

    result = service.ysign_push(config, user_id="u1", biz_sn="sn1", msg="hello", desc="desc")
    assert result["isTrust"] == 2
    assert captured["url"] == "http://yun.test/openapi/v1/push/sign"

    def fake_fail(url: str, cfg: object, **kwargs: object) -> FakeResponse:
        return FakeResponse({"msg": "%E7%94%A8%E6%88%B7%E6%9A%82%E6%9C%AA%E7%99%BB%E5%BD%95"})

    monkeypatch.setattr(service, "_post", fake_fail)
    with pytest.raises(SigningError) as exc_info:
        service.ysign_push(config, user_id="u1", biz_sn="sn1", msg="hello", desc="desc")
    assert exc_info.value.code == 20002
    assert exc_info.value.reason == "用户暂未登录"


def test_post_uses_timeout_and_ssl_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """所有外部 HTTP 调用都带 timeout，SSL 校验按配置（老实现 verify=False）。"""
    config = _config(verify_ssl=False, timeout=7)
    captured: dict[str, object] = {}

    def fake_post(url: str, **kwargs: object) -> object:
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(service.requests, "post", fake_post)
    service._post("http://x.test", config)
    assert captured["timeout"] == 7
    assert captured["verify"] is False


def test_store_uses_redis_not_process_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """签名原文缓存走 Redis：多 worker 共享，key 带 TTL。"""
    from gylapi.api.signing import store

    fake = MagicMock()
    # raw 是 @property，须用 PropertyMock 模拟属性访问（不是方法调用）。
    # 之前用 MagicMock().raw.return_value 会把生产代码的 .raw() 误判为合法。
    fake_client = MagicMock()
    type(fake_client).raw = PropertyMock(return_value=fake)
    monkeypatch.setattr(store, "redis_client", fake_client)

    store.put_sign_org("sn1", {"sign_org": "hello", "desc": "d"})
    key, value = fake.set.call_args[0]
    assert key == "gyl:signing:sign_org:sn1"
    assert "hello" in value
    assert fake.set.call_args[1]["ex"] == 3600

    fake.get.return_value = b'{"sign_org": "hello", "desc": "d"}'
    assert store.get_sign_org("sn1") == {"sign_org": "hello", "desc": "d"}


def test_sign_context_caches_summary_for_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """sign_push 缓存送签摘要，回调验签优先用摘要（不是原始原文）。"""
    config = _config()
    captured: dict[str, object] = {}

    class FakeResponse:
        def json(self) -> dict[str, object]:
            return {"msg": "success", "data": {"isTrust": 2}}

    monkeypatch.setattr(service, "_post", lambda *a, **k: FakeResponse())
    monkeypatch.setattr(service, "encrypt_data", lambda *a, **k: "signed")
    monkeypatch.setattr(service, "put_sign_org",
                        lambda sn, ctx: captured.update({"sn": sn, "ctx": ctx}))

    service.sign_push({"user_id": "u1", "bizSn": "sn1", "msg": "原文A", "desc": "d"}, config)
    ctx = captured["ctx"]
    assert ctx["sign_org"] == "原文A"
    assert ctx["summary"] == service.gene_summary("原文A")
    assert ctx["summary"] != ctx["sign_org"]


def test_verify_callback_uses_summary_and_rejects_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """回调验签：用摘要通过；摘要与原文都不通过时抛 SigningError，不吞结果。"""
    config = _config()
    seen: list[str] = []

    monkeypatch.setattr(service, "get_sign_org",
                        lambda sn: {"sign_org": "原文A", "summary": "摘要A"})

    def fake_verify(config, *, ca_base64, sign_org, sign_b64):
        seen.append(sign_org)
        return sign_org == "摘要A"

    monkeypatch.setattr(service, "verify_sign", fake_verify)
    service.verify_sign_callback(config, {"bizSn": "sn1", "cert": "ca", "signValue": "sv"})
    assert seen == ["摘要A"]

    monkeypatch.setattr(service, "verify_sign", lambda *a, **k: False)
    with pytest.raises(SigningError, match="验签未通过"):
        service.verify_sign_callback(config, {"bizSn": "sn1", "cert": "ca", "signValue": "sv"})


def test_verify_callback_falls_back_to_raw_for_legacy_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """兼容老缓存：无 summary 时用原始原文验签。"""
    config = _config()
    monkeypatch.setattr(service, "get_sign_org", lambda sn: {"sign_org": "原文A"})
    seen: list[str] = []
    monkeypatch.setattr(service, "verify_sign",
                        lambda config, *, ca_base64, sign_org, sign_b64: seen.append(sign_org) or True)
    service.verify_sign_callback(config, {"bizSn": "sn1", "cert": "ca", "signValue": "sv"})
    assert seen == ["原文A"]


def test_soap_request_keeps_xml_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    """发往 SOAP 的 XML 声明必须保留空格，留档 org_ts 才用压缩版。

    老实现把 ``<?xml version="1.0" encoding="UTF-8"?>`` 压成
    ``<?xmlversion="1.0"encoding="UTF-8"?>`` 会让 Java 时间戳服务报
    "参数为空:AppCode"；迁移时曾回归，这里锁住行为。
    """
    config = _config()
    sent: dict[str, str] = {}

    def fake_invoke(wsdl: str, method: str, request: str) -> str:
        sent["request"] = request
        return ('<?xml version="1.0" encoding="UTF-8"?><Root><RetCode>1</RetCode>'
                '<TimeStamp>dHM=</TimeStamp></Root>')

    monkeypatch.setattr(service, "invoke", fake_invoke)

    result = service.ts_gene(config, "待签原文")
    assert sent["request"].startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert "<AppCode>app</AppCode>" in sent["request"]
    assert "\n" in sent["request"]  # 未压缩，含模板原始换行
    # 留档为压缩版，对齐老实现落库形态
    assert " " not in result["org_ts"]
    assert result["org_ts"].startswith("<?xmlversion=")

    # sign_p1 同样走未压缩模板
    def fake_sign(wsdl: str, method: str, request: str) -> str:
        sent["request"] = request
        return ('<?xml version="1.0" encoding="UTF-8"?><Root><RetCode>1</RetCode>'
                '<SignData>c2lnbg==</SignData></Root>')

    monkeypatch.setattr(service, "invoke", fake_sign)
    service.sign_data(config, "待签原文")
    assert sent["request"].startswith('<?xml version="1.0" encoding="UTF-8"?>')


def test_soap_client_cached_by_wsdl(monkeypatch: pytest.MonkeyPatch) -> None:
    """zeep client 按 WSDL 缓存，避免每次重拉；键是不可变字符串。"""
    import sys
    import types

    created: list[str] = []

    class FakeClient:
        def __init__(self, wsdl: str) -> None:
            created.append(wsdl)

    fake_zeep = types.ModuleType("zeep")
    fake_zeep.Client = FakeClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "zeep", fake_zeep)

    service._soap_client.cache_clear()
    service._soap_client("http://wsdl.test/a")
    service._soap_client("http://wsdl.test/a")
    service._soap_client("http://wsdl.test/b")
    assert created == ["http://wsdl.test/a", "http://wsdl.test/b"]
    service._soap_client.cache_clear()


def test_signing_routes_registered_and_contract() -> None:
    """签名路由已注册，响应契约 code + data/res；异常也不返回 HTTP 500。"""
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(signing_router)
    client = TestClient(app)

    # 未启用签名时，业务路由返回 HTTP 200 + code=50000（老契约）
    reload_settings()
    resp = client.post("/yun_signer/opera_sign", json={"type": "sign_push", "user_id": "u1"})
    assert resp.status_code == 200
    assert resp.json()["code"] == 50000

    resp = client.post("/signer/opera_sign", json={"type": "unknown_op"})
    assert resp.status_code == 200
    assert resp.json()["code"] == 50000


def test_receive_and_receiver_callback_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """云医签需要的 /receive、/receiver、验签回调全部由 gylapi 自己处理。"""
    from fastapi import FastAPI

    from gylapi.api.body import BodyCaptureMiddleware

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        "gylapi.api.signing.router.get_signing_config", lambda: _config()
    )
    monkeypatch.setattr(
        service, "store_pdf",
        lambda config, *, pdf_b64, doc_no: calls.append(("store", doc_no, pdf_b64)),
    )
    monkeypatch.setattr(
        service, "verify_sign_callback",
        lambda config, data: calls.append(("verify", data.get("bizSn"))),
    )

    app = FastAPI()
    app.add_middleware(BodyCaptureMiddleware)
    app.include_router(signing_router)
    client = TestClient(app)

    resp = client.post("/receive", json={"pdf": "cGRm", "document_no": "D1"})
    assert resp.json() == {"ret_code": 1, "ret_msg": "success"}

    resp = client.post("/receiver", json={"pdf": "cGRm", "document_no": "D2"})
    assert resp.json() == {"ret_code": 1, "ret_msg": "success"}

    resp = client.post("/receive", json={
        "bizSn": "B1", "cert": "ca", "signValue": "sv",
    })
    assert resp.json() == "OK, Received"

    resp = client.post("/receiver", json={
        "bizSn": "B2", "cert": "ca", "signValue": "sv",
    })
    assert resp.json() == "OK, Received"

    resp = client.post("/receiver/yunsign/verifySignData", json={"bizSn": "B3"})
    assert resp.json() == "OK, Received"

    bad = client.post("/receiver", json={"foo": "bar"})
    assert bad.json()["code"] == 50000

    assert calls == [
        ("store", "D1", "cGRm"),
        ("store", "D2", "cGRm"),
        ("verify", "B1"),
        ("verify", "B2"),
        ("verify", "B3"),
    ]
