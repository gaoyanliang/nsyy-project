"""登录密码 RSA 加密：浏览器用公钥加密，后端用私钥解密。

- 私钥首次启动时自动生成，保存到 PASSWORD_RSA_KEY_PATH（默认 keys/password_rsa_private.pem）
- 公钥通过 /auth/public-key 下发给前端
- 加密算法：RSA PKCS#1 v1.5（与前端 jsencrypt 兼容）
"""
import base64
import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .config import settings

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_init_lock = threading.Lock()
_private_key: Optional[rsa.RSAPrivateKey] = None
_public_pem: Optional[str] = None
_key_id: Optional[str] = None
_MAX_CIPHERTEXT_LEN = 4096


def _lock_file(file_obj) -> None:
    if fcntl:
        fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX)


def _unlock_file(file_obj) -> None:
    if fcntl:
        fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)


def _read_private_key(path: Path) -> rsa.RSAPrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise RuntimeError("密码 RSA 私钥格式不正确，请删除后重新生成")
    return key


def _write_private_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(pem)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def _load_or_create_private_key() -> rsa.RSAPrivateKey:
    path = settings.password_rsa_key_path
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")

    # 多进程同时首次启动时，用文件锁保证只生成一份私钥
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        _lock_file(lock_file)
        try:
            if path.exists():
                return _read_private_key(path)
            logger.info("生成登录密码 RSA 私钥：%s", path)
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            _write_private_key(path, key)
            return key
        finally:
            _unlock_file(lock_file)


def _ensure_keys() -> None:
    global _private_key, _public_pem, _key_id
    if _private_key is not None and _public_pem is not None:
        return
    with _init_lock:
        if _private_key is None:
            _private_key = _load_or_create_private_key()
        if _public_pem is None:
            _public_pem = _private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode("ascii")
            _key_id = hashlib.sha256(_public_pem.encode("ascii")).hexdigest()[:16]


def get_public_key_info() -> dict:
    """返回给前端的公钥信息。"""
    _ensure_keys()
    return {
        "key_id": _key_id,
        "algorithm": "RSA-PKCS1v15",
        "public_key": _public_pem,
    }


def decrypt_password(encrypted: str) -> str:
    """解密前端提交的 Base64 密码密文，失败时抛出 ValueError。"""
    value = (encrypted or "").strip()
    if not value:
        raise ValueError("密码不能为空")
    if len(value) > _MAX_CIPHERTEXT_LEN:
        raise ValueError("密码密文过长")

    try:
        ciphertext = base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ValueError("密码密文格式错误") from exc

    _ensure_keys()
    try:
        plain = _private_key.decrypt(ciphertext, padding.PKCS1v15())
    except Exception as exc:
        logger.warning("登录密码 RSA 解密失败：%s", exc)
        raise ValueError("密码解密失败，请刷新页面后重试") from exc

    try:
        password = plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("密码解密失败") from exc
    if not password:
        raise ValueError("密码不能为空")
    return password
