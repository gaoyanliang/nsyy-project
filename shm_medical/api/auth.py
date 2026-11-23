"""登录注册：账号绑定公司（comp_name 存用户表），JWT 鉴权。"""
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Depends

from ..database import db
from ..security import hash_password, verify_password, create_access_token
from ..password_crypto import decrypt_password, get_public_key_info
from ..schemas import RegisterRequest, LoginRequest, TokenResponse, UserOut
from .deps import get_current_user, _user_out

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["认证"])


@router.get("/public-key", summary="获取登录密码加密公钥")
def public_key():
    return get_public_key_info()


def _decrypt_or_400(encrypted: str) -> str:
    try:
        return decrypt_password(encrypted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/register", response_model=UserOut, summary="注册（账号绑定公司）")
def register(req: RegisterRequest):
    username = req.username.strip()
    password = _decrypt_or_400(req.password_encrypted)
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="密码至少 6 位")
    if len(password) > 72:
        raise HTTPException(status_code=400, detail="密码不能超过 72 位")
    if db.query_one("SELECT 1 FROM shm_user WHERE username=%s", (username,)):
        raise HTTPException(status_code=400, detail="账号已存在")
    if req.mobile and not req.mobile.replace("-", "").replace(" ", "").isdigit():
        raise HTTPException(status_code=400, detail="手机号格式不正确")

    pers_id = f"P{uuid.uuid4().hex[:10].upper()}"
    try:
        db.execute(
            """INSERT INTO shm_user (pers_id, username, password, pers_name, comp_name, location, mobile)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (
                pers_id,
                username,
                hash_password(password),
                req.pers_name.strip(),
                req.comp_name.strip(),
                (req.location or "").strip() or None,
                (req.mobile or "").strip() or None,
            ),
        )
    except Exception as e:
        logger.exception("注册失败")
        raise HTTPException(status_code=500, detail=f"注册失败：{e}")

    return UserOut(
        pers_id=pers_id,
        username=username,
        pers_name=req.pers_name.strip(),
        comp_name=req.comp_name.strip(),
        location=req.location,
        mobile=req.mobile,
        created_at=datetime.now(),
    )


@router.post("/login", response_model=TokenResponse, summary="登录")
def login(req: LoginRequest):
    password = _decrypt_or_400(req.password_encrypted)
    row = db.query_one("SELECT * FROM shm_user WHERE username=%s", (req.username.strip(),))
    if not row or not verify_password(password, row["password"]):
        raise HTTPException(status_code=401, detail="账号或密码错误")
    if not row.get("status"):
        raise HTTPException(status_code=403, detail="账号已禁用")
    token = create_access_token({"sub": row["username"], "pers_id": row["pers_id"], "comp_name": row["comp_name"]})
    return TokenResponse(access_token=token, user=_user_out(row))


@router.get("/me", response_model=UserOut, summary="当前用户信息")
def me(current_user: dict = Depends(get_current_user)):
    return UserOut(**current_user)
