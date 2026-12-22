"""gyl_forward 文件配置测试。

覆盖：文件值生效、环境变量覆盖、热重载、缺省回退、非前缀键忽略、
export/引号兼容、文件删除回退、SSRF 仍受控、端到端按文件开关转发。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

import pytest
from flask import Flask, jsonify
from werkzeug.datastructures import Headers

from gyl_forward import config, proxy

_TEST_ENV_FILE = Path(__file__).with_name("_test_forward.env")


class _FakeResponse:
    def __init__(self, status_code: int = 200, content: bytes = b"{}") -> None:
        self.status_code = status_code
        self.content = content
        self.headers = Headers([("Content-Type", "application/json")])
        self.raw = type("R", (), {"headers": self.headers})()


class _CapturingSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response = _FakeResponse()

    def mount(self, *args: Any, **kwargs: Any) -> None:
        pass

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response


@pytest.fixture(autouse=True)
def env_file(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """每个用例使用独立测试文件，结束后清理，避免污染磁盘与本地配置。"""
    _TEST_ENV_FILE.unlink(missing_ok=True)
    monkeypatch.setenv("GYL_FORWARD_CONFIG_FILE", str(_TEST_ENV_FILE))
    monkeypatch.setattr(proxy, "SESSION", _CapturingSession())
    for key in (
        "GYL_FORWARD_ENABLED",
        "GYL_FORWARD_APP_VERSION",
        "GYL_FORWARD_DISCHARGE_RISK",
        "GYL_FORWARD_SHIFT_CHANGE",
        "GYL_FORWARD_HOSPITAL_CLASS",
        "GYL_FORWARD_PRE_HOSPITAL_SYSTEM",
        "GYL_FORWARD_SIGNING",
        "GYL_FORWARD_REHAB",
        "GYL_FORWARD_TARGET",
        "GYL_FORWARD_CONNECT_TIMEOUT",
        "GYL_FORWARD_READ_TIMEOUT",
        "GYL_FORWARD_FALLBACK_ON_CONNECT_ERROR",
        "GYL_FORWARD_FALLBACK_ON_404",
        "GYL_FORWARD_TRACE",
    ):
        monkeypatch.delenv(key, raising=False)
    yield _TEST_ENV_FILE
    _TEST_ENV_FILE.unlink(missing_ok=True)


def _write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def test_file_values_are_loaded(env_file: Path) -> None:
    _write(
        env_file,
        "\n".join(
            [
                "GYL_FORWARD_ENABLED=true",
                "GYL_FORWARD_SHIFT_CHANGE=true",
                "GYL_FORWARD_HOSPITAL_CLASS=true",
                "GYL_FORWARD_TARGET=http://127.0.0.1:8083/",
                "GYL_FORWARD_CONNECT_TIMEOUT=1.5",
                "GYL_FORWARD_READ_TIMEOUT=45",
                "GYL_FORWARD_TRACE=true",
                "GYL_FORWARD_FALLBACK_ON_404=false",
            ]
        ),
    )
    assert config.forwarding_enabled() is True
    assert config.domain_enabled("SHIFT_CHANGE") is True
    assert config.domain_enabled("HOSPITAL_CLASS") is True
    assert config.target_base_url() == "http://127.0.0.1:8083"
    assert config.connect_timeout() == 1.5
    assert config.read_timeout() == 45.0
    assert config.trace_enabled() is True
    assert config.fallback_on_404() is False


def test_env_overrides_file(monkeypatch: pytest.MonkeyPatch, env_file: Path) -> None:
    _write(
        env_file,
        "GYL_FORWARD_ENABLED=false\nGYL_FORWARD_TARGET=http://127.0.0.1:8083\n",
    )
    monkeypatch.setenv("GYL_FORWARD_ENABLED", "true")
    monkeypatch.setenv("GYL_FORWARD_TARGET", "http://10.0.0.1:6099")
    assert config.forwarding_enabled() is True
    assert config.target_base_url() == "http://10.0.0.1:6099"


def test_hot_reload_on_file_change(env_file: Path) -> None:
    _write(env_file, "GYL_FORWARD_ENABLED=false\nGYL_FORWARD_SHIFT_CHANGE=false\n")
    assert config.forwarding_enabled() is False

    _write(env_file, "GYL_FORWARD_ENABLED=true\nGYL_FORWARD_SHIFT_CHANGE=true\n")
    assert config.forwarding_enabled() is True
    assert config.domain_enabled("SHIFT_CHANGE") is True

    # 回滚：改回 false 立即生效，无需重启。
    _write(env_file, "GYL_FORWARD_ENABLED=false\nGYL_FORWARD_SHIFT_CHANGE=true\n")
    assert config.forwarding_enabled() is False
    assert config.domain_enabled("SHIFT_CHANGE") is True


def test_missing_keys_fall_back_to_defaults(env_file: Path) -> None:
    _write(env_file, "GYL_FORWARD_ENABLED=true\n")
    assert config.forwarding_enabled() is True
    assert config.domain_enabled("APP_VERSION") is False
    assert config.domain_enabled("DISCHARGE_RISK") is False
    assert config.domain_enabled("SHIFT_CHANGE") is False
    assert config.domain_enabled("HOSPITAL_CLASS") is False
    assert config.domain_enabled("PRE_HOSPITAL_SYSTEM") is False
    assert config.domain_enabled("SIGNING") is False
    assert config.domain_enabled("REHAB") is False
    assert config.target_base_url() == "http://127.0.0.1:8083"
    assert config.connect_timeout() == 2.0
    assert config.read_timeout() == 30.0
    assert config.fallback_on_connect_error() is True
    assert config.fallback_on_404() is True
    assert config.trace_enabled() is False


def test_non_prefixed_keys_and_syntax(env_file: Path) -> None:
    _write(
        env_file,
        "\n".join(
            [
                "# 注释行",
                "",
                "OTHER_KEY=true",
                "export GYL_FORWARD_ENABLED=true",
                'GYL_FORWARD_TARGET="http://127.0.0.1:9999"',
                "GYL_FORWARD_TRACE='yes'",
                "GARBAGE_LINE_NO_EQUAL",
            ]
        ),
    )
    assert config.forwarding_enabled() is True
    assert config.target_base_url() == "http://127.0.0.1:9999"
    assert config.trace_enabled() is True


def test_file_removed_falls_back_to_defaults(env_file: Path) -> None:
    _write(env_file, "GYL_FORWARD_ENABLED=true\nGYL_FORWARD_TRACE=true\n")
    assert config.forwarding_enabled() is True
    env_file.unlink()
    assert config.forwarding_enabled() is False
    assert config.trace_enabled() is False


def test_ssrf_still_enforced_with_file_target(env_file: Path) -> None:
    """文件里的目标地址同样受 scheme/userinfo 校验，不能借配置文件绕过 SSRF。"""
    _write(
        env_file,
        "GYL_FORWARD_ENABLED=true\n"
        "GYL_FORWARD_SHIFT_CHANGE=true\n"
        "GYL_FORWARD_TARGET=file:///etc/passwd#x\n",
    )
    app = Flask(__name__)
    proxy.install_forwarding(app)
    app.test_client().post("/gyl/scs/vip_list")
    assert proxy.SESSION.calls == []


def test_end_to_end_forwarding_from_file(env_file: Path) -> None:
    """按文件开关命中后确实转发，未命中仍走老实现。"""
    _write(
        env_file,
        "GYL_FORWARD_ENABLED=true\n"
        "GYL_FORWARD_SHIFT_CHANGE=true\n"
        "GYL_FORWARD_TARGET=http://127.0.0.1:8083\n",
    )
    proxy.SESSION.response = _FakeResponse(
        status_code=200, content=json.dumps({"code": 20000}).encode()
    )

    app = Flask(__name__)

    @app.route("/gyl/scs/legacy_only", methods=["POST"])
    def legacy_dept() -> Any:
        return jsonify({"source": "legacy"})

    proxy.install_forwarding(app)
    client = app.test_client()

    response = client.post("/gyl/scs/vip_list")
    assert response.status_code == 200
    assert response.get_json() == {"code": 20000}
    assert len(proxy.SESSION.calls) == 1

    response = client.post("/gyl/scs/legacy_only")
    assert response.get_json() == {"source": "legacy"}
    assert len(proxy.SESSION.calls) == 1


def test_default_config_dir_string_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署侧把默认目录写成字符串时也返回 Path（线上 TypeError 回归）。

    线上曾把 _DEFAULT_CONFIG_DIR 直接写成 ``"/home/gyl/ns_service/config"``，
    GYL_CONFIG_DIR 未设置时 _config_dir() 返回 str，导致 ``str / str`` 异常，
    before_request 里每次请求都会 500。
    """
    monkeypatch.delenv("GYL_CONFIG_DIR", raising=False)
    monkeypatch.setattr(config, "_DEFAULT_CONFIG_DIR", "/home/gyl/ns_service/config")
    assert config._config_dir() == Path("/home/gyl/ns_service/config")
    assert config._active_env_path() == Path("/home/gyl/ns_service/config/gyl.env.active")
