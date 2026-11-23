"""JWT 鉴权 + 密码哈希 + 身份证脱敏。"""
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
import jwt
from jwt import InvalidTokenError as JWTError

from .config import settings

# bcrypt 只取前 72 字节
def _pw_bytes(password: str) -> bytes:
    return password.encode("utf-8")[:72]


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_pw_bytes(password), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(_pw_bytes(plain), hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "jti": uuid.uuid4().hex})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")


def decode_access_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
    except JWTError:
        return None


# GB/T 2260 省级行政区代码（大陆身份证前两位）
_ID_PROVINCES = {
    "11", "12", "13", "14", "15", "21", "22", "23", "31", "32", "33", "34",
    "35", "36", "37", "41", "42", "43", "44", "45", "46", "50", "51", "52",
    "53", "54", "61", "62", "63", "64", "65", "71", "81", "82",
}
# GB 11643 MOD 11-2 校验：前 17 位权重
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
# 余数 0~10 对应的校验码
_ID_CHECK_CODES = "10X98765432"


def validate_id_card_detail(id_card: str) -> tuple[bool, str]:
    """按 GB 11643 完整校验 18 位身份证号，返回 (是否合法, 错误原因)。

    校验项：长度/字符、省级地区码、出生日期（含未来日期）、MOD 11-2 校验位。
    """
    value = (id_card or "").strip().upper()
    if len(value) != 18:
        return False, "身份证号必须为 18 位"

    if not re.fullmatch(r"\d{17}[\dX]", value):
        return False, "身份证号前 17 位必须为数字，最后一位为数字或 X"

    # 省级地区码
    if value[:2] not in _ID_PROVINCES:
        return False, "身份证号地区码无效"

    # 出生日期（第 7~14 位 YYYYMMDD）
    birth = value[6:14]
    try:
        birth_date = datetime.strptime(birth, "%Y%m%d").date()
    except ValueError:
        return False, "身份证号出生日期无效"
    today = datetime.now().date()
    if birth_date > today:
        return False, "身份证号出生日期不能晚于今天"
    if birth_date.year < 1900:
        return False, "身份证号出生日期无效"

    # MOD 11-2 校验位
    total = sum(int(value[i]) * _ID_WEIGHTS[i] for i in range(17))
    expected = _ID_CHECK_CODES[total % 11]
    if value[17] != expected:
        return False, "身份证号校验位错误"

    return True, ""


def validate_id_card(id_card: str) -> bool:
    """兼容旧调用：仅返回是否合法。"""
    return validate_id_card_detail(id_card)[0]


def mask_id_card(id_card: str) -> str:
    """身份证脱敏展示。"""
    if not id_card or len(id_card) < 8:
        return id_card or ""
    return f"{id_card[:6]}{'*' * (len(id_card) - 10)}{id_card[-4:]}"
