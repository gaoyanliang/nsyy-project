"""存储后端工厂：根据 STORAGE_BACKEND 配置选择实现。"""
import logging
from typing import Optional

from .base import StorageBackend
from ..config import settings

logger = logging.getLogger(__name__)

_instance: Optional[StorageBackend] = None


def get_storage() -> StorageBackend:
    global _instance
    if _instance is None:
        backend = settings.STORAGE_BACKEND.lower()
        if backend == "sftp":
            from .sftp import SFTPStorage
            _instance = SFTPStorage()
        else:
            from .local import LocalStorage
            _instance = LocalStorage()
        logger.info(f"文件存储后端：{_instance.backend_name()}")
    return _instance
