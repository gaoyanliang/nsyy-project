"""通用文件存储：local / sftp 双后端，业务层无感。"""
from .factory import get_storage

__all__ = ["get_storage"]
