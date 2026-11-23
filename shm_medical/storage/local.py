"""本地文件存储：按 category/日期 分目录，UUID 重命名，防路径穿越。"""
import uuid
from datetime import datetime
from pathlib import Path

from .base import StorageBackend
from ..config import settings


class LocalStorage(StorageBackend):
    def __init__(self):
        self.root = settings.storage_root_path
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        root = self.root.resolve()
        if root not in p.parents and p != root:
            raise ValueError("非法文件路径：越界访问")
        return p

    def save(self, data: bytes, category: str, filename: str) -> str:
        ext = Path(filename or "").suffix.lower()
        date_dir = datetime.now().strftime("%Y%m%d")
        name = f"{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:12]}{ext}"
        key = f"{category}/{date_dir}/{name}"
        target = self._safe_path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".part")
        with open(tmp, "wb") as f:
            f.write(data)
        tmp.replace(target)
        return key

    def read(self, key: str) -> bytes:
        with open(self._safe_path(key), "rb") as f:
            return f.read()

    def exists(self, key: str) -> bool:
        return self._safe_path(key).exists()

    def delete(self, key: str) -> bool:
        p = self._safe_path(key)
        if p.exists():
            p.unlink()
            return True
        return False

    def get_path(self, key: str) -> str:
        return str(self._safe_path(key))

    def backend_name(self) -> str:
        return "local"
