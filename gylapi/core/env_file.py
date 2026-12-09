"""项目统一配置文件加载器（按环境分文件）。

配置源按环境拆成两份**完整独立**的文件（老系统转发层与新服务共用）：
- ``config/gyl.env.local``：本地开发
- ``config/gyl.env.prod``：线上生产

选中规则（优先级从高到低）：
1. ``GYL_CONFIG_FILE``：显式路径，覆盖环境选择（兼容旧部署 `/etc/gyl/gylapi.env`、
   紧急回滚、测试隔离）。
2. ``GYL_ENV`` 环境变量：外部注入时优先（systemd `Environment=` / shell export），
   用于紧急覆盖，不改文件即可切环境。
3. ``config/gyl.env.active``：固定的环境标记文件（每台机器各自维护，gitignore），
   只有一行 ``GYL_ENV=local|prod``。**这是日常切换环境的唯一入口**，可见、可 review。
   它在任何配置读取之前被读入，因此不存在"写在文件里晚于选文件时机"的问题。
4. 默认 ``config/gyl.env.local``。

环境名只允许 ``[a-z0-9_-]``（1-32 位），非法值回退 local，防止路径穿越。
选中后加载 ``config/gyl.env.<env>``；该文件里的 ``GYL_ENV`` 行仍会注入 os.environ，
供日志与健康检查的 env 字段使用。

本模块在 gylapi 包导入早期被调用，把文件里的 ``GYL_*`` 键值注入
``os.environ``（**不覆盖已存在的环境变量**），于是所有既有的
``os.getenv`` / pydantic-settings 读取点无需改动即可拿到文件值。

优先级：**环境变量 > 配置文件 > 代码默认值**。
- 环境变量已存在时保留原值：部署侧可用 systemd EnvironmentFile 做紧急回滚，
  测试用 monkeypatch.setenv 也照常生效。
- 域开关显式写在 gyl.env.local / gyl.env.prod 里，不再依赖代码隐式默认值。

热重载：文件按 (mtime_ns, size, inode) 检测变更，变化时重新加载。
注意路由是在 create_app() 启动时装配的，feature flag 热改后需重启进程
才会重新注册路由；gyl_forward 侧的转发开关则是每次请求实时读取，即时生效。
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

# 项目根 = 本文件(gylapi/core/env_file.py) 的上三级
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG_DIR = _PROJECT_ROOT / "config"
_CONFIG_DIR_ENV = "GYL_CONFIG_DIR"  # 配置目录覆盖（双目录部署时两边指向同一份）
_DEFAULT_ENV = "local"
_ENV_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_CONFIG_FILE_ENV = "GYL_CONFIG_FILE"  # 显式路径，优先于环境选择
_ENV_SELECTOR = "GYL_ENV"
_PREFIX = "GYL_"

_lock = threading.Lock()
_cached_signature: tuple[int, int, int] | None = None
_cached_keys: set[str] = set()


def _env_from_active_file() -> str:
    """从固定路径的环境标记文件读 GYL_ENV（不经过 config_path，避免循环）。"""
    try:
        lines = active_env_path().read_text(encoding="utf-8").splitlines()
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


def selected_env() -> str:
    """当前环境名：外部 GYL_ENV > gyl.env.active > local，非法回退 local。"""
    raw = os.getenv(_ENV_SELECTOR, "").strip().lower() or _env_from_active_file()
    return raw if raw and _ENV_NAME_RE.match(raw) else _DEFAULT_ENV


def config_dir() -> Path:
    """配置目录：GYL_CONFIG_DIR 可覆盖，用于双目录部署共用同一份配置。

    与 gyl_forward.config._config_dir() 一致：部署侧把默认值写成字符串时也强制转 Path。
    """
    raw = os.getenv(_CONFIG_DIR_ENV)
    if raw:
        return Path(raw).expanduser()
    return Path(_DEFAULT_CONFIG_DIR)


def active_env_path() -> Path:
    """环境标记文件固定路径（永远在配置目录下，与选中环境无关）。"""
    return config_dir() / "gyl.env.active"


def config_path() -> Path:
    """返回当前配置文件路径。

    优先级：GYL_CONFIG_FILE 显式路径 > GYL_CONFIG_DIR/gyl.env.<env> > local。
    """
    raw = os.getenv(_CONFIG_FILE_ENV)
    if raw:
        return Path(raw).expanduser()
    return config_dir() / f"gyl.env.{selected_env()}"


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _parse(path: Path) -> dict[str, str]:
    """轻量 KEY=VALUE 解析：支持 # 注释、export 前缀、成对引号；只收 GYL_ 键。"""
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
        key, value = key.strip(), value.strip()
        if not key.startswith(_PREFIX):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def load_config(force: bool = False) -> dict[str, str]:
    """把配置注入 os.environ（不覆盖已有值），返回本次文件里的全部键值。

    force=True 时忽略签名缓存重新读取（供测试显式调用）。
    """
    global _cached_signature, _cached_keys
    path = config_path()
    signature = _signature(path)
    with _lock:
        if not force and signature is not None and signature == _cached_signature:
            return {}
        values = _parse(path) if signature is not None else {}
        for key, value in values.items():
            # 环境变量优先：只在键不存在时注入，保留部署侧/测试的覆盖能力。
            os.environ.setdefault(key, value)
        _cached_signature = signature
        _cached_keys = set(values)
        return values


def reload_config() -> dict[str, str]:
    """强制重新加载配置文件（不覆盖已注入的环境变量值）。"""
    return load_config(force=True)


def maybe_reload() -> None:
    """按签名检测文件变更并重载；无变更时是廉价的 stat 检查。"""
    signature = _signature(config_path())
    if signature is None or signature != _cached_signature:
        load_config(force=True)
