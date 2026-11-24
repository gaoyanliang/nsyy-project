"""SFTP 文件存储（paramiko）：连接复用 + 失败重试 + 本地缓存兜底，路径安全。

设计要点：
1. 连接复用：全类共享一条 SFTP 通道，避免每次读写都新建 SSH 连接。
   旧实现只 close() 了 sftp 通道、没有关闭 SSHClient，TCP 连接会一直泄漏，
   连接数堆积后 sshd 会直接 reset 新连接（Error reading SSH protocol banner）。
2. 重试：连接失败按 SFTP_RETRIES 次数退避重试；操作失败会重连后重试一次。
3. 兜底：SFTP 不可用时（STORAGE_FALLBACK_LOCAL=true）写入本地缓存并返回 key，
   后续 read/get_path 会命中本地缓存，OCR、查看原图等主流程不被存储故障阻塞。
"""
import os
import re
import time
import uuid
import logging
import tempfile
import threading
from contextlib import contextmanager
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
        self._lock = threading.RLock()
        self._client = None
        self._sftp = None
        self._degraded_logged = False
        self._cooldown_until = 0.0

    # ---------------- 连接管理 ----------------
    def _close_locked(self):
        sftp, client = self._sftp, self._client
        self._sftp = self._client = None
        for obj in (sftp, client):
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:
                pass

    def _alive_locked(self) -> bool:
        if self._sftp is None or self._client is None:
            return False
        try:
            transport = self._client.get_transport()
            channel = self._sftp.get_channel()
            return bool(
                transport
                and transport.is_active()
                and channel is not None
                and not channel.closed
            )
        except Exception:
            return False

    def _connect_once(self, timeout: float):
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        timeout = max(2.0, float(timeout))
        kwargs = dict(
            hostname=settings.SFTP_HOST,
            port=settings.SFTP_PORT,
            username=settings.SFTP_USER,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
        )
        if settings.SFTP_KEY_PATH and Path(settings.SFTP_KEY_PATH).exists():
            kwargs["key_filename"] = settings.SFTP_KEY_PATH
        if settings.SFTP_PASSWORD:
            kwargs["password"] = settings.SFTP_PASSWORD
        client.connect(**kwargs)
        transport = client.get_transport()
        if transport is not None and settings.SFTP_KEEPALIVE > 0:
            transport.set_keepalive(settings.SFTP_KEEPALIVE)
        return client, client.open_sftp()

    def _connect_locked(self):
        if self._alive_locked():
            return self._sftp

        now = time.monotonic()
        if now < self._cooldown_until:
            raise RuntimeError(
                f"SFTP 暂不可用（{self._cooldown_until - now:.0f}s 后自动重试）"
            )

        self._close_locked()
        attempts = max(1, settings.SFTP_RETRIES)
        # 总耗时受 SFTP_TIMEOUT 约束，避免存储故障时请求长时间挂住
        deadline = now + max(3.0, float(settings.SFTP_TIMEOUT))
        last_exc = None
        for i in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            try:
                self._client, self._sftp = self._connect_once(
                    min(float(settings.SFTP_TIMEOUT), remaining)
                )
                if self._degraded_logged:
                    logger.info("SFTP 连接已恢复：%s:%s", settings.SFTP_HOST, settings.SFTP_PORT)
                    self._degraded_logged = False
                return self._sftp
            except Exception as e:
                last_exc = e
                self._close_locked()
                logger.warning("SFTP 连接失败（第 %s/%s 次）：%s", i, attempts, e)
                if i < attempts:
                    time.sleep(min(
                        max(0.0, settings.SFTP_RETRY_DELAY) * i,
                        max(0.0, deadline - time.monotonic()),
                    ))

        # 冷却期内不再重连，直接走降级，避免每次请求都等待超时
        self._cooldown_until = time.monotonic() + max(0, settings.SFTP_FAIL_COOLDOWN)
        raise last_exc if last_exc else RuntimeError("SFTP 连接失败")

    @contextmanager
    def _session(self):
        with self._lock:
            try:
                yield self._connect_locked()
            except Exception:
                self._close_locked()
                raise

    def _with_retry(self, func):
        """执行一次远程操作；失败则重连后重试一次。"""
        attempts = 2
        for i in range(1, attempts + 1):
            try:
                with self._session() as sftp:
                    return func(sftp)
            except Exception as e:
                if i >= attempts:
                    raise
                logger.warning("SFTP 操作失败，准备重连重试：%s", e)

    # ---------------- 路径 ----------------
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

    # ---------------- 缓存 ----------------
    def _write_cache(self, key: str, data: bytes) -> None:
        cache = self._cache_path(key)
        cache.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(cache.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, cache)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
            raise

    # ---------------- 远程操作 ----------------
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

    def _upload(self, key: str, category: str, date_dir: str, data: bytes) -> None:
        remote_path = self._safe_join(key)
        base_dir = f"{self.remote_root}/{category}/{date_dir}"

        def _do(sftp):
            self._mkdirs(sftp, base_dir)
            tmp_path = remote_path + ".part"
            try:
                with sftp.open(tmp_path, "wb") as f:
                    for i in range(0, len(data), 1024 * 1024):
                        f.write(data[i:i + 1024 * 1024])
                sftp.rename(tmp_path, remote_path)
            except Exception:
                try:
                    sftp.remove(tmp_path)
                except Exception:
                    pass
                raise

        self._with_retry(_do)

    # ---------------- 对外接口 ----------------
    def save(self, data: bytes, category: str, filename: str) -> str:
        ext = Path(filename or "").suffix.lower()
        date_dir = datetime.now().strftime("%Y%m%d")
        name = f"{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:12]}{ext}"
        key = f"{category}/{date_dir}/{name}"

        remote_error = None
        try:
            self._upload(key, category, date_dir, data)
        except Exception as e:
            remote_error = e
            if not settings.STORAGE_FALLBACK_LOCAL:
                raise
            if not self._degraded_logged:
                logger.error(
                    "SFTP 上传失败，已降级为本地缓存存储（category=%s）：%s；"
                    "后续读取会走本地缓存，请尽快恢复 SFTP。", category, e,
                )
                self._degraded_logged = True

        try:
            self._write_cache(key, data)
        except Exception as cache_exc:
            if remote_error is not None:
                raise remote_error from cache_exc
            logger.warning("写本地缓存失败（不影响主流程）：%s", cache_exc)
        return key

    def read(self, key: str) -> bytes:
        cache = self._cache_path(key)
        if cache.exists():
            return cache.read_bytes()

        remote_path = self._safe_join(key)
        try:
            data = self._with_retry(lambda sftp: sftp.open(remote_path, "rb").read())
        except Exception as e:
            raise RuntimeError(f"读取文件失败（SFTP 不可用且无本地缓存）：{e}") from e

        try:
            self._write_cache(key, data)
        except Exception as e:
            logger.warning("写本地缓存失败（不影响主流程）：%s", e)
        return data

    def exists(self, key: str) -> bool:
        if self._cache_path(key).exists():
            return True
        remote_path = self._safe_join(key)

        def _do(sftp):
            try:
                sftp.stat(remote_path)
                return True
            except IOError:
                return False

        try:
            return bool(self._with_retry(_do))
        except Exception as e:
            logger.warning("检查远程文件是否存在失败：%s", e)
            return False

    def delete(self, key: str) -> bool:
        deleted = False
        cache = self._cache_path(key)
        if cache.exists():
            try:
                cache.unlink()
                deleted = True
            except Exception as e:
                logger.warning("删除本地缓存失败：%s", e)

        remote_path = self._safe_join(key)
        try:
            def _do(sftp):
                try:
                    sftp.remove(remote_path)
                    return True
                except IOError:
                    return False

            if self._with_retry(_do):
                deleted = True
        except Exception as e:
            logger.warning("删除远程文件失败（忽略）：%s", e)
        return deleted

    def get_path(self, key: str) -> str:
        """确保本地缓存存在后返回缓存路径。"""
        cache = self._cache_path(key)
        if not cache.exists():
            self.read(key)
        return str(cache)

    def backend_name(self) -> str:
        return "sftp"
