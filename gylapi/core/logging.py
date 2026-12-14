"""GYL 服务结构化日志配置。

设计要点：
- 统一 JSON 行格式，字段可被 ELK / Loki / 腾讯云 CLS 直接索引。
- request_id 从 contextvars 自动注入，业务侧无需手工传参。
- 多 worker / 多进程下文件轮转安全；业务日志只写 gylapi.log，**不再写 stdout**，
  让 gylapi-stdout.log 只承载进程级输出（启动/崩溃/traceback），两个文件不重复。
  需要 stdout 的场景（容器/本地调试）用 GYL_LOG_STDOUT=on 显式打开。
- extra 中的敏感字段自动脱敏，禁止把明文口令写入日志。

环境变量：
    GYL_LOG_LEVEL          日志级别，默认 INFO
    GYL_LOG_DIR            日志文件目录，默认 /var/log/gylapi（本地开发可改）
    GYL_LOG_FILE           日志文件名，默认 gylapi.log
    GYL_LOG_MAX_BYTES      单文件轮转阈值，默认 52428800 (50MB)
    GYL_LOG_BACKUPS        保留轮转文件数，默认 10
    GYL_LOG_CONSOLE_FORMAT 控制台格式 text/json，默认 text（人眼可读）
    GYL_LOG_FILE_FORMAT    文件格式 json/text，默认 json（机器可索引）
    GYL_LOG_STDOUT         是否把业务日志也写 stdout：off(默认)/on；默认关闭以与
                           gylapi-stdout.log 职责分离，开启则两份文件重复
    GYL_LOG_COMPACT        JSON 精简：on(默认) 省去 logger/service/host/message 等固定字段；
                           WARNING+ 仍保留 module/func/line 便于排障。off 恢复全字段
    GYL_LOG_ACCESS_BODY    访问日志是否打印入参：on(默认)/off（middleware 读取）
    GYL_SERVICE_NAME       服务名字段，默认 gylapi

JSON 固定字段只留 ts/level/event：request_id/env/pid/client_ip/user_agent 不再逐行打印
（env 改由 gunicorn 启动日志打印一次）。ts 为本地时间 YYYY-MM-DD HH:MM:SS。

兼容：旧的 GYL_LOG_JSON=false 会同时降级为 text；新键显式存在时以新键为准。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .context import get_request_id

try:
    from concurrent_log_handler import ConcurrentRotatingFileHandler
except ImportError:  # pragma: no cover - 生产依赖锁中已包含
    ConcurrentRotatingFileHandler = None  # type: ignore[assignment]

_SENSITIVE_KEYS = {
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "authorization",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "id_card",
    "idcard",
    "phone",
    "mobile",
}

_RESERVED_LOGRECORD_KEYS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
    "message",
    "asctime",
    "gyl_request_id",
    "color_message",
    "event",
}


def _sanitize(value: Any, depth: int = 0) -> Any:
    """递归脱敏 extra 中的敏感键值，深度限制避免循环/超长结构。"""
    if depth > 6:
        return "<truncated>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                result[str(key)] = "***"
            else:
                result[str(key)] = _sanitize(item, depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(item, depth + 1) for item in value]
    return value


_EVENT_TOKEN = re.compile(r"^([a-z][a-z0-9_]*)(?:\s|=)")
_FORMAT_ALIASES = {"json": "json", "text": "text", "plain": "text"}
_TEXT_FIELD_PRIORITY = (
    "event",
    "status",
    "duration_ms",
    "method",
    "path",
    "route",
    "domain",
    "reason",
    "code",
    "count",
    "request_id",
    "client_ip",
)


def _normalize_format(raw: str | None, default: str) -> str:
    if not raw:
        return default
    return _FORMAT_ALIASES.get(raw.strip().lower(), default)


def _event_of(record: logging.LogRecord) -> str:
    explicit = getattr(record, "event", None)
    if explicit:
        return str(explicit)
    match = _EVENT_TOKEN.match(record.getMessage())
    return match.group(1) if match else ""


def _compact(value: Any, limit: int = 160) -> str:
    """把结构化字段压成单行，长文本截断，避免日志被 SQL/UA 撑爆。"""
    if isinstance(value, (dict, list, tuple, set)):
        text = json.dumps(_sanitize(value), ensure_ascii=False, default=str)
    else:
        text = str(_sanitize(value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _short_logger(name: str) -> str:
    for prefix in ("gylapi.", "gyl_forward."):
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _enabled_flag(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() not in {"off", "false", "0", "no"}


@dataclass(frozen=True)
class LogConfig:
    level: str = "INFO"
    log_dir: str = "/var/log/gylapi"
    log_file: str = "gylapi.log"
    max_bytes: int = 50 * 1024 * 1024
    backups: int = 10
    console_format: str = "text"
    file_format: str = "json"
    stdout: bool = False
    compact: bool = True
    service_name: str = "gylapi"
    env: str = "unknown"

    @classmethod
    def from_env(cls) -> "LogConfig":
        legacy = os.getenv("GYL_LOG_JSON")
        legacy_format = None
        if legacy is not None:
            legacy_format = "text" if legacy.strip().lower() in {"0", "false", "no", "off"} else "json"
        return cls(
            level=os.getenv("GYL_LOG_LEVEL", "INFO").upper(),
            log_dir=os.getenv("GYL_LOG_DIR", "/var/log/gylapi"),
            log_file=os.getenv("GYL_LOG_FILE", "gylapi.log"),
            max_bytes=int(os.getenv("GYL_LOG_MAX_BYTES", str(50 * 1024 * 1024))),
            backups=int(os.getenv("GYL_LOG_BACKUPS", "10")),
            stdout=_enabled_flag(os.getenv("GYL_LOG_STDOUT"), False),
            console_format=_normalize_format(
                os.getenv("GYL_LOG_CONSOLE_FORMAT"), legacy_format or "text"
            ),
            file_format=_normalize_format(
                os.getenv("GYL_LOG_FILE_FORMAT"), legacy_format or "json"
            ),
            compact=_enabled_flag(os.getenv("GYL_LOG_COMPACT"), True),
            service_name=os.getenv("GYL_SERVICE_NAME", "gylapi"),
            env=os.getenv("GYL_ENV", "unknown"),
        )


class JsonFormatter(logging.Formatter):
    """输出单行 JSON，字段固定且可扩展。"""

    def __init__(self, config: LogConfig, hostname: str) -> None:
        super().__init__()
        self._config = config
        self._hostname = hostname

    def format(self, record: logging.LogRecord) -> str:
        # 固定字段只留 ts/level/event：request_id/env/pid 每行重复且价值低，
        # env 由 gunicorn 启动日志打印一次，request_id 仍保留在响应头 X-Request-Id。
        # WARNING+ 才带代码定位字段。
        compact = self._config.compact
        local_ts = datetime.fromtimestamp(record.created).astimezone()
        payload: dict[str, Any] = {
            "ts": local_ts.strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "event": _event_of(record) or "log",
        }
        if not compact:
            payload.update(
                {
                    "logger": record.name,
                    "message": record.getMessage(),
                    "service": self._config.service_name,
                    "host": self._hostname,
                }
            )
        if not compact or record.levelno >= logging.WARNING:
            payload.update(
                {
                    "module": record.module,
                    "func": record.funcName,
                    "line": record.lineno,
                }
            )

        for key, value in record.__dict__.items():
            if key not in _RESERVED_LOGRECORD_KEYS and not key.startswith("_"):
                if str(key).lower() in _SENSITIVE_KEYS:
                    payload[str(key)] = "***"
                else:
                    payload[str(key)] = _sanitize(value)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """控制台/本地调试用的紧凑可读格式。

    形如：
       2026-12-02 18:09:34.123 INFO  access               [req-42] http_access status=200 duration_ms=12.34 method=GET path=/health/liveness
    """

    def __init__(self, config: LogConfig) -> None:
        super().__init__()
        self._config = config

    def format(self, record: logging.LogRecord) -> str:
        local_ts = datetime.fromtimestamp(record.created).astimezone()
        timestamp = f"{local_ts:%Y-%m-%d %H:%M:%S}.{int(record.msecs):03d}"
        request_id = getattr(record, "gyl_request_id", "") or get_request_id() or "-"
        message = record.getMessage()
        event = _event_of(record)
        logger_name = _short_logger(record.name)

        head = f"{timestamp} {record.levelname:<5} {logger_name:<20} [{request_id}]"
        if event:
            head += f" {event}"
            # event 已在 head 展示，message 里同一前缀不必重复两遍。
            if message == event:
                message = ""
            elif message.startswith(event + " "):
                message = message[len(event) :].lstrip()
            elif message.startswith(event + "="):
                message = message[len(event) + 1 :]

        fields: list[tuple[str, str]] = []
        for key, value in record.__dict__.items():
            if key in _RESERVED_LOGRECORD_KEYS or key.startswith("_"):
                continue
            # message 里已经写成 key=value 时不再重复追加。
            if f"{key}=" in message:
                continue
            if str(key).lower() in _SENSITIVE_KEYS:
                fields.append((str(key), "***"))
            elif key == "params":
                # 入参放行更长的展示上限，避免被 160 字符上限截得看不清。
                fields.append((str(key), _compact(value, limit=800)))
            else:
                fields.append((str(key), _compact(value)))
        fields.sort(
            key=lambda item: (
                _TEXT_FIELD_PRIORITY.index(item[0])
                if item[0] in _TEXT_FIELD_PRIORITY
                else len(_TEXT_FIELD_PRIORITY),
                item[0],
            )
        )
        suffix = " " + " ".join(f"{key}={value}" for key, value in fields) if fields else ""
        line = f"{head} {message}{suffix}" if message else f"{head}{suffix}"

        if record.exc_info:
            trace = self.formatException(record.exc_info)
            line += "\n" + "\n".join("    " + part for part in trace.splitlines())
        if record.stack_info:
            stack = self.formatStack(record.stack_info)
            line += "\n" + "\n".join("    " + part for part in stack.splitlines())
        return line


def _build_formatter(
    name: str, config: LogConfig, hostname: str
) -> logging.Formatter:
    if name == "json":
        return JsonFormatter(config, hostname)
    return TextFormatter(config)


_configured = False


def configure_logging(config: LogConfig | None = None) -> LogConfig:
    """配置 root logger，幂等。返回生效配置。"""
    global _configured
    if _configured:
        return config or LogConfig.from_env()

    config = config or LogConfig.from_env()
    level = getattr(logging, config.level, logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    hostname = socket.gethostname()
    console_formatter = _build_formatter(config.console_format, config, hostname)
    file_formatter = (
        console_formatter
        if config.file_format == config.console_format
        else _build_formatter(config.file_format, config, hostname)
    )

    # 默认不挂 stdout：业务日志只进 gylapi.log，gylapi-stdout.log 专用于
    # gunicorn 启动/崩溃、未捕获 traceback 等进程级输出，两文件不重复。
    # 只有显式 GYL_LOG_STDOUT=on 时才同时写 stdout（容器/本地调试场景）。
    if config.stdout:
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setFormatter(console_formatter)
        root.addHandler(stdout_handler)

    log_path = Path(config.log_dir) / config.log_file
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if ConcurrentRotatingFileHandler is not None:
            file_handler: logging.Handler = ConcurrentRotatingFileHandler(
                filename=str(log_path),
                maxBytes=config.max_bytes,
                backupCount=config.backups,
                encoding="utf-8",
            )
        else:
            from logging.handlers import RotatingFileHandler

            file_handler = RotatingFileHandler(
                filename=str(log_path),
                maxBytes=config.max_bytes,
                backupCount=config.backups,
                encoding="utf-8",
            )
        file_handler.setFormatter(file_formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        # 文件日志不可用时不能让服务静默失去日志：兜底挂 stderr，
        # 保证告警至少在 gylapi-stdout.log 里可见（不阻断启动）。
        if not config.stdout:
            fallback = logging.StreamHandler(sys.stderr)
            fallback.setFormatter(console_formatter)
            root.addHandler(fallback)
        root.warning("gyl_log_file_unavailable path=%s error=%s", log_path, exc)

    # 降低第三方库噪声，避免访问日志淹没业务日志。
    # uvicorn.access 由本服务的访问日志中间件替代；uvicorn.error 保留并走 JSON root。
    for noisy in ("uvicorn.access", "multipart", "urllib3", "httpx"):
        logging.getLogger(noisy).propagate = False

    _configured = True
    return config


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


# 浏览器 / DevTools 自动发出的调试探测请求，与业务无关且必然 404。
# - Chrome 打开 DevTools 时探测 com.chrome.devtools.json 集成配置
# - DevTools 的 Sources 面板会尝试拉取 CSS / JS source map（*.map）
# 这类请求只污染 failure 日志，统一在日志入口过滤；状态码与指标统计照常。
_IGNORED_PROBE_PATHS = frozenset(
    {"/.well-known/appspecific/com.chrome.devtools.json"}
)


def is_ignored_probe_path(path: str) -> bool:
    """是否浏览器/DevTools 自动探测路径（这类 404 不记访问日志与 http_error）。"""
    if not path:
        return False
    return path in _IGNORED_PROBE_PATHS or path.endswith(".map")
