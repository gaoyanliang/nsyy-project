"""签名服务异常类型。"""

from __future__ import annotations


class SigningError(RuntimeError):
    """签名能力未启用、缺配置、调用失败或业务返回非成功码。

    ``reason`` 存签名服务返回的纯业务文案（如"用户暂未登录"），供交接班
    前端透出；``code`` 存原业务码。两者都不含 user_id/姓名等隐私字段。
    """

    def __init__(self, message: str, *, code: int | None = None,
                 reason: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason
