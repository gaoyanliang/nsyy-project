"""请求级上下文，基于 contextvars，兼容 FastAPI 异步多 worker。"""

from contextvars import ContextVar, Token
from uuid import uuid4

_request_id_var: ContextVar[str] = ContextVar("gyl_request_id", default="")
# 当前请求路径，供业务日志（如脱敏后的异常文案）标注是哪个接口，便于排查。
_current_path_var: ContextVar[str] = ContextVar("gyl_current_path", default="")


def new_request_id() -> str:
    """生成新的 request_id。"""
    return uuid4().hex


def set_request_id(request_id: str) -> Token[str]:
    """设置 request_id 并返回 token，必须在请求结束时 reset。"""
    return _request_id_var.set(request_id)


def get_request_id() -> str:
    return _request_id_var.get()


def reset_request_id(token: Token[str]) -> None:
    _request_id_var.reset(token)


def set_current_path(path: str) -> Token[str]:
    """设置当前请求路径并返回 token，必须在请求结束时 reset。"""
    return _current_path_var.set(path)


def get_current_path() -> str:
    return _current_path_var.get()


def reset_current_path(token: Token[str]) -> None:
    _current_path_var.reset(token)
