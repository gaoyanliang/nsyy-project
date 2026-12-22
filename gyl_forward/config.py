"""老系统侧转发开关与配置。

设计原则：
- 所有开关默认关闭，未验证前流量仍 100% 走老 Flask 实现。
- 配置优先级：**环境变量 > 配置文件 > 代码默认值**。
  环境变量由部署侧注入，可随时覆盖文件内容，便于 systemd 灰度与紧急回滚。
- 配置文件按环境拆两份完整独立文件（零依赖 KEY=VALUE 格式），与 gylapi 共用：
  ``config/gyl.env.local`` / ``config/gyl.env.prod``，由 ``GYL_ENV`` 选中。
  环境选择优先级：外部 ``GYL_ENV`` 环境变量 > 固定标记文件 ``config/gyl.env.active``
  > 默认 local。标记文件是日常切环境的唯一入口（可见、每台机器各自维护）。
  可用 ``GYL_FORWARD_CONFIG_FILE``（或 ``GYL_CONFIG_FILE``）显式指向别处覆盖。
  文件不存在即忽略，不影响启动。
- 文件按 mtime/size/inode 检测变更并**自动重载**：改文件即时生效，无需重启进程。
- 目标地址不接受任何请求参数/请求头控制（防 SSRF）；文件同样只接受 GYL_FORWARD_ 前缀键。
- 域开关与 gylapi 侧的 ``GYL_FEATURE_*`` 相互独立：两侧都要打开才会真正切流，
  新服务未开对应 flag 时会返回 404，转发层按策略回退到老实现。

两份配置文件 gyl.env.local / gyl.env.prod 已纳入 git 追踪，由运维直接维护，无 example 模板。
配置目录由 ``GYL_CONFIG_DIR`` 覆盖，默认取代码所在目录的 ``config``。
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

_TRUE = {"1", "true", "yes", "on"}
_PREFIX = "GYL_FORWARD_"
_CONFIG_FILE_ENV = "GYL_FORWARD_CONFIG_FILE"
_SHARED_CONFIG_FILE_ENV = "GYL_CONFIG_FILE"  # 与 gylapi 共用显式路径时兼容
_ENV_SELECTOR = "GYL_ENV"
_DEFAULT_ENV = "local"
_ENV_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
# 项目根 = 本文件(gyl_forward/config.py) 的上一级
_DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
_CONFIG_DIR_ENV = "GYL_CONFIG_DIR"  # 配置目录覆盖（双目录部署时两边指向同一份）

# 进程内缓存：签名 (mtime_ns, size, inode) 一致时直接复用，避免每次请求读磁盘。
_lock = threading.Lock()
_cached_signature: tuple[int, int, int] | None = None
_cached_values: dict[str, str] = {}


def _config_dir() -> Path:
    """配置目录：GYL_CONFIG_DIR 可覆盖，用于双目录部署共用同一份配置。

    部署侧可能把 ``_DEFAULT_CONFIG_DIR`` 直接写成绝对路径字符串（例如双目录部署时
    指向 ``/home/gyl/ns_service/config``），这里统一转成 Path，避免后续 ``/`` 运算
    抛出 ``TypeError: unsupported operand type(s) for /: 'str' and 'str'``。
    """
    raw = os.getenv(_CONFIG_DIR_ENV)
    if raw:
        return Path(raw).expanduser()
    return Path(_DEFAULT_CONFIG_DIR)


def _active_env_path() -> Path:
    """环境标记文件固定路径（永远在配置目录下，与选中环境无关）。"""
    return _config_dir() / "gyl.env.active"


def _env_from_active_file() -> str:
    """从固定路径的环境标记文件读 GYL_ENV（不经过 _config_path，避免循环）。"""
    try:
        lines = _active_env_path().read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return ""
    for raw in lines:
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() != _ENV_SELECTOR:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        return value.strip().lower()
    return ""


def _selected_env() -> str:
    """当前环境名：外部 GYL_ENV > gyl.env.active > local，非法回退 local。"""
    raw = os.getenv(_ENV_SELECTOR, "").strip().lower() or _env_from_active_file()
    return raw if raw and _ENV_NAME_RE.match(raw) else _DEFAULT_ENV


def _config_path() -> Path:
    """显式路径优先（FORWARD > 共享），否则按 GYL_ENV 选环境文件。"""
    for env_name in (_CONFIG_FILE_ENV, _SHARED_CONFIG_FILE_ENV):
        raw = os.getenv(env_name)
        if raw:
            return Path(raw).expanduser()
    return _config_dir() / f"gyl.env.{_selected_env()}"


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _parse_env_file(path: Path) -> dict[str, str]:
    """轻量 KEY=VALUE 解析：支持 # 注释、export 前缀与成对引号；只收 GYL_FORWARD_ 键。"""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key.startswith(_PREFIX):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _file_values() -> dict[str, str]:
    """返回配置文件当前值；文件变更时自动重载，加锁避免并发读到半更新。"""
    path = _config_path()
    signature = _signature(path)
    with _lock:
        global _cached_signature, _cached_values
        if signature is not None and signature == _cached_signature:
            return _cached_values
        # 文件不存在/不可读时清空缓存，确保回滚到代码默认值而非残留旧值。
        _cached_values = _parse_env_file(path) if signature is not None else {}
        _cached_signature = signature
        return _cached_values


def _get(name: str) -> str | None:
    """读取单个配置：环境变量优先，其次配置文件，最后 None（由调用方给默认值）。"""
    raw = os.getenv(name)
    if raw is not None:
        return raw
    return _file_values().get(name)


def _enabled(name: str, default: bool = False) -> bool:
    raw = _get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE


def _positive_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def forwarding_enabled() -> bool:
    """总开关 GYL_FORWARD_ENABLED（默认 false）。"""
    return _enabled("GYL_FORWARD_ENABLED", False)


def domain_enabled(domain: str) -> bool:
    """按域开关 GYL_FORWARD_<DOMAIN>（默认 false）。

    domain 取值见 rules.py：APP_VERSION / DISCHARGE_RISK / SHIFT_CHANGE /
    HOSPITAL_CLASS / PRE_HOSPITAL_SYSTEM / SIGNING / REHAB。
    """
    return _enabled(f"GYL_FORWARD_{domain.upper()}", False)


def target_base_url() -> str:
    """新服务地址，仅来自配置。本地默认 8083，线上须显式设为 6099。"""
    raw = _get("GYL_FORWARD_TARGET")
    return (raw if raw is not None else "http://127.0.0.1:8083").rstrip("/")


def connect_timeout() -> float:
    return _positive_float("GYL_FORWARD_CONNECT_TIMEOUT", 2.0)


def read_timeout() -> float:
    return _positive_float("GYL_FORWARD_READ_TIMEOUT", 30.0)


def fallback_on_connect_error() -> bool:
    """连接阶段失败（确认新服务未处理请求）时回退老实现。"""
    return _enabled("GYL_FORWARD_FALLBACK_ON_CONNECT_ERROR", True)


def fallback_on_404() -> bool:
    """新服务返回 404（路由未注册/flag 未开）时回退老实现。"""
    return _enabled("GYL_FORWARD_FALLBACK_ON_404", True)


def trace_enabled() -> bool:
    """路由决策日志是否提升到 INFO（生产排障用；默认 false 只走 DEBUG）。"""
    return _enabled("GYL_FORWARD_TRACE", False)
