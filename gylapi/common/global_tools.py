"""GYL 公共工具层：对应旧系统 ``global_tools.py`` 的全部 Flask 无关方法。

当前为单一 ``global_tools.py``，与老系统保持同名同形；对外导出符号不变，
调用方无需改动。

包含：
- 外部 HIS：PostgreSQL、Oracle、SQL Server（只读客户端，凭据外置、失败抛错）
- 签名 / 云签：encrypt_data / upload_sign_file / fetch_yun_sign_img / call_yangcheng_sign_serve
- 通知：socket_push / send_to_wx
- 医生同步：fetch_doctor
- 纯工具：线程 / 缓存 / 参数校验 / Excel / Oracle 结果归一化

**安全约定**：所有外部服务凭据与端点来自 ``GYL_*`` 配置（口令 SecretStr、无默认值），
各能力默认关闭，失败一律抛明确异常，绝不静默返回空列表/字典伪造数据。
可选第三方依赖（psycopg2 / oracledb / pyodbc / cryptography / pandas / openpyxl）延迟导入，
缺包不影响服务启动；psycopg2 是 PG 查询必需依赖，在调用时导入并给出明确异常。

不照搬的旧函数（新架构等价物已承担）：
- ``setup_logging`` → :mod:`gylapi.core.logging`
- ``api_response``  → :mod:`gylapi.api.legacy`

本地测试（在终端中执行）
GYL_CONFIG_FILE="$PWD/config/gyl.env.local" python3 -c '
from gylapi.common.global_tools import call_new_his
print(call_new_his("SELECT 1 AS ping FROM DUAL", system="newzt"))'

其他方法类似
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from collections import defaultdict
from functools import lru_cache, wraps
from typing import Any, Callable, List, Sequence
from urllib.parse import quote, unquote

import psycopg2
import requests
from psycopg2.extras import RealDictCursor
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..core.config import get_settings
from ..core.db import DbUtil
from ..core.redis import redis_client

logger = logging.getLogger(__name__)

__all__ = [
    # 异常
    "HisPgError", "OracleError", "SqlServerError", "SignError", "NotifyError", "DoctorSyncError",
    # 外部 HIS
    "call_new_his_pg", "call_new_his", "connect_oracle", "get_oracle_pool",
    "call_query_sqlserver", "call_tijian_query",
    # 签名
    "encrypt_data", "upload_sign_file", "fetch_yun_sign_img", "call_yangcheng_sign_serve",
    # 通知
    "socket_push", "send_to_wx",
    # 医生同步
    "fetch_doctor",
    # 纯工具
    "start_thread", "timed_lru_cache", "validate_params", "normalize_oracle_result",
    "excel_to_jsons", "jsons_to_excel_pandas",
    # 旧对象形态兼容入口
    "legacy_global_tools",
]


# ============================================================
#  外部 HIS PostgreSQL（只读）
# ============================================================


class HisPgError(RuntimeError):
    """外部 HIS PG 未启用或查询失败。"""


def call_new_his_pg(sql: str, args: Sequence[Any] | None = None) -> list[dict[str, Any]]:
    """执行只读查询，返回 dict 列表；失败抛 HisPgError。

    ``args`` 为占位符参数（psycopg2 使用 ``%s`` 风格），顺序须与 SQL 中一致。
    """
    settings = get_settings()
    if not settings.his_pg_enabled:
        raise HisPgError("外部 HIS PG 未启用（GYL_HIS_PG_ENABLED=false），无法查询 HIS 数据")

    connect_kwargs = settings.his_pg_connect_kwargs()
    max_attempts = settings.his_pg_retries + 1
    last_exc: Exception | None = None

    for attempt in range(max_attempts):
        conn: Any = None
        try:
            conn = psycopg2.connect(**connect_kwargs)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # statement_timeout 单位为毫秒；int() 保证不会被注入。
                cur.execute(f"SET statement_timeout = {int(settings.his_pg_statement_timeout)}")
                start = time.monotonic()
                cur.execute(sql, args)
                rows = cur.fetchall()
                elapsed_ms = (time.monotonic() - start) * 1000
                if elapsed_ms > settings.his_pg_slow_ms:
                    logger.warning("HIS PG 慢查询 %.0fms: %s", elapsed_ms, sql[:200])
            return [dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001 - 统一转成 HisPgError，不回显栈
            last_exc = exc
            if attempt < max_attempts - 1:
                time.sleep(0.5 * (2 ** attempt))
            else:
                logger.error("HIS PG 查询最终失败: %s, SQL: %s", exc, sql)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    raise HisPgError("外部 HIS PG 查询失败（详情见服务端日志）") from last_exc


# ============================================================
#  外部 Oracle HIS（只读）
# ============================================================


class OracleError(RuntimeError):
    """Oracle 未启用、未配置或查询失败。"""


class OracleDataError(OracleError):
    """Oracle 返回的数据类错误（如 XML 特殊字符），可按配置降级为空结果。

    与 ``OracleError`` 区分开：这类错误说明库里有脏数据，而不是连接/配置/
    权限故障。单条脏数据不应中断整个批量任务（老系统的行为是失败返回空）。
    是否降级由 ``GYL_ORACLE_TOLERATE_DATA_ERROR`` 显式控制。
    """


# 可容忍的数据类错误码白名单：只认明确的"数据本身有问题"的码，
# 绝不把连接断开、认证失败、表不存在等系统性故障当成脏数据吞掉。
_ORACLE_TOLERABLE_DATA_CODES = (
    "ORA-31061",  # XDB error: special char to escaped char conversion failed
)


def _oracle_data_error_code(exc: BaseException) -> str | None:
    """返回异常中命中的可容忍数据错误码，未命中返回 None。"""
    text = str(exc)
    for code in _ORACLE_TOLERABLE_DATA_CODES:
        if code in text:
            return code
    return None


_oracle_pools: dict[str, Any] = {}
_oracle_thick_initialized = False
_oracle_thick_lock = threading.Lock()


def _ensure_oracle_thick_mode() -> None:
    """按配置启用 python-oracledb thick 模式（Oracle 11g 不支持 thin 模式）。

    ``GYL_ORACLE_CLIENT_LIB_DIR`` 非空时初始化一次 Instant Client；留空保持 thin
    模式。不按 env 隐式判断——本地/线上用同一套显式配置，缺库时明确报错。
    """
    global _oracle_thick_initialized
    lib_dir = get_settings().oracle_client_lib_dir.strip()
    if not lib_dir:
        return
    with _oracle_thick_lock:
        if _oracle_thick_initialized:
            return
        import oracledb  # 延迟导入

        try:
            oracledb.init_oracle_client(lib_dir=lib_dir)
        except Exception as exc:  # noqa: BLE001 - 依赖初始化失败必须显式
            raise OracleError(
                f"Oracle thick 模式初始化失败（GYL_ORACLE_CLIENT_LIB_DIR={lib_dir}）: "
                f"{type(exc).__name__}"
            ) from exc
        _oracle_thick_initialized = True
        logger.info("oracle_thick_mode_enabled lib_dir=%s", lib_dir)


def get_oracle_pool(system: str) -> Any:
    """取/建指定系统的连接池（进程内单例）。凭据来自 GYL_ORACLE_SYSTEMS。"""
    settings = get_settings()
    if not settings.oracle_enabled:
        raise OracleError("Oracle 客户端未启用（GYL_ORACLE_ENABLED=false）")
    if system not in _oracle_pools:
        # 仅记录系统名，不记录凭据
        cred = settings.oracle_credential(system)
        import oracledb  # 延迟导入

        _ensure_oracle_thick_mode()
        _oracle_pools[system] = oracledb.create_pool(
            user=cred["user"],
            password=cred["password"],
            dsn=cred["dsn"],
            min=settings.oracle_min_connections,
            max=settings.oracle_max_connections,
            increment=settings.oracle_increment,
        )
    return _oracle_pools[system]


def connect_oracle(sql: str, system: str = "newzt") -> list[dict[str, Any]]:
    """执行只读查询并归一化结果；失败抛 OracleError。"""
    pool = conn = cursor = None
    try:
        pool = get_oracle_pool(system)
        conn = pool.acquire()
        cursor = conn.cursor()
        cursor.execute(sql)
        return normalize_oracle_result(cursor, cursor.fetchall())
    except OracleError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转 OracleError，不回显连接串
        data_code = _oracle_data_error_code(exc)
        if data_code:
            # 数据脏字符类错误：单条脏数据不代表系统性故障，转成专用子类，
            # 由 call_new_his 按配置决定是否降级为空结果。
            logger.warning("oracle_data_error system=%s code=%s sql=%s", system, data_code, sql)
            raise OracleDataError(f"Oracle 数据错误（{data_code}）") from exc
        logger.error("Oracle 查询失败: system=%s, sql=%s, error=%s", system, sql, exc)
        raise OracleError("Oracle 查询失败（详情见服务端日志）") from exc
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None and pool is not None:
            pool.release(conn)


def call_new_his(
    sql: str,
    system: str = "newzt",
    clobl: list | None = None,
) -> list[dict[str, Any]]:
    """带指数退避重试的只读查询；最终失败抛 OracleError（不返回 []）。

    ``clobl`` 保留旧签名兼容性，当前未使用（Oracle LOB 由归一化函数处理）。
    """
    del clobl  # 兼容旧签名
    max_attempts = 3
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return connect_oracle(sql, system=system)
        except OracleDataError:
            # 数据脏字符是确定性的，重试不会改变结果；按配置降级为空结果，
            # 避免单条脏数据拖垮整个批量任务（与老系统"失败返回空"一致）。
            if get_settings().oracle_tolerate_data_error:
                logger.warning(
                    "oracle_data_error_tolerated system=%s sql=%s 返回空结果（GYL_ORACLE_TOLERATE_DATA_ERROR=true）",
                    system,
                    sql,
                )
                return []
            raise
        except OracleError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < max_attempts - 1:
                sleep = 2 ** attempt
                logger.warning(
                    "Oracle 查询失败，%d/%d 次尝试，%.1fs 后重试: %s",
                    attempt + 1, max_attempts, sleep, type(exc).__name__,
                )
                time.sleep(sleep)
    raise OracleError("Oracle 查询失败（已达最大重试次数）") from last_exc


# ============================================================
#  外部 SQL Server（只读）
# ============================================================


class SqlServerError(RuntimeError):
    """SQL Server 未启用、未配置或查询失败。"""


def _query_tijian_pymssql(sql: str, settings: Any) -> list[dict[str, Any]]:
    """体检库 pymssql 客户端：server 名由 freetds.conf 解析（仅本地别名场景）。"""
    try:
        import pymssql  # 延迟导入
    except ImportError as exc:  # pragma: no cover - 缺包时明确报错
        raise SqlServerError("pymssql 未安装，无法使用本地体检库客户端") from exc

    conn = cursor = None
    try:
        conn = pymssql.connect(
            server=settings.tijian_host,
            user=settings.tijian_user,
            password=settings.tijian_password.get_secret_value(),
            database=settings.tijian_database,
            autocommit=True,
            charset=settings.tijian_charset,
            timeout=settings.sqlserver_timeout,
        )
        cursor = conn.cursor()
        cursor.execute(sql)
        columns = [col[0] for col in cursor.description] if cursor.description else []
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except SqlServerError:
        raise
    except Exception as exc:  # noqa: BLE001 - 不回显口令
        logger.error("SQL Server 查询失败: tijian=True, client=pymssql, error=%s, sql=%s", type(exc).__name__, sql)
        raise SqlServerError("SQL Server 查询失败（详情见服务端日志）") from exc
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _query_sqlserver(sql: str, *, tijian: bool) -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.sqlserver_enabled:
        raise SqlServerError("SQL Server 客户端未启用（GYL_SQLSERVER_ENABLED=false）")

    # 体检库客户端由配置显式选择，禁止按环境隐式判断：
    # pyodbc 连 IP:Port；pymssql 用 freetds.conf 里的别名（本机 TLS 不兼容时使用）。
    if tijian and settings.tijian_client == "pymssql":
        return _query_tijian_pymssql(sql, settings)
    if tijian and settings.tijian_client != "pyodbc":
        raise SqlServerError(
            f"GYL_TIJIAN_CLIENT 仅支持 pyodbc/pymssql，当前为 {settings.tijian_client!r}"
        )

    kwargs = settings.sqlserver_connect_kwargs(tijian=tijian)
    try:
        import pyodbc  # 延迟导入

        with pyodbc.connect(kwargs["conn_str"], autocommit=True) as conn:
            cursor = conn.cursor()
            cursor.execute("SET NOCOUNT ON; SET ARITHABORT ON;")
            cursor.execute(sql)
            while cursor.description is None:
                if not cursor.nextset():
                    break
            columns = [c[0] for c in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except SqlServerError:
        raise
    except Exception as exc:  # noqa: BLE001 - 不回显连接串/口令
        logger.error("SQL Server 查询失败: tijian=%s, error=%s, sql=%s", tijian, type(exc).__name__, sql)
        raise SqlServerError("SQL Server 查询失败（详情见服务端日志）") from exc


def call_query_sqlserver(sql: str) -> list[dict[str, Any]]:
    """通用 SQL Server 只读查询（旧 call_query_sqlserver）。"""
    return _query_sqlserver(sql, tijian=False)


def call_tijian_query(sql: str) -> list[dict[str, Any]]:
    """体检库 SQL Server 只读查询（旧 call_tijian_query）。

    客户端由 GYL_TIJIAN_CLIENT 显式选择，默认 pyodbc；本机 ODBC TLS 不兼容时
    可切 pymssql 走 freetds.conf 别名，不要按环境隐式判断。
    """
    return _query_sqlserver(sql, tijian=True)


# ============================================================
#  签名 / 云签
# ============================================================


class SignError(RuntimeError):
    """签名工具未启用、未配置或调用失败。

    ``reason`` 可选地携带签名服务返回的纯业务文案（不含 user_id/姓名），
    供交接班前端透出；默认空，其他调用方无需感知。
    """

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


def _sign_require_enabled() -> Any:
    settings = get_settings()
    if not settings.sign_enabled:
        raise SignError("签名工具未启用（GYL_SIGN_ENABLED=false）")
    return settings


def encrypt_data(data: str, url_encode: bool = False) -> str:
    """用配置私钥做 SHA256withRSA 签名，返回 base64（可选 URL 编码）。"""
    settings = _sign_require_enabled()
    key_b64 = settings.sign_private_key.get_secret_value()
    if not key_b64:
        raise SignError("未配置签名私钥（GYL_SIGN_PRIVATE_KEY）")
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:  # pragma: no cover - 缺包时明确报错
        raise SignError("cryptography 未安装，无法签名") from exc
    try:
        private_key = serialization.load_der_private_key(base64.b64decode(key_b64), password=None)
        signature = private_key.sign(data.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        sign = base64.b64encode(signature).decode()
        return quote(sign) if url_encode else sign
    except SignError:
        raise
    except Exception as exc:  # noqa: BLE001 - 不回显私钥
        logger.error("server.encrypt_data 签名失败: %s", type(exc).__name__)
        raise SignError("签名失败（详情见服务端日志）") from exc


# 签名上传重试：内网图片服务在虚拟网卡环境下会偶发 ARP 抖动，
# 内核 connect 直接返回 EHOSTUNREACH（No route to host）。这类瞬时网络错误
# 用 urllib3 Retry 对连接层重试 3 次 + 指数退避，通常下一次就能恢复。
# 业务错误（code != 20000）是确定性失败，不重试；只在连接/读取层重试。
_SIGN_UPLOAD_RETRY = Retry(
    total=3,
    connect=3,
    read=3,
    status=0,
    backoff_factor=0.5,
    allowed_methods=frozenset({"POST"}),
)
_SIGN_UPLOAD_CONNECT_TIMEOUT = 5
_SIGN_UPLOAD_READ_TIMEOUT = 30


def upload_sign_file(base64_str: str, is_pdf: bool = False) -> str:
    """上传签名 PDF/图片到本地服务，返回 download_path。

    连接层瞬时故障（如 EHOSTUNREACH）自动重试；业务码错误与配置错误不重试。
    """
    settings = _sign_require_enabled()
    if not settings.sign_upload_url:
        raise SignError("未配置签名上传地址（GYL_SIGN_UPLOAD_URL）")
    param: dict[str, Any] = {"type": "save", "b64file": base64_str}
    if is_pdf:
        param["fext"] = "pdf"
    try:
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=_SIGN_UPLOAD_RETRY)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        response = session.post(
            settings.sign_upload_url,
            timeout=(_SIGN_UPLOAD_CONNECT_TIMEOUT, _SIGN_UPLOAD_READ_TIMEOUT),
            json=param,
        )
        data = response.json()
        if int(data.get("code")) != 20000:
            raise SignError(f"签名上传OA服务器失败（OA b64pic_process 接口）: code={data.get('code')}, {data}")
        return data["download_path"]
    except SignError:
        raise
    except Exception as exc:  # noqa: BLE001
        # compact JSON 不输出 message、event 靠行首 token 提取；用结构化字段
        # 才能让根因（No route to host 等）真正落进日志，而非打成 event=log。
        logger.error(
            "sign_upload_failed",
            extra={
                "event": "sign_upload_failed",
                "reason": str(exc),
                "error_type": type(exc).__name__,
            },
        )
        raise SignError(f"签名上传失败: {type(exc).__name__}: {exc}") from exc


def fetch_yun_sign_img(user_id: str) -> str:
    """从云签服务获取签名图片（URL 解码后的 scaleSeal）；失败抛 SignError。"""
    settings = _sign_require_enabled()
    if not settings.sign_seal_url:
        raise SignError("未配置云签印章地址（GYL_SIGN_SEAL_URL）")
    try:
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["POST"],
        ))
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        params = {
            "appId": settings.sign_app_id,
            "id": user_id,
            "sign": encrypt_data(f"appId={settings.sign_app_id}&id={user_id}", url_encode=True),
        }
        response = session.post(settings.sign_seal_url, data=params, timeout=10)
        response.raise_for_status()
        resp_data = response.json()
        if resp_data.get("ret", "") != "success":
            ret = resp_data.get("ret", "")
            msg = unquote(str(resp_data.get("msg") or ""))
            reason = f"云签服务返回业务错误: ret={ret}, msg={msg}" if msg else f"云签服务返回业务错误: ret={ret}"
            logger.error("fetch_yun_sign_img_business_error reason=%s", reason)
            raise SignError(reason)
        return unquote(resp_data.get("data", {}).get("scaleSeal", ""))
    except SignError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("获取云签图片失败: %s: %s", type(exc).__name__, exc)
        raise SignError(f"获取云签图片失败: {type(exc).__name__}: {exc}") from exc


# 签名服务重试：对齐老系统的 3 次尝试 + 指数退避。
# 老系统末次失败会 sleep 4s 再 return {} 伪装成功；新架构不伪装失败，
# 末次直接抛 SignError，因此只保留前两次退避（1s/2s），省掉无意义的末次空等。
# 元组不可变，多 worker 下共享安全。
_SIGN_RETRY_BACKOFF = (1.0, 2.0)


class _SignBizFailure(Exception):
    """签名服务返回业务码失败：末次失败时业务原因需要透出给前端。"""


def call_yangcheng_sign_serve(param: dict, ts_sign: bool = False) -> Any:
    """执行签名；失败重试 3 次，仍失败抛 SignError（不返回 {} 伪装成功）。

    192.168.3.45 独立签名服务已下线，本函数直接调用内联的 signing service，
    不再走 HTTP 自环；保留重试与错误透出语义，调用方无感知。
    """
    _sign_require_enabled()  # 统一开关校验：GYL_SIGN_ENABLED=false 时明确失败

    from ..api.signing import service as signing_service
    from ..api.signing.errors import SigningError

    attempts = len(_SIGN_RETRY_BACKOFF) + 1  # 3 次尝试：首调 + 2 次重试
    for attempt in range(attempts):
        try:
            if ts_sign:
                return signing_service.ts_sign_gene(param)
            return signing_service.sign_push(param)
        except SigningError as exc:
            # 业务原因（如 20002 用户暂未登录）需要透出给前端。
            if attempt < len(_SIGN_RETRY_BACKOFF):
                delay = _SIGN_RETRY_BACKOFF[attempt]
                time.sleep(delay)
                continue
            # 不打日志：完整原因由上层 router._public_error 记录（带 detail + location），
            # 这里只打 type(exc).__name__ 只会产生没有信息的重复日志。
            # 保留内层 SigningError 的完整文案（含 code + data），供 router 透出业务原因。
            reason = getattr(exc, "reason", "")
            err = SignError(f"签名服务调用失败: {exc}")
            err.reason = reason
            raise err from exc
        except Exception as exc:  # noqa: BLE001 - 配置/缓存等确定性错误不重试
            # 不打日志：完整原因随异常链抛给上层 router 记录；这里只打类型名是空壳日志。
            raise SignError(f"签名服务调用失败: {exc}") from exc

    # 理论不可达（循环内已 return/raise），仅为静态检查兜底。
    raise SignError("签名服务调用失败（详情见服务端日志）")


# ============================================================
#  通知
# ============================================================


class NotifyError(RuntimeError):
    """通知未启用、未配置或发送失败。"""


def socket_push(info: str, data: dict[str, Any]) -> None:
    """向 socket 网关推送消息；按 pers_id 是否数字拆分院内/患者列表。"""
    settings = get_settings()
    if not settings.notify_enabled:
        raise NotifyError("通知工具未启用（GYL_NOTIFY_ENABLED=false）")
    if not settings.socket_push_url:
        raise NotifyError("未配置 socket 推送地址（GYL_SOCKET_PUSH_URL）")

    people = data.get("pers_id", [])
    if isinstance(people, (int, str)):
        people = [people]
    pers_ids: list[int] = []
    patient_ids: list[str] = []
    for item in people:
        if isinstance(item, int):
            pers_ids.append(item)
        elif isinstance(item, str) and item.isdigit():
            pers_ids.append(int(item))
        else:
            patient_ids.append(str(item))
    data["pers_id"] = pers_ids
    data["patient_id"] = patient_ids

    try:
        response = requests.post(
            settings.socket_push_url,
            data=json.dumps(data),
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if response.status_code != 200:
            raise NotifyError(f"socket 推送失败: HTTP {response.status_code}")
    except NotifyError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("socket 推送失败: %s, info=%s", type(exc).__name__, info)
        raise NotifyError("socket 推送失败（详情见服务端日志）") from exc


def send_to_wx(log_str: str) -> None:
    """向企业微信群机器人推送文本；失败抛 NotifyError。"""
    settings = get_settings()
    if not settings.notify_enabled:
        raise NotifyError("通知工具未启用（GYL_NOTIFY_ENABLED=false）")
    webhook = settings.wechat_webhook.get_secret_value()
    if not webhook:
        raise NotifyError("未配置企业微信 webhook（GYL_WECHAT_WEBHOOK）")
    try:
        response = requests.post(
            webhook,
            json={"msgtype": "text", "text": {"content": log_str}},
            timeout=5,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.error("微信通知失败: %s", type(exc).__name__)
        raise NotifyError("微信通知失败（详情见服务端日志）") from exc


# ============================================================
#  医生信息同步
# ============================================================


class DoctorSyncError(RuntimeError):
    """医生同步未启用、未配置或执行失败。"""


_DOCTOR_SQL = """select gz.zhigongid 职工id, gz.zhigonggh 职工工号, gz.zhigongxm 姓名, gz1.zhichengmc 职称, gz1.keshimc,
        gz1.dianhua1 电话, gz2.zuzhimc 人事科室, gz3.zuzhimc 考勤科室, gz4.zuzhimc 核算科室,
        coalesce(gz.renshiks,gz.kaoqinks,gz.hesuanks,gz1.keshiid) as 科室id,
        coalesce(gz2.zuzhimc,gz3.zuzhimc,gz4.zuzhimc,gz1.keshimc) 科室
    from df_zhushuju.gy_zhigongda gz join df_zhushuju.gy_zhigongxx gz1 on gz.zhigongid = gz1.zhigongid
        and gz1.zuofeibz = 0 and gz1.dangqianzt ='1' and gz1.zaizhizt =1
    left join df_zhushuju.gy_zuzhidy gz2 on gz.renshiks=gz2.zuzhiid
    left join df_zhushuju.gy_zuzhidy gz3 on gz.kaoqinks=gz3.zuzhiid
    left join df_zhushuju.gy_zuzhidy gz4 on gz.hesuanks=gz4.zuzhiid
    where gz.zhigonglb = '1'"""


def fetch_doctor() -> None:
    """同步医生职称（交接班）与基本信息（排班）到 Redis。"""
    settings = get_settings()
    if not settings.doctor_sync_enabled:
        raise DoctorSyncError("医生同步未启用（GYL_DOCTOR_SYNC_ENABLED=false）")

    data = call_new_his_pg(_DOCTOR_SQL)
    if not data:
        raise DoctorSyncError("HIS 未返回医生数据，同步中止（不静默跳过）")

    try:
        with DbUtil(**settings.doctor_sync_db_connect_kwargs()) as db:
            doctors = db.query_all("select his_no, pers_id from oa_test.hr_pers_main where is_active = 1")
    except Exception as exc:  # noqa: BLE001
        logger.error("OA 医生映射查询失败: %s", type(exc).__name__)
        raise DoctorSyncError("OA 医生映射查询失败（详情见服务端日志）") from exc

    doctor_pers_id_map = {str(item.get("his_no")): item.get("pers_id") for item in doctors}
    raw = redis_client.raw
    for item in data:
        work_no = item.get("职工工号")
        if not work_no:
            continue
        title = "住院医师" if item.get("职称", "") == "医师" else item.get("职称")
        if title:
            raw.set(f"doctor_title:{work_no}", title)
        item["pers_id"] = doctor_pers_id_map.get(str(work_no), "")
        raw.hset(
            "doctor_schedule",
            str(work_no),
            json.dumps(item, ensure_ascii=False, default=str),
        )
    logger.info("医生同步完成: %d 条", len(data))


# ============================================================
#  纯工具
# ============================================================


def start_thread(funct: Callable, args: Any = None, tl: list | None = None) -> threading.Thread:
    """启动 daemon 线程；可选加入 ``tl`` 列表统一管理。"""
    if tl is None:
        tl = []
    if not args:
        args = ()
    t = threading.Thread(target=funct, args=args, daemon=True)
    tl.append(t)
    t.start()
    return t


def validate_params(*required_params: str) -> Callable:
    """校验 dict 参数中是否含必需键；缺失抛 KeyError（含缺失键名）。"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(json_data: dict, *args: Any, **kwargs: Any) -> Any:
            missing = [param for param in required_params if param not in json_data]
            if missing:
                raise KeyError(f"Missing params: {', '.join(missing)}")
            return func(json_data, *args, **kwargs)
        return wrapper
    return decorator


def timed_lru_cache(seconds: int, maxsize: int = 128) -> Callable:
    """带 TTL 的 lru_cache 装饰器。"""
    def wrapper_cache(func: Callable) -> Callable:
        func = lru_cache(maxsize=maxsize)(func)
        func.lifetime = seconds
        func.expire_time = time.time() + func.lifetime

        @wraps(func)
        def wrapped_func(*args: Any, **kwargs: Any) -> Any:
            if time.time() > func.expire_time:
                func.cache_clear()
                func.expire_time = time.time() + func.lifetime
            return func(*args, **kwargs)
        return wrapped_func
    return wrapper_cache


def normalize_oracle_result(cursor: Any, rows: List[tuple]) -> List[dict[str, Any]]:
    """Oracle 结果归一化为 MySQL 风格 dict（CLOB/BLOB/日期处理）。

    ``oracledb`` 在函数内延迟导入，未安装时仅在调用本函数报错。
    """
    import oracledb  # 延迟导入：缺包不影响服务启动

    columns = [col[0] for col in cursor.description]
    col_types = [col[1] for col in cursor.description]
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        normalized_row: dict[str, Any] = {}
        for i, value in enumerate(row):
            col_name = columns[i]
            if isinstance(value, oracledb.LOB):
                normalized_row[col_name] = value.read() if hasattr(value, "read") else str(value)
            elif value is None:
                col_type = col_types[i]
                if col_type in (oracledb.STRING, oracledb.CLOB):
                    normalized_row[col_name] = ""
                elif col_type == oracledb.BLOB:
                    normalized_row[col_name] = b""
                else:
                    normalized_row[col_name] = 0
            elif hasattr(value, "strftime"):  # datetime / date
                normalized_row[col_name] = (
                    value.strftime("%Y-%m-%d %H:%M:%S")
                    if hasattr(value, "hour")
                    else value.strftime("%Y-%m-%d")
                )
            else:
                normalized_row[col_name] = value
        normalized_rows.append(normalized_row)
    return normalized_rows


def excel_to_jsons(
    file_path: str,
    sheet_num: int = 0,
    header_line: int = 1,
    keys: list | None = None,
) -> list[dict[str, Any]]:
    """读取 Excel 表头行下方的记录，返回 dict 列表。openpyxl 延迟导入。"""
    import openpyxl  # 延迟导入

    wbook = openpyxl.load_workbook(file_path, data_only=True)
    sheet = wbook[wbook.sheetnames[sheet_num]]
    headers = [cell.value for cell in sheet[header_line]]
    valid_keys = [k for k in keys if k in headers] if keys is not None else headers
    results: list[dict[str, Any]] = []
    for row in sheet.iter_rows(min_row=header_line + 1, values_only=True):
        full_dict = dict(zip(headers, row))
        results.append(
            {k: full_dict[k] for k in valid_keys if k in full_dict}
            if keys is not None
            else full_dict
        )
    return results


def jsons_to_excel_pandas(
    json_list: list[Any],
    file_path: str,
    sheet_name: str = "Sheet1",
) -> None:
    """dict 列表或 JSON 字符串列表写回 Excel。pandas 延迟导入。"""
    import pandas as pd  # 延迟导入

    if json_list and isinstance(json_list[0], str):
        dict_list = [json.loads(item) for item in json_list]
    else:
        dict_list = json_list
    pd.DataFrame(dict_list).to_excel(file_path, sheet_name=sheet_name, index=False)


# ============================================================
#  旧 global_tools 对象形态（兼容入口）
# ============================================================


class _GlobalToolsFacade:
    """把本模块函数聚合成对象，供以 ``global_tools.xxx`` 调用的旧写法使用。

    旧调用方用 ``sys`` 关键字（如 ``call_new_his(sql, sys='ydhl')``），
    本模块函数用 ``system``；此处做参数名转换，其余方法直接委托同名函数。
    """

    def call_new_his(
        self,
        sql: str,
        sys: str = "newzt",  # noqa: A002 - 对齐旧调用方关键字
        clobl: list | None = None,
    ) -> list[dict[str, Any]]:
        return call_new_his(sql, system=sys, clobl=clobl)

    def call_new_his_pg(self, sql: str, args: Any = None) -> list[dict[str, Any]]:
        return call_new_his_pg(sql, args)

    def call_query_sqlserver(self, sql: str) -> list[dict[str, Any]]:
        return call_query_sqlserver(sql)

    def call_tijian_query(self, sql: str) -> list[dict[str, Any]]:
        return call_tijian_query(sql)

    def encrypt_data(self, data: str, url_encode: bool = False) -> str:
        return encrypt_data(data, url_encode)

    def call_yangcheng_sign_serve(self, param: dict, ts_sign: bool = False) -> Any:
        return call_yangcheng_sign_serve(param, ts_sign)

    def fetch_yun_sign_img(self, user_id: str) -> str:
        return fetch_yun_sign_img(user_id)

    def upload_sign_file(self, base64_str: str, is_pdf: bool = False) -> str:
        return upload_sign_file(base64_str, is_pdf)

    def socket_push(self, *args: Any, **kwargs: Any) -> Any:
        return socket_push(*args, **kwargs)

    def send_to_wx(self, *args: Any, **kwargs: Any) -> Any:
        return send_to_wx(*args, **kwargs)

    def fetch_doctor(self) -> None:
        return fetch_doctor()

    def start_thread(self, *args: Any, **kwargs: Any) -> Any:
        return start_thread(*args, **kwargs)

    def timed_lru_cache(self, *args: Any, **kwargs: Any) -> Any:
        return timed_lru_cache(*args, **kwargs)

    def validate_params(self, *args: Any, **kwargs: Any) -> Any:
        return validate_params(*args, **kwargs)


legacy_global_tools = _GlobalToolsFacade()
