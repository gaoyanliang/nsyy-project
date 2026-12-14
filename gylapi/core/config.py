"""GYL 服务配置底座。

设计约束：
- 只服务 gylapi，不读取 ``main.py`` / ``main_mz.py`` 的配置，也不 import 任何业务模块。
- 全部配置来自 ``GYL_`` 前缀环境变量，沿用阶段 0 的命名约定。
- 口令类字段无硬编码默认值，必须由部署侧通过 systemd EnvironmentFile 注入；
  未注入时保持为空，依赖（DB/Redis）默认不启用，避免误连或静默使用弱口令。
- 配置对象进程内缓存一次；测试可用 :func:`reload_settings` 重新加载。

环境变量（节选）：
    GYL_ENV                 运行环境名，默认 unknown
    GYL_SERVICE_NAME        服务名，默认 gylapi
    GYL_DB_ENABLED          true/false，默认 false
    GYL_DB_HOST             DB 主机，默认 127.0.0.1
    GYL_DB_PORT             DB 端口，默认 3306
    GYL_DB_USER             DB 用户，默认空
    GYL_DB_PASSWORD         DB 口令，默认空（必须外置注入）
    GYL_DB_NAME             DB 库名，默认 nsyy_gyl
    GYL_DB_CHARSET          字符集，默认 utf8mb4
    GYL_DB_CONNECT_TIMEOUT  连接超时秒，默认 5
    GYL_DB_READ_TIMEOUT     读超时秒，默认 10
    GYL_DB_WRITE_TIMEOUT    写超时秒，默认 10
    GYL_DB_POOL_MINCACHED   连接池最小空闲，默认 1
    GYL_DB_POOL_MAXCACHED   连接池最大空闲，默认 8
    GYL_DB_POOL_MAXCONN     连接池最大连接，默认 16
    GYL_DB_POOL_RECYCLE     连接回收秒，默认 1800
    GYL_DB_SLOW_MS          慢查询阈值毫秒，默认 500
    GYL_DB_RETRIES          连接/读失败重试次数，默认 2
    GYL_REDIS_ENABLED       true/false，默认 false
    GYL_REDIS_HOST          Redis 主机，默认 127.0.0.1
    GYL_REDIS_PORT          Redis 端口，默认 6379
    GYL_REDIS_DB            Redis 库号，默认 2
    GYL_REDIS_PASSWORD      Redis 口令，默认空
    GYL_REDIS_SOCKET_TIMEOUT      socket 超时秒，默认 2
    GYL_REDIS_CONNECT_TIMEOUT     连接超时秒，默认 2
    GYL_REDIS_MAX_CONNECTIONS     连接池上限，默认 32
    GYL_HIS_PG_ENABLED      true/false，默认 false（外部 HIS PG 客户端开关）
    GYL_HIS_PG_HOST         外部 HIS PG 主机，默认 127.0.0.1
    GYL_HIS_PG_PORT         端口，默认 5432
    GYL_HIS_PG_DBNAME       库名，默认 df_his
    GYL_HIS_PG_USER         用户名，默认空
    GYL_HIS_PG_PASSWORD     口令，默认空（必须外置注入，无硬编码）
    GYL_HIS_PG_CONNECT_TIMEOUT  连接超时秒，默认 5
    GYL_HIS_PG_STATEMENT_TIMEOUT 查询超时毫秒，默认 10000
    GYL_HIS_PG_RETRIES      查询失败重试次数，默认 2
    GYL_HIS_PG_SLOW_MS      慢查询阈值毫秒，默认 500

公共工具层（对应旧 global_tools.py，默认全部关闭，凭据外置无默认值）：
    GYL_ORACLE_ENABLED       Oracle 客户端开关，默认 false
    GYL_ORACLE_SYSTEMS       JSON: {"newzt":{"user":"..","password":"..","dsn":".."}}
    GYL_ORACLE_CLIENT_LIB_DIR  Oracle Instant Client 库目录；非空则用 thick 模式（11g 必需），默认空=thin
    GYL_ORACLE_TOLERATE_DATA_ERROR  数据脏字符错误（ORA-31061）是否降级为空结果，默认 true；设为 false 则抛错中断
    GYL_SQLSERVER_ENABLED    SQL Server 客户端开关，默认 false
    GYL_SQLSERVER_HOST/USER/PASSWORD    连接信息，口令为空
    GYL_SQLSERVER_DATABASE  可选库名，默认空
    GYL_TIJIAN_HOST/USER/PASSWORD/DATABASE   体检库连接信息，口令为空
    GYL_TIJIAN_CLIENT        pyodbc（默认）或 pymssql；pymssql 走本机 freetds.conf 别名
    GYL_TIJIAN_CHARSET       pymssql 字符集，默认 UTF-8
    GYL_SIGN_ENABLED         签名/云签工具开关，默认 false
    GYL_SIGN_PRIVATE_KEY     base64 DER 私钥（SecretStr，无默认值）
    GYL_SIGN_APP_ID          云签 appId，默认 0
    GYL_SIGN_SEAL_URL / SIGN_UPLOAD_URL
    GYL_SIGNING_*            内联签名服务（原 192.168.3.45:8087）的 SOAP/HTTP 地址、
                             应用凭据与回调地址，全部外置；详见 Settings 字段注释。
    GYL_NOTIFY_ENABLED       通知开关，默认 false
    GYL_SOCKET_PUSH_URL      socket 推送地址，默认空
    GYL_WECHAT_WEBHOOK       企业微信 webhook（SecretStr，无默认值）
    GYL_DOCTOR_SYNC_ENABLED  医生同步开关，默认 false
    GYL_DOCTOR_SYNC_DB_HOST/USER/PASSWORD/DATABASE   OA 库连接信息
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class OracleCredential(BaseModel):
    """单个 Oracle 系统的连接信息（来自 GYL_ORACLE_SYSTEMS JSON）。"""

    user: str
    password: SecretStr
    dsn: str


class Settings(BaseSettings):
    """gylapi 运行时配置，全部来自环境变量。"""

    model_config = SettingsConfigDict(
        env_prefix="GYL_",
        case_sensitive=False,
        extra="ignore",
    )

    # 与阶段 0 日志/健康字段保持一致
    env: str = "unknown"
    service_name: str = "gylapi"

    # ---- DB ----
    db_enabled: bool = False
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = ""
    db_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    db_name: str = "nsyy_gyl"
    db_charset: str = "utf8mb4"
    db_connect_timeout: float = 5.0
    db_read_timeout: float = 10.0
    db_write_timeout: float = 10.0
    db_pool_mincached: int = 1
    db_pool_maxcached: int = 8
    db_pool_maxconn: int = 16
    db_pool_recycle: int = 1800
    db_slow_ms: int = 500
    db_retries: int = 2

    # ---- Redis ----
    redis_enabled: bool = False
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 2
    redis_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    redis_socket_timeout: float = 2.0
    redis_connect_timeout: float = 2.0
    redis_max_connections: int = 32

    # ---- 交接班长任务后台化（默认关闭，保持旧同步契约） ----
    scs_refresh_async: bool = False          # 开启后 /refresh_shift_data 投递队列立即返回 task_id
    scs_refresh_queue: str = "scs:refresh:queue"
    scs_refresh_task_ttl: int = 86400        # 任务状态保留 24 小时
    scs_refresh_worker_lock: str = "scs:refresh:worker:lock"
    # 同一科室同一班次的刷新冷却期（秒）：成功后锁保留到 TTL 过期，期间重复刷新被拒。
    scs_refresh_cooldown_seconds: int = 300
    # 显式安全旁路：允许刷新未结束班次/跳过科室锁。仅本地联调用，生产必须 false。
    scs_unsafe_local_bypass: bool = False

    # ---- 外部 HIS PostgreSQL（只读，凭据无默认值） ----
    his_pg_enabled: bool = False
    his_pg_host: str = "127.0.0.1"
    his_pg_port: int = 5432
    his_pg_dbname: str = "df_his"
    his_pg_user: str = ""
    his_pg_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    his_pg_connect_timeout: float = 5.0
    his_pg_statement_timeout: int = 10000
    his_pg_retries: int = 2
    his_pg_slow_ms: int = 500

    # ---- 公共工具：Oracle（凭据外置，默认关闭） ----
    oracle_enabled: bool = False
    oracle_systems: dict[str, OracleCredential] = Field(default_factory=dict)
    # 非空时以 thick 模式初始化 python-oracledb（Oracle 11g 只能 thick）；
    # 留空则 thin 模式。线上老实现固定用 /usr/lib/oracle/21/client64/lib。
    oracle_client_lib_dir: str = ""
    # 数据脏字符类错误（如 ORA-31061 XDB 特殊字符）降级为空结果，
    # 避免单条脏数据中断整个批量任务；仅对明确的数据错误码生效，
    # 连接/配置/权限等系统性故障仍抛错。默认 true（恢复老系统"失败返回空"语义）。
    oracle_tolerate_data_error: bool = True
    oracle_min_connections: int = 5
    oracle_max_connections: int = 25
    oracle_increment: int = 2

    # ---- 公共工具：SQL Server（凭据外置，默认关闭） ----
    sqlserver_enabled: bool = False
    sqlserver_host: str = ""
    sqlserver_user: str = ""
    sqlserver_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    sqlserver_database: str = ""
    tijian_host: str = ""
    tijian_user: str = ""
    tijian_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    tijian_database: str = ""
    # 体检库客户端：pyodbc 为默认；pymssql 仅用于本机 freetds.conf 别名场景。
    tijian_client: str = "pyodbc"
    tijian_charset: str = "UTF-8"
    sqlserver_driver: str = "ODBC Driver 17 for SQL Server"
    sqlserver_timeout: int = 30

    # ---- 公共工具：签名 / 云签（私钥外置，默认关闭） ----
    sign_enabled: bool = False
    sign_private_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    sign_app_id: int = 0
    sign_seal_url: str = ""
    sign_upload_url: str = ""

    # ---- 内联签名服务（替代原 192.168.3.45:8087，全部外置、默认空）----
    # SOAP 后端地址（zeep 客户端）
    signing_ts_wsdl: str = ""                 # 时间戳服务 WSDL
    signing_cipher_wsdl: str = ""             #  Cipher 签名服务 WSDL
    # HTTP 后端地址
    signing_yun_base_url: str = ""            # 云医签 openapi 基址
    signing_hand_base_url: str = ""           # 手写签名服务基址
    signing_receive_url: str = ""             # 云医签统一回调地址（原 /receive）
    signing_pdf_cache_dir: str = ""           # 签章 PDF 落地目录
    # SOAP / 签章应用凭据（口令类 SecretStr，无硬编码）
    signing_ts_app_name: str = ""
    signing_ts_app_pw: SecretStr = Field(default_factory=lambda: SecretStr(""))
    signing_cipher_app_name: str = ""
    signing_cipher_app_pw: SecretStr = Field(default_factory=lambda: SecretStr(""))
    signing_cipher_container: str = ""
    signing_seal_api_key: str = ""
    signing_seal_api_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))
    signing_hand_api_key: str = ""
    signing_hand_api_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))
    signing_ca_base64: str = ""               # 验签用 CA 证书（非私钥）
    # 调用策略
    signing_verify_ssl: bool = True           # 老实现 verify=False，改为可配且默认校验
    signing_timeout: int = 10                 # 所有外部 HTTP 统一超时

    # ---- 公共工具：通知（webhook 外置，默认关闭） ----
    notify_enabled: bool = False
    socket_push_url: str = ""
    wechat_webhook: SecretStr = Field(default_factory=lambda: SecretStr(""))

    # ---- 公共工具：医生同步（OA 库凭据外置，默认关闭） ----
    doctor_sync_enabled: bool = False
    doctor_sync_db_host: str = ""
    doctor_sync_db_user: str = ""
    doctor_sync_db_password: SecretStr = Field(default_factory=lambda: SecretStr(""))
    doctor_sync_db_database: str = ""

    def db_connect_kwargs(self) -> dict[str, Any]:
        """生成 pymysql.connect 参数；口令在此处才解包，日志/异常不得打印本字典。"""
        return {
            "host": self.db_host,
            "port": self.db_port,
            "user": self.db_user,
            "password": self.db_password.get_secret_value(),
            "database": self.db_name,
            "charset": self.db_charset,
            "connect_timeout": self.db_connect_timeout,
            "read_timeout": self.db_read_timeout,
            "write_timeout": self.db_write_timeout,
        }

    def redis_connect_kwargs(self) -> dict[str, Any]:
        """生成 redis.Redis 参数；口令在此处才解包。

        ``protocol=2`` 强制 RESP2：redis-py 8.x 默认走 RESP3（连接时发
        ``HELLO 3``），而本项目服务端 Redis < 6.0 不支持该命令，会抛
        ``unknown command 'HELLO'``。显式锁 RESP2 与旧系统行为一致。
        """
        kwargs: dict[str, Any] = {
            "host": self.redis_host,
            "port": self.redis_port,
            "db": self.redis_db,
            "socket_timeout": self.redis_socket_timeout,
            "socket_connect_timeout": self.redis_connect_timeout,
            "max_connections": self.redis_max_connections,
            "decode_responses": True,
            "protocol": 2,
        }
        password = self.redis_password.get_secret_value()
        if password:
            kwargs["password"] = password
        return kwargs

    def his_pg_connect_kwargs(self) -> dict[str, Any]:
        """生成 psycopg2.connect 参数；口令在此处才解包，禁止打印本字典。"""
        return {
            "host": self.his_pg_host,
            "port": self.his_pg_port,
            "dbname": self.his_pg_dbname,
            "user": self.his_pg_user,
            "password": self.his_pg_password.get_secret_value(),
            # psycopg2 要求 connect_timeout 为整数秒，float 会报 invalid integer value
            "connect_timeout": int(self.his_pg_connect_timeout),
        }

    def oracle_credential(self, system: str) -> dict[str, str]:
        """取指定 Oracle 系统凭据；口令在此处才解包，禁止打印返回值。"""
        cred = self.oracle_systems.get(system)
        if cred is None:
            raise KeyError(f"未配置 Oracle 系统：{system}（GYL_ORACLE_SYSTEMS）")
        return {
            "user": cred.user,
            "password": cred.password.get_secret_value(),
            "dsn": cred.dsn,
        }

    def sqlserver_connect_kwargs(self, *, tijian: bool = False) -> dict[str, Any]:
        """生成 pyodbc 连接参数；口令在此处才解包，禁止打印返回值。"""
        if tijian:
            host, user = self.tijian_host, self.tijian_user
            password, database = self.tijian_password, self.tijian_database
        else:
            host, user = self.sqlserver_host, self.sqlserver_user
            password, database = self.sqlserver_password, self.sqlserver_database
        conn_str = (
            f"DRIVER={{{self.sqlserver_driver}}};"
            f"SERVER={host};UID={user};PWD={password.get_secret_value()};"
            "TrustServerCertificate=yes;"
            f"Connection Timeout={self.sqlserver_timeout};"
        )
        if database:
            conn_str += f"DATABASE={database};"
        return {"conn_str": conn_str}

    def doctor_sync_db_connect_kwargs(self) -> dict[str, Any]:
        """生成医生同步 OA 库连接参数；口令在此处才解包。"""
        return {
            "host": self.doctor_sync_db_host,
            "user": self.doctor_sync_db_user,
            "password": self.doctor_sync_db_password.get_secret_value(),
            "database": self.doctor_sync_db_database,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回进程内唯一配置实例。"""
    return Settings()


def reload_settings() -> Settings:
    """清空缓存并重新加载配置，供测试或配置热更新使用。"""
    get_settings.cache_clear()
    return get_settings()


class _LegacyGlobalConfig:
    """旧配置属性名视图（兼容入口）。

    把 ``GYL_*`` settings 映射为 ``DB_HOST`` / ``DB_USERNAME`` / ``REDIS_HOST`` /
    ``run_in_local`` 等属性名，值始终来自本模块，不读取老系统全局配置。

    新写代码请用 :func:`get_settings`；此类只服务仍使用旧属性名的调用方。
    """

    @property
    def DB_HOST(self) -> str:  # noqa: N802 - 对齐旧代码命名
        return get_settings().db_host

    @property
    def DB_USERNAME(self) -> str:  # noqa: N802
        return get_settings().db_user

    @property
    def DB_PASSWORD(self) -> str:  # noqa: N802
        return get_settings().db_password.get_secret_value()

    @property
    def DB_DATABASE_GYL(self) -> str:  # noqa: N802
        return get_settings().db_name

    @property
    def REDIS_HOST(self) -> str:  # noqa: N802
        return get_settings().redis_host

    @property
    def REDIS_PORT(self) -> int:  # noqa: N802
        return get_settings().redis_port

    @property
    def REDIS_DB(self) -> int:  # noqa: N802
        return get_settings().redis_db

    @property
    def run_in_local(self) -> bool:
        return get_settings().env == "local"


global_config = _LegacyGlobalConfig()
