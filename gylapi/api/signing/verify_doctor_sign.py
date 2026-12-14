"""医生签名直连自测脚本（配置一个医生信息即可运行）。

运行前只改下面的 ``DOCTOR_*`` / ``SHIFT_*`` 常量。脚本不写业务库，
只调用内联签名服务：云签推送 -> 时间戳签发 -> （有证书时）本地验签。

用法（任选其一，从项目根目录执行）::

    GYL_CONFIG_FILE=config/gyl.env.local python -m gylapi.api.signing.verify_doctor_sign
    GYL_CONFIG_FILE=config/gyl.env.local python gylapi/api/signing/verify_doctor_sign.py

不设 ``GYL_CONFIG_FILE`` 时默认读 ``config/gyl.env.local``。
若云签返回 ``code=20002 用户暂未登录``，需在医生手机云医签 APP 重新登录后重试；
内联代码不会消除这个后端登录态问题。
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

# 允许以脚本方式直接运行（python gylapi/api/signing/verify_doctor_sign.py）。
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
os.environ.setdefault("GYL_CONFIG_FILE", str(_ROOT / "config" / "gyl.env.local"))

# ---------------------------------------------------------------------------
# 只改这里：医生信息
# ---------------------------------------------------------------------------
DOCTOR_USER_ID = "U0392"       # 云医签 user_id（老系统 U 开头账号）
DOCTOR_NAME = "测试医生"        # 仅用于打印，不参与签名
DEPT_NAME = "高压氧科"
SHIFT_DATE = "2026-12-10"
SHIFT_CLASSES = 1              # 1/2/3
SIGN_MSG = ""                  # 留空则按上面信息生成；也可直接填自定义待签原文
SIGN_DESC = "交接班签名"

# ---------------------------------------------------------------------------

from gylapi.api.signing import service  # noqa: E402
from gylapi.api.signing.config import get_signing_config  # noqa: E402
from gylapi.api.signing.errors import SigningError  # noqa: E402
from gylapi.core.config import get_settings  # noqa: E402
from gylapi.core.redis import configure_redis  # noqa: E402

_PLACEHOLDER_FIELDS = (
    "yun_base_url", "hand_base_url", "ts_wsdl", "cipher_wsdl", "receive_url",
)


def _check_config() -> Any:
    config = get_signing_config()
    # 本地直跑不经过 main.py 的 lifespan，需自行初始化 Redis 连接池：
    # sign_push 会把签名摘要写入 Redis 供回调验签，未初始化会抛 RedisUnavailable。
    configure_redis(get_settings())
    if not config.private_key:
        raise SigningError("未配置 GYL_SIGN_PRIVATE_KEY，无法完成云签推送")
    for field in _PLACEHOLDER_FIELDS:
        value = getattr(config, field)
        if "__GYL_BASE_URL__" in value:
            raise SigningError(
                f"配置项 {field} 仍含未替换的占位符 __GYL_BASE_URL__，"
                "请先在 config/gyl.env.local（或指定配置文件）中填入对外入口地址"
            )
    return config


def _show(label: str, value: Any) -> None:
    if isinstance(value, (dict, list)):
        print(f"{label}: {json.dumps(value, ensure_ascii=False, indent=2)}")
    else:
        print(f"{label}: {value}")


def main() -> int:
    try:
        config = _check_config()
    except Exception as exc:  # noqa: BLE001 - 自测脚本直接输出可读错误
        print(f"配置检查失败: {exc}", file=sys.stderr)
        return 2

    sign_org = SIGN_MSG or f"{DEPT_NAME} - {SHIFT_DATE} {SHIFT_CLASSES} 交班"
    biz_sn = str(uuid.uuid4())
    print(f"医生: {DOCTOR_NAME} / {DOCTOR_USER_ID}")
    print(f"原文: {sign_org}")
    print(f"业务流水: {biz_sn}")

    try:
        print("\n[1/3] 云签推送签名 (/openapi/v1/push/sign) ...")
        result = service.sign_push({
            "type": "sign_push",
            "user_id": DOCTOR_USER_ID,
            "bizSn": biz_sn,
            "msg": sign_org,
            "desc": SIGN_DESC,
        }, config)
        _show("签名返回", result)

        print("\n[2/3] 时间戳签发 (generateTimestampByInData) ...")
        ts_result = service.ts_sign_gene({"sign_org": sign_org, "type": "ts_gene"}, config)
        _show("时间戳返回", ts_result)

        if isinstance(result, dict) and result.get("cert") and result.get("signValue"):
            print("\n[3/3] 本地验签 (verifySignData) ...")
            # 云医签 APP 实际签的是 SHA256 摘要，不是原文；用摘要验签才对得上。
            summary = service.gene_summary(sign_org)
            ok = service.verify_sign(
                config,
                ca_base64=str(result["cert"]),
                sign_org=summary,
                sign_b64=str(result["signValue"]),
            )
            _show("验签原文", f"SHA256 摘要 = {summary}")
            _show("验签结果", "通过" if ok else "失败")
            if not ok:
                return 1
        else:
            print("\n[3/3] 签名结果未返回 cert/signValue，跳过本地验签")
    except SigningError as exc:
        print(f"\n签名失败: {exc}", file=sys.stderr)
        if exc.code == 20002 or "用户暂未登录" in str(exc):
            print("处理建议: 让医生在云医签 APP 重新登录后重试。", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - 自测脚本需要暴露原始异常
        print(f"\n签名失败({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1

    print("\n完成：签名链路可正常调用。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
