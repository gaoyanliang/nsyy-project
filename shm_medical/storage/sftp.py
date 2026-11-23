"""SFTP 文件存储（paramiko）：原子写入 + 本地缓存 + 路径安全，参考 outpatient_queue 实现。"""
import os
import re
import uuid
import logging
import tempfile
from datetime import datetime
from pathlib import Path

import paramiko

from .base import StorageBackend
from ..config import settings

logger = logging.getLogger(__name__)

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5.]+$")


class SFTPStorage(StorageBackend):
    """SFTP 后端：写文件走 .part 临时文件 + rename 原子提交；读文件先查本地缓存。"""

    def __init__(self):
        self.cache_root = settings.sftp_cache_path
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.remote_root = settings.SFTP_ROOT.rstrip("/")

    def _connect(self):
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = dict(
            hostname=settings.SFTP_HOST,
            port=settings.SFTP_PORT,
            username=settings.SFTP_USER,
            timeout=15,
            banner_timeout=15,
            auth_timeout=15,
        )
        if settings.SFTP_KEY_PATH and Path(settings.SFTP_KEY_PATH).exists():
            kwargs["key_filename"] = settings.SFTP_KEY_PATH
        if settings.SFTP_PASSWORD:
            kwargs["password"] = settings.SFTP_PASSWORD
        client.connect(**kwargs)
        return client.open_sftp()

    def _safe_join(self, key: str) -> str:
        """校验 key 各段，防止 ../ 越界。"""
        parts = [p for p in key.split("/") if p]
        if not parts:
            raise ValueError("非法文件路径：空路径")
        for p in parts:
            if p in (".", "..") or not _SAFE_SEGMENT.match(p):
                raise ValueError(f"非法文件路径片段：{p}")
        return f"{self.remote_root}/{ '/'.join(parts) }"

    def _cache_path(self, key: str) -> Path:
        p = (self.cache_root / key).resolve()
        root = self.cache_root.resolve()
        if root not in p.parents and p != root:
            raise ValueError("非法缓存路径：越界访问")
        return p

    def save(self, data: bytes, category: str, filename: str) -> str:
        ext = Path(filename or "").suffix.lower()
        date_dir = datetime.now().strftime("%Y%m%d")
        name = f"{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:12]}{ext}"
        key = f"{category}/{date_dir}/{name}"
        remote_path = self._safe_join(key)
        sftp = self._connect()
        try:
            self._mkdirs(sftp, f"{self.remote_root}/{category}/{date_dir}")
            tmp_path = remote_path + ".part"
            with sftp.open(tmp_path, "wb") as f:
                for i in range(0, len(data), 1024 * 1024):
                    f.write(data[i:i + 1024 * 1024])
            sftp.rename(tmp_path, remote_path)
        except Exception:
            try:
                sftp.remove(remote_path + ".part")
            except Exception:
                pass
            raise
        finally:
            sftp.close()
        # 同步写本地缓存一份，读/播放优先走缓存
        try:
            cache = self._cache_path(key)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
        except Exception as e:
            logger.warning(f"写本地缓存失败（不影响主流程）：{e}")
        return key

    def _mkdirs(self, sftp, path: str):
        """逐层创建 SFTP 目录。"""
        parts = path.replace(self.remote_root, "").strip("/").split("/")
        current = self.remote_root
        for part in parts:
            if not part:
                continue
            current = f"{current}/{part}"
            try:
                sftp.stat(current)
            except IOError:
                sftp.mkdir(current)

    def read(self, key: str) -> bytes:
        cache = self._cache_path(key)
        if cache.exists():
            return cache.read_bytes()
        sftp = self._connect()
        try:
            data = sftp.open(self._safe_join(key), "rb").read()
            cache.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(cache.parent))
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, cache)
            except Exception:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
            return data
        finally:
            sftp.close()

    def exists(self, key: str) -> bool:
        if self._cache_path(key).exists():
            return True
        sftp = self._connect()
        try:
            sftp.stat(self._safe_join(key))
            return True
        except IOError:
            return False
        finally:
            sftp.close()

    def delete(self, key: str) -> bool:
        deleted = False
        cache = self._cache_path(key)
        if cache.exists():
            cache.unlink()
            deleted = True
        sftp = self._connect()
        try:
            sftp.remove(self._safe_join(key))
            deleted = True
        except IOError:
            pass
        finally:
            sftp.close()
        return deleted

    def get_path(self, key: str) -> str:
        """确保本地缓存存在后返回缓存路径。"""
        cache = self._cache_path(key)
        if not cache.exists():
            self.read(key)
        return str(cache)

    def backend_name(self) -> str:
        return "sftp"
