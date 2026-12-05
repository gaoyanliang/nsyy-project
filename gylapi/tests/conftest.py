"""gylapi 测试隔离：屏蔽项目统一配置文件对测试环境的影响。

统一配置文件（config/gyl.env.local / gyl.env.prod，由 GYL_ENV 选中）会在包
导入时把 GYL_* 注入 os.environ，但这些测试要独立于本地/部署配置
（例如验证 feature flag 默认关闭）。本 fixture：
- 清理所有已注入的 GYL_* 环境变量，恢复纯代码默认值；
- 之后再把 GYL_CONFIG_FILE 指向不存在的临时文件（顺序很重要：先清后设，
  否则清除循环会把刚设的 GYL_CONFIG_FILE 一起删掉）；
- 重置 gylapi 与 gyl_forward 两侧的配置缓存，避免跨用例污染。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from gylapi.core import env_file


@pytest.fixture(autouse=True)
def _isolate_unified_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # 先清除所有 GYL_ 键，让测试从代码默认值开始；用例自行 setenv 需要的键。
    # GYL_UPDATE_SNAPSHOTS 是测试控制变量而非业务配置，必须豁免，否则路由快照
    # 无法按约定用 GYL_UPDATE_SNAPSHOTS=1 更新。
    for key in list(os.environ):
        if key.startswith("GYL_") and key != "GYL_UPDATE_SNAPSHOTS":
            monkeypatch.delenv(key, raising=False)

    # 再让配置加载指向不存在的临时文件（无配置可注入）。
    missing = Path(__file__).with_name("_no_such_config.env")
    monkeypatch.setenv("GYL_CONFIG_FILE", str(missing))
    monkeypatch.setenv("GYL_FORWARD_CONFIG_FILE", str(missing))
    monkeypatch.setattr(env_file, "_cached_signature", None)
    monkeypatch.setattr(env_file, "_cached_keys", set())

    from gyl_forward import config as forward_config

    monkeypatch.setattr(forward_config, "_cached_signature", None)
    monkeypatch.setattr(forward_config, "_cached_values", {})

    yield

    from gylapi.core.config import reload_settings

    reload_settings()
