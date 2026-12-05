"""公共工具层边界测试（防止通用工具被重新埋回单个业务域）。

对应旧系统的 ``global_tools.py`` / ``db_utils_new.py``：DbUtil 与 HIS PG
客户端必须位于 ``gylapi.common``，所有子系统可共享，且不依赖老系统。
"""

from __future__ import annotations

import ast
from pathlib import Path

import gylapi.common as common

_COMMON_DIR = Path(__file__).resolve().parents[1] / "common"
_SCS_DIR = Path(__file__).resolve().parents[1] / "api" / "shift_change"
_FORBIDDEN = {"main", "main_mz", "gevent", "flask", "gylmodules"}


def test_common_exports_shared_tools() -> None:
    """所有子系统都从同一入口拿工具；DB 实现统一在 core.db，工具在 common。"""
    for name in ("DbUtil", "ThreadLocalDbPool", "DbError", "DbConnectionError"):
        assert getattr(common, name).__module__ == "gylapi.core.db"
    assert common.HisPgError.__module__ == "gylapi.common.global_tools"
    assert common.call_new_his_pg.__module__ == "gylapi.common.global_tools"
    assert common.legacy_global_tools.__module__ == "gylapi.common.global_tools"


def test_tools_not_left_inside_shift_change() -> None:
    """避免两处副本并存导致各子系统引用到不同实现。"""
    assert not (_SCS_DIR / "db_util.py").exists()
    assert not (_SCS_DIR / "his_pg.py").exists()


def test_common_has_no_legacy_imports() -> None:
    """公共工具层只能依赖 gylapi.core 与第三方库，不能碰老系统。"""
    violations: list[str] = []
    for path in _COMMON_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in _FORBIDDEN:
                    violations.append(f"{path.name}: {name}")
    assert violations == []
