"""GYL 公共工具层（对应旧系统 ``global_tools.py`` / ``db_utils_new.py``）。

所有子系统（app_version / discharge_risk / shift_change 及后续域）共享，
不属于任何单个业务域；本包只依赖 ``gylapi.core``，不含 Flask / main / main_mz /
gylmodules 依赖。

模块划分：
- ``global_tools``  旧 global_tools.py 的全部公共方法：外部 HIS（PG/Oracle/SQLServer）、
  签名 / 云签、通知、医生同步、纯工具与 Excel。
- DB 工具不再单列模块：DbUtil / ThreadLocalDbPool 已合并到唯一的 DB 入口
  :mod:`gylapi.core.db`，本包仅重导出符号保持旧调用方不变。

**安全约定**：所有外部服务的凭据与端点均来自 ``GYL_*`` 配置（口令 SecretStr、
无默认值），且各自默认关闭；失败一律抛明确异常，绝不静默返回空列表/字典伪造数据。
可选第三方依赖（psycopg2 / oracledb / pyodbc / cryptography / pandas / openpyxl）延迟导入，
缺包不影响服务启动。

**旧 global_tools 中未照搬、改由新架构等价物承担的函数**：
- ``setup_logging`` → :mod:`gylapi.core.logging`（JSON 格式、多进程轮转、脱敏）
- ``api_response``  → :mod:`gylapi.api.legacy`（旧响应契约处理器，不再依赖 Flask）

与 ``gylapi.core.db`` 的关系：
- ``core/db.py`` 是唯一 DB 入口，内部同时提供两套实现：新架构底座
  ``Database``（连接池 + 依赖注入 + 读写区分重试 + 显式事务）与旧代码兼容工具
  ``DbUtil`` / ``ThreadLocalDbPool``（旧对象形态兼容工具，需显式传连接参数）。
  **新写代码一律用 Database**；本包重导出 DbUtil 系列只为兼容旧调用方。
"""

from __future__ import annotations

from ..core.db import (
    DbConnectionError,
    DbError,
    DbUtil,
    ThreadLocalDbPool,
)
from .global_tools import (
    DoctorSyncError,
    HisPgError,
    NotifyError,
    OracleDataError,
    OracleError,
    SignError,
    SqlServerError,
    call_new_his,
    call_new_his_pg,
    call_query_sqlserver,
    call_tijian_query,
    call_yangcheng_sign_serve,
    connect_oracle,
    encrypt_data,
    excel_to_jsons,
    fetch_doctor,
    fetch_yun_sign_img,
    get_oracle_pool,
    jsons_to_excel_pandas,
    legacy_global_tools,
    normalize_oracle_result,
    send_to_wx,
    socket_push,
    start_thread,
    timed_lru_cache,
    upload_sign_file,
    validate_params,
)

__all__ = [
    # db_util
    "DbConnectionError", "DbError", "DbUtil", "ThreadLocalDbPool",
    # global_tools - 异常
    "HisPgError", "OracleError", "OracleDataError", "SqlServerError", "SignError",
    "NotifyError", "DoctorSyncError",
    # global_tools - 外部 HIS
    "call_new_his_pg", "call_new_his", "connect_oracle", "get_oracle_pool",
    "call_query_sqlserver", "call_tijian_query",
    # global_tools - 签名
    "encrypt_data", "upload_sign_file", "fetch_yun_sign_img", "call_yangcheng_sign_serve",
    # global_tools - 通知
    "socket_push", "send_to_wx",
    # global_tools - 医生同步
    "fetch_doctor",
    # global_tools - 纯工具
    "start_thread", "timed_lru_cache", "validate_params", "normalize_oracle_result",
    "excel_to_jsons", "jsons_to_excel_pandas",
    # 旧对象形态兼容入口
    "legacy_global_tools",
]
