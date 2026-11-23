"""存储后端抽象基类。"""
from abc import ABC, abstractmethod


class StorageBackend(ABC):
    @abstractmethod
    def save(self, data: bytes, category: str, filename: str) -> str:
        """保存文件，返回 storage key（相对路径），业务侧只存 key。"""
        ...

    @abstractmethod
    def read(self, key: str) -> bytes:
        """读取文件全部内容。"""
        ...

    @abstractmethod
    def exists(self, key: str) -> bool:
        ...

    @abstractmethod
    def delete(self, key: str) -> bool:
        ...

    @abstractmethod
    def get_path(self, key: str) -> str:
        """返回可用于本地读取的路径（播放/下载用）。"""
        ...

    @abstractmethod
    def backend_name(self) -> str:
        ...
