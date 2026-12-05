"""将请求体预解析到 request.state，供同步端点读取。

FastAPI 同步 def 端点无法 await request.json()；此中间件在 ASGI 层读取并缓存 body，
兼容旧 dr_api_response「JSON 数组 → _list；对象 → 原样」的约定。
"""

from __future__ import annotations

import json

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request


class BodyCaptureMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        json_body: object = {}
        if request.headers.get("content-type", "").startswith("application/json"):
            raw = await request.body()
            if raw:
                try:
                    decoded = json.loads(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    decoded = json.loads(raw.decode("gb18030"))
                except json.JSONDecodeError:
                    decoded = {}
                if isinstance(decoded, list):
                    json_body = {"_list": decoded}
                elif isinstance(decoded, dict):
                    json_body = decoded
                else:
                    json_body = {"_raw": decoded}
        request.state.json_body = json_body
        return await call_next(request)
