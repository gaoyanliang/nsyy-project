"""全局配置：读取 shm_medical/.env，不依赖 pydantic-settings / python-dotenv。

服务器环境（Python 3.12）未安装 pydantic-settings，因此这里用标准库
自行加载 .env，保持与原配置完全相同的字段和默认值。
"""
import os
from pathlib import Path

# 迁移到 nsyy-project 后，配置与存储目录均以本包目录为基准
BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    """把 .env 中的键值写入 os.environ；已存在的环境变量优先，不覆盖。"""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ[key] = value


_load_env_file(BASE_DIR / ".env")


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class Settings:
    """与原有 pydantic Settings 字段保持一致，业务侧无需改动。"""

    def __init__(self):
        self.APP_NAME = _env_str("APP_NAME", "深港医疗融合 主动健康实践基地")
        self.DEBUG = _env_bool("DEBUG", True)
        self.API_PREFIX = _env_str("API_PREFIX", "/mz/shm/api")
        self.SECRET_KEY = _env_str("SECRET_KEY", "change-me")
        self.ACCESS_TOKEN_EXPIRE_MINUTES = _env_int("ACCESS_TOKEN_EXPIRE_MINUTES", 1440)
        self.PASSWORD_RSA_KEY_PATH = _env_str(
            "PASSWORD_RSA_KEY_PATH", "./keys/password_rsa_private.pem"
        )

        self.MYSQL_HOST = _env_str("MYSQL_HOST", "127.0.0.1")
        self.MYSQL_PORT = _env_int("MYSQL_PORT", 3306)
        self.MYSQL_USER = _env_str("MYSQL_USER", "gyl")
        self.MYSQL_PASSWORD = _env_str("MYSQL_PASSWORD", "123456")
        self.MYSQL_DATABASE = _env_str("MYSQL_DATABASE", "nsyy_gyl")
        self.MYSQL_POOL_SIZE = _env_int("MYSQL_POOL_SIZE", 10)
        self.MYSQL_POOL_MAX_OVERFLOW = _env_int("MYSQL_POOL_MAX_OVERFLOW", 20)

        self.REDIS_HOST = _env_str("REDIS_HOST", "127.0.0.1")
        self.REDIS_PORT = _env_int("REDIS_PORT", 6379)
        self.REDIS_DB = _env_int("REDIS_DB", 0)
        self.REDIS_PASSWORD = _env_str("REDIS_PASSWORD", "")
        self.REDIS_PREFIX = _env_str("REDIS_PREFIX", "shm_medical:")

        self.STORAGE_BACKEND = _env_str("STORAGE_BACKEND", "local")  # local | sftp
        self.LOCAL_STORAGE_ROOT = _env_str("LOCAL_STORAGE_ROOT", "./storage_data")
        self.STORAGE_URL_PREFIX = _env_str("STORAGE_URL_PREFIX", "/files")

        self.SFTP_HOST = _env_str("SFTP_HOST", "")
        self.SFTP_PORT = _env_int("SFTP_PORT", 22)
        self.SFTP_USER = _env_str("SFTP_USER", "")
        self.SFTP_PASSWORD = _env_str("SFTP_PASSWORD", "")
        self.SFTP_KEY_PATH = _env_str("SFTP_KEY_PATH", "")
        self.SFTP_ROOT = _env_str("SFTP_ROOT", "/uploads")
        self.SFTP_LOCAL_CACHE = _env_str("SFTP_LOCAL_CACHE", "./sftp_cache")

        self.ALIYUN_API_KEY = _env_str("ALIYUN_API_KEY", "")
        self.ALIYUN_WORKSPACE_ID = _env_str("ALIYUN_WORKSPACE_ID", "")
        self.ALIYUN_ASR_MODEL = _env_str("ALIYUN_ASR_MODEL", "qwen-audio-3.0-realtime-flash")
        self.ALIYUN_ASR_REGION = _env_str("ALIYUN_ASR_REGION", "cn-beijing")
        self.ASR_INSTRUCTIONS = _env_str("ASR_INSTRUCTIONS", "你是一个专业的医疗语音转写助手。")

        self.DEEPSEEK_API_KEY = _env_str("DEEPSEEK_API_KEY", "")
        self.DEEPSEEK_BASE_URL = _env_str("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        self.DEEPSEEK_MODEL = _env_str("DEEPSEEK_MODEL", "deepseek-flash")
        self.DEEPSEEK_TIMEOUT = _env_int("DEEPSEEK_TIMEOUT", 120)

    @property
    def password_rsa_key_path(self) -> Path:
        p = Path(self.PASSWORD_RSA_KEY_PATH)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def storage_root_path(self) -> Path:
        p = Path(self.LOCAL_STORAGE_ROOT)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def sftp_cache_path(self) -> Path:
        p = Path(self.SFTP_LOCAL_CACHE)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def asr_ws_url(self) -> str:
        return (
            f"wss://{self.ALIYUN_WORKSPACE_ID}.{self.ALIYUN_ASR_REGION}.maas.aliyuncs.com"
            f"/api-ws/v1/realtime?model={self.ALIYUN_ASR_MODEL}"
        )


settings = Settings()
