"""GYL 老系统 → 新实现（gylapi）的转发层。

仅在老系统侧使用：依赖 Flask + requests，不导入 gylapi / main / main_mz / gevent。
默认完全关闭，通过 GYL_FORWARD_ENABLED + 按域开关显式启用。
"""

from __future__ import annotations

from .proxy import install_forwarding, maybe_forward
from .rules import RULES, SHIFT_CHANGE_NOT_MIGRATED, match_rule

__all__ = [
    "install_forwarding",
    "maybe_forward",
    "match_rule",
    "RULES",
    "SHIFT_CHANGE_NOT_MIGRATED",
]
