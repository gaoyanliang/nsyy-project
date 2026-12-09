"""环境配置文件拆分回归测试（2026-12-02）。

锁定：
- GYL_ENV 选中 config/gyl.env.<env>，默认 local，大小写归一，非法值回退；
- GYL_CONFIG_FILE / GYL_FORWARD_CONFIG_FILE 显式路径优先于 GYL_ENV；
- gylapi 与 gyl_forward 两侧选文件逻辑一致（共用同一份配置）；
- 按环境加载后，开关值确实来自对应文件。

注意 conftest 的 autouse fixture 会清理所有 GYL_* 并设置 GYL_CONFIG_FILE
指向不存在的文件，因此本文件测试需自行 delenv 恢复"按环境选文件"的路径。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gylapi.core import env_file
from gyl_forward import config as forward_config


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch):
    """去掉 conftest 注入的显式路径，回到按 GYL_ENV 选文件的默认行为。"""
    monkeypatch.delenv("GYL_CONFIG_FILE", raising=False)
    monkeypatch.delenv("GYL_FORWARD_CONFIG_FILE", raising=False)
    monkeypatch.delenv("GYL_ENV", raising=False)
    return monkeypatch


def test_default_env_is_local(clean_env) -> None:
    clean_env.delenv("GYL_ENV", raising=False)
    assert env_file.selected_env() == "local"
    assert env_file.config_path().name == "gyl.env.local"
    assert forward_config._config_path().name == "gyl.env.local"


def test_env_selects_matching_file(clean_env) -> None:
    clean_env.setenv("GYL_ENV", "prod")
    assert env_file.selected_env() == "prod"
    assert env_file.config_path().name == "gyl.env.prod"
    assert forward_config._config_path().name == "gyl.env.prod"


def test_env_case_insensitive(clean_env) -> None:
    clean_env.setenv("GYL_ENV", "PROD")
    assert env_file.selected_env() == "prod"
    assert env_file.config_path().name == "gyl.env.prod"


@pytest.mark.parametrize("bad", ["../../etc/passwd", "a/b", "", "a" * 33, "prod;rm -rf"])
def test_illegal_env_falls_back_to_local(clean_env, bad: str) -> None:
    clean_env.setenv("GYL_ENV", bad)
    assert env_file.selected_env() == "local"
    assert env_file.config_path().name == "gyl.env.local"


def test_shared_override_beats_env(clean_env) -> None:
    clean_env.setenv("GYL_ENV", "prod")
    custom = "/tmp/gyl-custom.env"
    clean_env.setenv("GYL_CONFIG_FILE", custom)
    assert env_file.config_path() == Path(custom)
    # 共享覆盖对 forward 同样生效（两边共用选文件语义）
    assert forward_config._config_path() == Path(custom)


def test_forward_specific_override_wins(clean_env) -> None:
    clean_env.setenv("GYL_ENV", "prod")
    clean_env.setenv("GYL_CONFIG_FILE", "/tmp/shared.env")
    clean_env.setenv("GYL_FORWARD_CONFIG_FILE", "/tmp/forward-only.env")
    assert env_file.config_path() == Path("/tmp/shared.env")
    assert forward_config._config_path() == Path("/tmp/forward-only.env")


def test_two_env_files_load_distinct_flags(clean_env) -> None:
    """两份文件各自的值互不串扰：local 开 A 关 B，prod 反之。"""
    import tempfile

    tmp_dir = Path(tempfile.mkdtemp(prefix="gyl-env-split-"))
    local = tmp_dir / "gyl.env.local"
    prod = tmp_dir / "gyl.env.prod"
    local.write_text(
        "GYL_ENV=local\nGYL_FORWARD_APP_VERSION=true\nGYL_FORWARD_DISCHARGE_RISK=false\n",
        encoding="utf-8",
    )
    prod.write_text(
        "GYL_ENV=prod\nGYL_FORWARD_APP_VERSION=false\nGYL_FORWARD_DISCHARGE_RISK=true\n",
        encoding="utf-8",
    )
    # 用显式路径模拟两个环境各自加载（避免 GYL_ENV 在 os.environ 里残留）
    clean_env.setenv("GYL_FORWARD_CONFIG_FILE", str(local))
    forward_config._cached_signature = None
    assert forward_config.domain_enabled("APP_VERSION") is True
    assert forward_config.domain_enabled("DISCHARGE_RISK") is False

    clean_env.setenv("GYL_FORWARD_CONFIG_FILE", str(prod))
    forward_config._cached_signature = None
    assert forward_config.domain_enabled("APP_VERSION") is False
    assert forward_config.domain_enabled("DISCHARGE_RISK") is True


# ---- 2026-12-02 环境标记文件（gyl.env.active）回归测试 ----


def _active_env_dir(monkeypatch: pytest.MonkeyPatch, content: str | None) -> Path:
    """建临时配置目录，可选写入 gyl.env.active，并让两个加载器都指向它。"""
    import tempfile

    tmp_dir = Path(tempfile.mkdtemp(prefix="gyl-active-env-"))
    if content is not None:
        (tmp_dir / "gyl.env.active").write_text(content, encoding="utf-8")
    monkeypatch.setenv("GYL_CONFIG_DIR", str(tmp_dir))
    return tmp_dir


def test_active_file_selects_env_for_both_loaders(clean_env) -> None:
    """改 gyl.env.active 一行即可切环境，两个加载器选中一致。"""
    _active_env_dir(clean_env, "GYL_ENV=prod\n")
    assert env_file.selected_env() == "prod"
    assert env_file.config_path().name == "gyl.env.prod"
    assert forward_config._selected_env() == "prod"
    assert forward_config._config_path().name == "gyl.env.prod"


def test_active_file_supports_export_and_quotes(clean_env) -> None:
    """标记文件兼容 export 前缀与引号写法。"""
    _active_env_dir(clean_env, "# comment\nexport GYL_ENV='PROD'\n")
    assert env_file.selected_env() == "prod"
    assert forward_config._selected_env() == "prod"


def test_external_env_overrides_active_file(clean_env) -> None:
    """外部 GYL_ENV 环境变量优先于 active 文件（紧急覆盖）。"""
    _active_env_dir(clean_env, "GYL_ENV=prod\n")
    clean_env.setenv("GYL_ENV", "local")
    assert env_file.selected_env() == "local"
    assert forward_config._selected_env() == "local"


def test_illegal_active_value_falls_back_to_local(clean_env) -> None:
    """active 文件里非法值回退 local，防路径穿越。"""
    _active_env_dir(clean_env, "GYL_ENV=../../etc/passwd\n")
    assert env_file.selected_env() == "local"
    assert forward_config._selected_env() == "local"


def test_missing_active_file_falls_back_to_local(clean_env) -> None:
    """active 文件缺失时回退 local，不影响启动。"""
    _active_env_dir(clean_env, None)
    assert env_file.selected_env() == "local"
    assert env_file.active_env_path().name == "gyl.env.active"
    assert forward_config._selected_env() == "local"
    assert forward_config._active_env_path().name == "gyl.env.active"


def test_config_dir_shared_by_both_loaders(clean_env) -> None:
    """GYL_CONFIG_DIR 覆盖后，两个加载器的 active 与 env 文件都在同一目录。"""
    tmp_dir = _active_env_dir(clean_env, "GYL_ENV=prod\n")
    assert env_file.config_dir() == tmp_dir
    assert forward_config._config_dir() == tmp_dir
    assert env_file.config_path().parent == tmp_dir
    assert forward_config._config_path().parent == tmp_dir


def test_switch_env_by_editing_active_file(clean_env) -> None:
    """模拟真实切换：只改 active 文件，不改环境变量，选中文件随之变化。"""
    tmp_dir = _active_env_dir(clean_env, "GYL_ENV=local\n")
    assert env_file.config_path().name == "gyl.env.local"
    (tmp_dir / "gyl.env.active").write_text("GYL_ENV=prod\n", encoding="utf-8")
    assert env_file.config_path().name == "gyl.env.prod"
    assert forward_config._config_path().name == "gyl.env.prod"


def test_string_default_config_dir_is_normalized(clean_env) -> None:
    """部署侧把默认目录写成字符串时，两个加载器都强制转成 Path。"""
    clean_env.delenv("GYL_CONFIG_DIR", raising=False)
    clean_env.setattr(env_file, "_DEFAULT_CONFIG_DIR", "/home/gyl/ns_service/config")
    clean_env.setattr(forward_config, "_DEFAULT_CONFIG_DIR", "/home/gyl/ns_service/config")
    expected = Path("/home/gyl/ns_service/config")
    assert env_file.config_dir() == expected
    assert forward_config._config_dir() == expected
    assert env_file.active_env_path() == expected / "gyl.env.active"
    assert forward_config._active_env_path() == expected / "gyl.env.active"
