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


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Settings:
    """与原有 pydantic Settings 字段保持一致，业务侧无需改动。"""

    def __init__(self):
        self.APP_NAME = _env_str("APP_NAME", "深港医疗融合 主动健康实践基地")
        self.DEBUG = _env_bool("DEBUG", True)
        self.API_PREFIX = _env_str("API_PREFIX", "/mz/shm/api")
        self.SECRET_KEY = _env_str("SECRET_KEY", "change-me")
        self.ACCESS_TOKEN_EXPIRE_MINUTES = _env_int("ACCESS_TOKEN_EXPIRE_MINUTES", 1440)
        self.ADMIN_USERNAMES = _env_str("ADMIN_USERNAMES", "admin")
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
        # 连接与容错：超时/重试/保活，以及 SFTP 不可用时是否降级写本地缓存
        self.SFTP_TIMEOUT = _env_int("SFTP_TIMEOUT", 15)
        self.SFTP_RETRIES = _env_int("SFTP_RETRIES", 3)
        self.SFTP_RETRY_DELAY = _env_float("SFTP_RETRY_DELAY", 0.6)
        self.SFTP_KEEPALIVE = _env_int("SFTP_KEEPALIVE", 30)
        self.SFTP_FAIL_COOLDOWN = _env_int("SFTP_FAIL_COOLDOWN", 20)
        self.STORAGE_FALLBACK_LOCAL = _env_bool("STORAGE_FALLBACK_LOCAL", True)

        self.ALIYUN_API_KEY = _env_str("ALIYUN_API_KEY", "")
        self.ALIYUN_WORKSPACE_ID = _env_str("ALIYUN_WORKSPACE_ID", "")
        self.ALIYUN_ASR_MODEL = _env_str("ALIYUN_ASR_MODEL", "qwen-audio-3.0-realtime-flash")
        self.ALIYUN_ASR_REGION = _env_str("ALIYUN_ASR_REGION", "cn-beijing")
        self.ASR_INSTRUCTIONS = _env_str("ASR_INSTRUCTIONS", "你是一个专业的医疗语音转写助手。")
        # 转写场景只需要文字，输出模态设为 text 可避免模型生成语音回复（12 元/百万 tokens 的音频输出）
        self.ASR_TEXT_ONLY_OUTPUT = _env_bool("ASR_TEXT_ONLY_OUTPUT", True)

        self.DEEPSEEK_API_KEY = _env_str("DEEPSEEK_API_KEY", "")
        self.DEEPSEEK_BASE_URL = _env_str("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        self.DEEPSEEK_MODEL = _env_str("DEEPSEEK_MODEL", "deepseek-flash")
        self.DEEPSEEK_TIMEOUT = _env_int("DEEPSEEK_TIMEOUT", 120)

        # 费用计算（CNY / 百万 tokens，默认按 deepseek-flash 空闲时段价）
        self.DEEPSEEK_PRICE_INPUT_CACHE_HIT = _env_float("DEEPSEEK_PRICE_INPUT_CACHE_HIT", 0.02)
        self.DEEPSEEK_PRICE_INPUT_CACHE_MISS = _env_float("DEEPSEEK_PRICE_INPUT_CACHE_MISS", 1.0)
        self.DEEPSEEK_PRICE_OUTPUT = _env_float("DEEPSEEK_PRICE_OUTPUT", 4.0)
        self.DEEPSEEK_PRICE_PEAK_MULTIPLIER = _env_float("DEEPSEEK_PRICE_PEAK_MULTIPLIER", 2.0)
        self.DEEPSEEK_PRICE_PEAK_ENABLED = _env_bool("DEEPSEEK_PRICE_PEAK_ENABLED", True)

        # Qwen-Audio-3.0-Realtime 按 token 计费（CNY / 百万 tokens）
        self.ASR_PRICE_AUDIO_INPUT_PER_MTOK = _env_float("ASR_PRICE_AUDIO_INPUT_PER_MTOK", 6.0)
        self.ASR_PRICE_TEXT_INPUT_PER_MTOK = _env_float("ASR_PRICE_TEXT_INPUT_PER_MTOK", 1.5)
        self.ASR_PRICE_TEXT_OUTPUT_PER_MTOK = _env_float("ASR_PRICE_TEXT_OUTPUT_PER_MTOK", 4.5)
        self.ASR_PRICE_AUDIO_OUTPUT_PER_MTOK = _env_float("ASR_PRICE_AUDIO_OUTPUT_PER_MTOK", 12.0)
        # 上游未返回 usage 时的估算：音频每秒 token 数 / 文本字符转 token
        # 实测 qwen-audio-3.0-realtime-flash 约 25 tokens/秒（85 tokens ≈ 3.2 秒）
        self.ASR_AUDIO_TOKENS_PER_SECOND = _env_float("ASR_AUDIO_TOKENS_PER_SECOND", 25.0)
        self.ASR_TEXT_CHARS_PER_TOKEN = _env_float("ASR_TEXT_CHARS_PER_TOKEN", 1.5)
        self.USAGE_CURRENCY = _env_str("USAGE_CURRENCY", "CNY")

    @property
    def admin_usernames(self) -> set:
        return {
            name.strip().lower()
            for name in (self.ADMIN_USERNAMES or "").split(",")
            if name.strip()
        }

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
