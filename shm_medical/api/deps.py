"""公共依赖：从 Bearer Token 解析当前登录用户。"""
from typing import Optional

from fastapi import Depends, HTTPException, Header

from ..config import settings
from ..database import db
from ..security import decode_access_token


def is_admin_user(username: str) -> bool:
    return (username or "").strip().lower() in settings.admin_usernames


def _user_out(row: dict) -> dict:
    return {
        "pers_id": row["pers_id"],
        "username": row["username"],
        "pers_name": row["pers_name"],
        "comp_name": row["comp_name"],
        "location": row.get("location"),
        "mobile": row.get("mobile"),
        "is_admin": is_admin_user(row.get("username", "")),
        "created_at": row.get("created_at"),
    }


def get_current_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="未登录或缺少 Token")
    token = authorization.split(" ", 1)[1].strip()
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    row = db.query_one(
        "SELECT * FROM shm_user WHERE username=%s AND status=1",
        (payload["sub"],),
    )
    if not row:
        raise HTTPException(status_code=401, detail="账号不存在或已禁用")
    return _user_out(row)
