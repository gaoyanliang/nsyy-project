"""签名服务配置读取：把 GYL_SIGNING_* 聚合成不可变配置对象。

设计约束：
- 模块级不保存可变状态；每次调用 :func:`get_signing_config` 从 Settings 构造新对象。
- 凭据只在需要时解包，日志/异常不得打印 SecretStr 内容。
- 未启用 GYL_SIGN_ENABLED 时，任何签名操作都在 service 层抛 SigningError。
"""

from __future__ import annotations

from dataclasses import dataclass

from ...core.config import Settings, get_settings


@dataclass(frozen=True)
class SigningConfig:
    """一次签名调用所需的全部外部配置（不可变，多 worker 共享安全）。"""

    enabled: bool
    private_key: str
    app_id: int
    ts_wsdl: str
    cipher_wsdl: str
    yun_base_url: str
    hand_base_url: str
    receive_url: str
    pdf_cache_dir: str
    ts_app_name: str
    ts_app_pw: str
    cipher_app_name: str
    cipher_app_pw: str
    cipher_container: str
    seal_api_key: str
    seal_api_secret: str
    hand_api_key: str
    hand_api_secret: str
    ca_base64: str
    verify_ssl: bool
    timeout: int

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "SigningConfig":
        settings = settings or get_settings()
        return cls(
            enabled=settings.sign_enabled,
            private_key=settings.sign_private_key.get_secret_value(),
            app_id=settings.sign_app_id,
            ts_wsdl=settings.signing_ts_wsdl,
            cipher_wsdl=settings.signing_cipher_wsdl,
            yun_base_url=settings.signing_yun_base_url,
            hand_base_url=settings.signing_hand_base_url,
            receive_url=settings.signing_receive_url,
            pdf_cache_dir=settings.signing_pdf_cache_dir,
            ts_app_name=settings.signing_ts_app_name,
            ts_app_pw=settings.signing_ts_app_pw.get_secret_value(),
            cipher_app_name=settings.signing_cipher_app_name,
            cipher_app_pw=settings.signing_cipher_app_pw.get_secret_value(),
            cipher_container=settings.signing_cipher_container,
            seal_api_key=settings.signing_seal_api_key,
            seal_api_secret=settings.signing_seal_api_secret.get_secret_value(),
            hand_api_key=settings.signing_hand_api_key,
            hand_api_secret=settings.signing_hand_api_secret.get_secret_value(),
            ca_base64=settings.signing_ca_base64,
            verify_ssl=settings.signing_verify_ssl,
            timeout=settings.signing_timeout,
        )


def require(value: str, name: str) -> str:
    """必填配置校验：空值抛错，错误信息只含配置项名不含值。"""
    if not value:
        raise ValueError(f"未配置签名服务项 {name}")
    if "__GYL_BASE_URL__" in value:
        raise ValueError(f"签名服务项 {name} 仍含未替换的占位符 __GYL_BASE_URL__")
    return value


def get_signing_config(settings: Settings | None = None) -> SigningConfig:
    config = SigningConfig.from_settings(settings)
    if not config.enabled:
        raise ValueError("签名工具未启用（GYL_SIGN_ENABLED=false）")
    return config
