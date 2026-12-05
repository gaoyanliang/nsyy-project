"""阶段 2 契约测试：app_version / discharge_risk。

验证点：
- 评分逻辑（逐字复制）对固定输入产出与旧实现一致的字段结构。
- 旧响应契约 code/res/data 保持一致。
- feature flag 关闭时域路由不注册。
- app_version SQL 已参数化（不含 f-string 拼接）。
- app_version 同步 DB 链路使用 def，不在 async 路由里直接查库。
"""

from __future__ import annotations

import inspect

from fastapi.testclient import TestClient

from gylapi.api.discharge_risk import service as dr_service
from gylapi.api.discharge_risk.config import RISK_COLOR, RISK_KEY
from gylapi.api.discharge_risk.schemas import PatientImportItem
from gylapi.core.config import Settings
from gylapi.main import create_app
from gylapi.tests.test_contracts import iter_public_routes


def _paths(app) -> set[str]:
    return {path for path, _ in iter_public_routes(app)}


def test_flags_default_off_no_domain_routes() -> None:
    paths = _paths(create_app())
    assert "/app_version/query_app_version/{type_}/{detail}" not in paths
    assert "/dr/patients" not in paths


def test_scoring_contract_fields() -> None:
    from gylapi.api.discharge_risk.scoring import score_patient

    p = {
        "bingrenzyid": "X001", "stay_days": "2", "age_text": "80岁",
        "diagnosis": "诊断1;诊断2;诊断3", "icu_discharge": "是",
        "rescue_record": "否", "admission_critical": "是", "transfer_dept": "否",
        "discharge_mode": "医嘱离院", "emergency_admission": "是",
        "marital_status": "丧偶", "occupation": "职员", "payment_type": "自费",
        "diagnosis_other": "", "terminal_disease": "否", "discharge_drugs": "",
        "refuse_surgery": "否", "abandon_treatment": "否", "auto_discharge": "否",
        "patient_request_discharge": "否",
    }
    result = score_patient(p)
    assert set(result) == {
        "score", "risk_level", "risk_color", "is_direct_upgrade",
        "upgrade_reason", "score_details", "discharge_type", "data_integrity",
    }
    assert result["risk_level"] in RISK_COLOR
    assert result["risk_color"] == RISK_COLOR[result["risk_level"]]
    assert result["risk_level"] in RISK_KEY
    assert isinstance(result["score_details"], list) and result["score_details"]
    assert set(result["score_details"][0]) == {
        "level", "name", "field", "raw_value", "triggered",
        "weight", "score", "note", "missing",
    }


def test_scoring_direct_upgrade_rule() -> None:
    from gylapi.api.discharge_risk.scoring import score_patient

    base = {"bingrenzyid": "X002", "stay_days": "10", "age_text": "50岁", "diagnosis": ""}
    normal = score_patient(base)
    red = score_patient({**base, "abandon_treatment": "是"})
    assert normal["is_direct_upgrade"] == 0
    assert red["is_direct_upgrade"] == 1
    assert red["risk_level"] == "极高风险"
    assert "abandon_treatment=是" in red["upgrade_reason"]


def test_patient_import_schema_defaults() -> None:
    item = PatientImportItem(bingrenzyid="P001", 姓名="张三", icu出院="")
    dumped = item.model_dump()
    assert dumped["bingrenzyid"] == "P001"
    assert dumped["patient_name"] == "张三"
    assert dumped["icu_discharge"] == "否"


def test_app_version_sql_is_parameterized() -> None:
    from gylapi.api.app_version import service

    assert "%s" in service._QUERY
    assert "f\"select" not in service._QUERY.lower()
    assert "{type" not in service._QUERY
    assert "{detail" not in service._QUERY


def test_app_version_uses_sync_database_call_path() -> None:
    from gylapi.api.app_version import router as av_router
    from gylapi.api.app_version import service as av_service

    assert not inspect.iscoroutinefunction(av_router.query_app_version_endpoint)
    assert not inspect.iscoroutinefunction(av_service.query_app_version)
    assert "asyncio.to_thread" not in inspect.getsource(av_service)


def test_app_version_route_with_flag_on(monkeypatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_APP_VERSION", "true")
    app = create_app()
    client = TestClient(app)
    assert "/app_version/query_app_version/{type_}/{detail}" in _paths(app)
    # DB 底座未启用 → 查询抛 DatabaseUnavailable → 旧契约失败响应（HTTP 200 / code 50000）
    resp = client.get("/app_version/query_app_version/ios/1.0")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 50000
    assert body["data"] == ""
    assert "app 版本信息查询失败" in body["res"]


def test_dr_route_with_flag_on_schema_validation(monkeypatch) -> None:
    monkeypatch.setenv("GYL_FEATURE_DISCHARGE_RISK", "true")
    app = create_app()
    from gylapi.api.discharge_risk.database import get_session

    # 注入伪 session，绕过真实 DB；参数校验在 session 使用前完成
    app.dependency_overrides[get_session] = lambda: iter([object()])
    client = TestClient(app)
    assert "/dr/patients" in _paths(app)
    # 分页参数非法 → 旧契约失败响应
    resp = client.get("/dr/patients", params={"page": "abc"})
    assert resp.status_code == 200
    assert resp.json()["code"] == 50000
    assert "page / page_size 必须是整数" in resp.json()["res"]


def test_dr_route_db_not_configured_returns_legacy_contract(monkeypatch) -> None:
    from gylapi.api.discharge_risk import database as dr_database

    monkeypatch.setenv("GYL_FEATURE_DISCHARGE_RISK", "true")
    monkeypatch.delenv("GYL_DR_DATABASE_URL", raising=False)
    # DR 的 config/database 在 import 期绑定连接串，晚于 conftest 的环境清理；
    # 直接 patch 模块级绑定值，避免本地 gyl.env.local 的真实 URL 影响该用例。
    monkeypatch.setattr(dr_database, "DATABASE_URL", "")
    monkeypatch.setattr(dr_database, "_engine", None)
    monkeypatch.setattr(dr_database, "_SessionLocal", None)
    client = TestClient(create_app())
    resp = client.get("/dr/patients")
    assert resp.status_code == 200
    assert resp.json()["code"] == 50000
    assert "数据" in resp.json()["res"]


# ---- 2026-12-02 DR 修复回归测试 ----


class _FakeRedis:
    """最小 redis 行为模拟：set(nx/ex) + eval(Lua 等价) + scan_iter。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0

    def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0

    def scan_iter(self, pattern: str):
        prefix = pattern.rstrip("*")
        return [k for k in list(self.store) if k.startswith(prefix)]

    def get(self, key: str):
        return self.store.get(key)


def test_dr_success_response_has_no_res(monkeypatch) -> None:
    """DR 成功响应严格无 res 字段（与旧 dr_api_response 一致）。"""
    monkeypatch.setenv("GYL_FEATURE_DISCHARGE_RISK", "true")

    class _Q:
        def filter(self, *a, **k): return self
        def count(self): return 0
        def order_by(self, *a, **k): return self
        def offset(self, *a, **k): return self
        def limit(self, *a, **k): return self
        def all(self): return []

    class _Session:
        def query(self, *a, **k): return _Q()

    from gylapi.api.discharge_risk.database import get_session

    app = create_app()
    app.dependency_overrides[get_session] = lambda: _Session()
    resp = TestClient(app).get("/dr/patients")
    body = resp.json()
    assert body["code"] == 20000
    assert "res" not in body
    assert body["data"]["total"] == 0


def test_dr_fail_response_has_no_data(monkeypatch) -> None:
    """DR 失败响应严格无 data 字段（与旧 dr_api_response 一致）。"""
    monkeypatch.setenv("GYL_FEATURE_DISCHARGE_RISK", "true")
    from gylapi.api.discharge_risk.database import get_session

    app = create_app()
    app.dependency_overrides[get_session] = lambda: iter([object()])
    resp = TestClient(app).get("/dr/patients", params={"page": "abc"})
    body = resp.json()
    assert body["code"] == 50000
    assert "data" not in body
    assert "page / page_size" in body["res"]


def test_dr_lock_token_prevents_stealing(monkeypatch) -> None:
    """锁 token 校验：持锁者 token 不匹配时不得误删他人锁。"""
    from gylapi.api.discharge_risk import redis_store

    fake = _FakeRedis()

    class _Raw:
        raw = fake

    monkeypatch.setattr(redis_store, "redis_client", _Raw())
    t1, t2 = redis_store.new_token(), redis_store.new_token()
    assert t1 != t2
    assert redis_store.acquire_lock("lock:import", token=t1) is True
    assert redis_store.acquire_lock("lock:import", token=t2) is False

    redis_store.release_lock("lock:import", token=t2)  # 他人 token，不应删
    assert fake.store.get("lock:import") == t1

    redis_store.release_lock("lock:import", token=t1)  # 本人 token，应删
    assert "lock:import" not in fake.store


def test_dr_config_has_no_redis_url() -> None:
    """域专属 GYL_DR_REDIS_URL 已移除，Redis 统一复用全局底座。"""
    import gylapi.api.discharge_risk.config as dr_config

    assert not hasattr(dr_config, "REDIS_URL")
