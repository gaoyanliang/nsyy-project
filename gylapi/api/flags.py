"""按域 feature flag（迁移期切流开关）。

- 每个域一个开关，默认关闭（新域未验证前不影响流量）。
- 只有开关打开时，该域的路由才注册到 app；关闭等同于旧服务继续承载。
- 环境变量：``GYL_FEATURE_APP_VERSION`` / ``GYL_FEATURE_DISCHARGE_RISK`` /
  ``GYL_FEATURE_SHIFT_CHANGE`` / ``GYL_FEATURE_HOSPITAL_CLASS`` /
  ``GYL_FEATURE_PRE_HOSPITAL_SYSTEM`` / ``GYL_FEATURE_REHAB``。
"""

from __future__ import annotations

import os

_TRUE = {"1", "true", "yes", "on"}


def domain_enabled(name: str) -> bool:
    """读取域开关；未设置默认 false（保守：未验证域不自动承接流量）。"""
    return os.getenv(f"GYL_FEATURE_{name}", "false").strip().lower() in _TRUE
