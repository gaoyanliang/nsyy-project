"""GYL 数据库底座：连接池 + 超时 + 有限重试 + 慢查询日志。

设计原则：
- 任何异常要么上抛，要么记入 ``gylapi.db`` 日志，不允许 except: pass。
- 只提供同步接口；在 async 路由中必须用 ``asyncio.to_thread`` 调用，避免阻塞事件循环。
- 重试策略区分读写：
  * 连接建立失败、只读查询失败 → 有限次数重试（指数退避）。
  * 写操作失败 → **不自动重试**，避免非幂等写入被重复执行；由调用方幂等键与事务兜底。
- SQL 参数一律走 pymysql 参数化，禁止字符串拼接。
- 日志只记录 SQL 模板与耗时，不记录参数值，防止口令/隐私进入日志。
- 连接池由 :func:`configure` 按配置初始化；未启用时拒绝执行并给出明确异常，不静默降级。

环境变量见 :mod:`gylapi.core.config`。
"""

from __future__ import annotations

import random
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Sequence

import pymysql
from pymysql.constants import CLIENT
from pymysql.cursors import DictCursor
from pymysql.err import InterfaceError, OperationalError

from .config import Settings, get_settings
from .logging import get_logger

logger = get_logger("gylapi.db")


class DatabaseUnavailable(RuntimeError):
    """DB 未配置、连接池不可用或连接失败到上限。"""


class DatabaseError(RuntimeError):
    """DB 执行失败（已记录日志，异常消息不含参数值）。"""


# 只对这些错误码重试：连接类 + 死锁 + 锁等待
_RETRYABLE_ERRNOS = frozenset({
    2003,  # Can't connect to MySQL server
    2006,  # MySQL server has gone away
    2013,  # Lost connection to MySQL server during query
    2055,  # Lost connection to MySQL server
    1040,  # Too many connections
    1205,  # Lock wait timeout exceeded
    1213,  # Deadlock found
})


def _safe_reason(exc: BaseException) -> str:
    """只返回异常类名，避免连接串/参数值进入日志或响应。"""
    return type(exc).__name__


def _safe_error_detail(exc: BaseException) -> str:
    """只返回 errno/sqlstate，便于定位 DataError 而不泄露患者数据。"""
    args = getattr(exc, "args", ())
    errno = args[0] if args and isinstance(args[0], int) else ""
    sqlstate = getattr(exc, "sqlstate", None) or ""
    parts = []
    if errno:
        parts.append(f"errno={errno}")
    if sqlstate:
        parts.append(f"sqlstate={sqlstate}")
    return " ".join(parts)


def _is_retryable_query_error(exc: BaseException) -> bool:
    """仅连接类/瞬时错误值得重试；SQL/参数类确定性错误重试只会刷屏。

    - InterfaceError：连接已失效，重连可恢复。
    - OperationalError：仅白名单 errno（断连/锁超时/死锁）可重试。
    - 其余（TypeError/KeyError/ProgrammingError/IntegrityError 等）一律不重试，
      重试 N 次仍是同一个确定性失败，属于纯噪音。
    """
    if isinstance(exc, InterfaceError):
        return True
    if isinstance(exc, OperationalError):
        return bool(exc.args) and exc.args[0] in _RETRYABLE_ERRNOS
    return False


class Database:
    """基于 dbutils.PooledDB 的同步数据库访问对象。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: Any = None

    # ---- 生命周期 ----
    def configure(self, settings: Settings | None = None) -> None:
        """按配置建立连接池。未启用时抛错，避免业务误用。

        ``settings`` 非空时**原地替换**本实例持有的配置（不新建实例）。
        全局 ``db`` 对象在 import 时就被 router 等模块绑定引用，一旦在
        lifespan 里被整体替换，引用方会继续持有未配置的旧实例。
        """
        if settings is not None:
            self._settings = settings
        if self._pool is not None:
            self.close()  # 重复配置先关闭旧池，避免连接泄漏
        if not self._settings.db_enabled:
            raise DatabaseUnavailable("DB is disabled (GYL_DB_ENABLED=false)")
        if not self._settings.db_user:
            raise DatabaseUnavailable("DB user is empty; inject GYL_DB_USER/GYL_DB_PASSWORD")
        try:
            from dbutils.pooled_db import PooledDB
            import pymysql
        except ImportError as exc:  # pragma: no cover - 生产锁已包含
            raise DatabaseUnavailable(f"DB driver missing: {_safe_reason(exc)}") from exc

        self._pool = PooledDB(
            creator=pymysql,
            mincached=self._settings.db_pool_mincached,
            maxcached=self._settings.db_pool_maxcached,
            maxconnections=self._settings.db_pool_maxconn,
            blocking=True,
            maxusage=self._settings.db_pool_recycle,
            setsession=[],
            ping=1,
            # _query() 的 dict(rows) / list(rows) 依赖游标返回 dict；
            # 不设此项时 PyMySQL 默认 Cursor 返回 tuple，查询会抛 TypeError。
            cursorclass=DictCursor,
            **self._settings.db_connect_kwargs(),
        )
        logger.info(
            "db_pool_ready host=%s port=%s user=%s database=%s maxconn=%s",
            self._settings.db_host,
            self._settings.db_port,
            self._settings.db_user,
            self._settings.db_name,
            self._settings.db_pool_maxconn,
        )

    def close(self) -> None:
        """关闭连接池；未初始化时静默返回（幂等关闭）。"""
        pool = self._pool
        self._pool = None
        if pool is None:
            return
        closer = getattr(pool, "close", None)
        if callable(closer):
            closer()
        logger.info("db_pool_closed")

    @property
    def configured(self) -> bool:
        return self._pool is not None

    # ---- 连接与探针 ----
    def _connection(self) -> Any:
        if self._pool is None:
            raise DatabaseUnavailable("DB pool not configured; call configure() first")
        return self._pool.connection()

    def ping(self) -> None:
        """就绪探针：取连接执行 SELECT 1，失败抛 DatabaseUnavailable（消息脱敏）。"""
        conn = None
        try:
            conn = self._connection()
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        except Exception as exc:
            logger.warning("db_ping_failed reason=%s", _safe_reason(exc))
            raise DatabaseUnavailable(f"ping failed: {_safe_reason(exc)}") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception as exc:  # pragma: no cover - 关闭失败只记录
                    logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))

    # ---- 执行 ----
    def _log_slow(self, sql: str, elapsed_ms: float, rows: int) -> None:
        if elapsed_ms >= self._settings.db_slow_ms:
            logger.warning(
                "db_slow_query elapsed_ms=%s rows=%s sql=%s",
                round(elapsed_ms, 2),
                rows,
                " ".join(sql.split()),
            )

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """显式事务上下文：成功提交，任何异常回滚并上抛。"""
        conn = self._connection()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception as rb_exc:  # pragma: no cover
                logger.error("db_rollback_failed reason=%s", _safe_reason(rb_exc))
            logger.error("db_transaction_rolled_back reason=%s", _safe_reason(exc))
            raise
        finally:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover
                logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None = None,
    ) -> int:
        """执行写操作（INSERT/UPDATE/DELETE），返回受影响行数。**不自动重试**。"""
        started = time.perf_counter()
        conn = self._connection()
        try:
            with conn.cursor() as cur:
                rowcount = cur.execute(sql, params) if params is not None else cur.execute(sql)
            conn.commit()
            self._log_slow(sql, (time.perf_counter() - started) * 1000, rowcount or 0)
            return int(rowcount or 0)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception as rb_exc:  # pragma: no cover
                logger.error("db_rollback_failed reason=%s", _safe_reason(rb_exc))
            logger.error("db_execute_failed reason=%s sql=%s", _safe_reason(exc), " ".join(sql.split()))
            raise DatabaseError(f"execute failed: {_safe_reason(exc)}") from exc
        finally:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover
                logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))

    def execute_many(
        self,
        sql: str,
        params: Sequence[Sequence[Any]] | Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        """批量执行写操作，返回受影响行数。**不自动重试**。

        供交接班批量入库使用（原 ``DbUtil.execute_many`` 的替代）。
        语义与 :meth:`execute` 一致：成功提交，任何异常回滚并抛
        :class:`DatabaseError`，不打印参数值，不对写操作做重试。
        """
        started = time.perf_counter()
        conn = self._connection()
        try:
            with conn.cursor() as cur:
                rowcount = (
                    cur.executemany(sql, params)
                    if params is not None
                    else cur.executemany(sql)
                )
            conn.commit()
            self._log_slow(sql, (time.perf_counter() - started) * 1000, rowcount or 0)
            return int(rowcount or 0)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception as rb_exc:  # pragma: no cover
                logger.error("db_rollback_failed reason=%s", _safe_reason(rb_exc))
            logger.error(
                "db_execute_many_failed reason=%s sql=%s",
                _safe_reason(exc),
                " ".join(sql.split()),
            )
            raise DatabaseError(f"execute_many failed: {_safe_reason(exc)}") from exc
        finally:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover
                logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))

    def execute_many_transactional(
        self,
        statements: Sequence[tuple[str, Sequence[Sequence[Any]] | Sequence[Mapping[str, Any]] | None]],
    ) -> None:
        """在**同一个事务**内顺序执行多批写操作，全部成功才提交。

        供交接班三张表（患者/人数/床位）原子落库使用：任一批失败即整体回滚，
        避免"患者写入成功但人数失败"留下半成品数据。写操作不重试。

        ``statements`` 每项为 ``(sql, params)``；空参数批次会被跳过。
        异常包装为 :class:`DatabaseError`（消息不含参数值）。
        """
        if not statements:
            return
        conn = self._connection()
        try:
            with conn.cursor() as cur:
                for sql, params in statements:
                    if not params:
                        continue
                    if params is not None:
                        cur.executemany(sql, params)
                    else:
                        cur.executemany(sql)
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception as rb_exc:  # pragma: no cover
                logger.error("db_rollback_failed reason=%s", _safe_reason(rb_exc))
            logger.error(
                "db_batch_transaction_rolled_back reason=%s %s",
                _safe_reason(exc), _safe_error_detail(exc),
            )
            raise DatabaseError(f"batch transaction failed: {_safe_reason(exc)}") from exc
        finally:
            try:
                conn.close()
            except Exception as exc:  # pragma: no cover
                logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))

    def query_one(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """查询单行；连接类/只读失败按配置有限重试。"""
        return self._query(sql, params, one=True)

    def query_all(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """查询多行；连接类/只读失败按配置有限重试。"""
        return self._query(sql, params, one=False)  # type: ignore[return-value]

    def _query(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None,
        *,
        one: bool,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        attempts = max(1, self._settings.db_retries + 1)
        last_exc: BaseException | None = None
        last_attempt = 0
        for attempt in range(1, attempts + 1):
            last_attempt = attempt
            started = time.perf_counter()
            conn = None
            try:
                conn = self._connection()
                with conn.cursor() as cur:
                    cur.execute(sql, params) if params is not None else cur.execute(sql)
                    rows = cur.fetchone() if one else cur.fetchall()
                self._log_slow(sql, (time.perf_counter() - started) * 1000, 1 if rows else 0)
                return dict(rows) if (one and rows) else (list(rows) if rows else (None if one else []))
            except Exception as exc:
                last_exc = exc
                retryable = _is_retryable_query_error(exc)
                # 仅最终失败打 warning；中间重试降为 debug，避免同一错误刷屏。
                # 确定性错误（参数/SQL 类型等）更只记一次 error，立即上抛。
                if retryable and attempt < attempts:
                    logger.debug(
                        "db_query_retry attempt=%s/%s reason=%s sql=%s",
                        attempt,
                        attempts,
                        _safe_reason(exc),
                        " ".join(sql.split()),
                    )
                    time.sleep(0.05 * (2 ** (attempt - 1)))
                    continue
                logger.error(
                    "db_query_failed attempts=%s reason=%s retryable=%s sql=%s",
                    attempt,
                    _safe_reason(exc),
                    retryable,
                    " ".join(sql.split()),
                )
                if not retryable:
                    break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception as exc:  # pragma: no cover
                        logger.warning("db_conn_close_failed reason=%s", _safe_reason(exc))
        raise DatabaseError(f"query failed after {last_attempt} attempts: {_safe_reason(last_exc)}") from last_exc


# 进程内默认实例；未 configure 时所有执行接口抛 DatabaseUnavailable。
db = Database(get_settings())


def configure_database(settings: Settings | None = None) -> Database:
    """按配置初始化全局 DB 连接池。

    **原地配置，绝不替换** ``db`` 对象：router 与就绪探针在模块 import 时
    就绑定了它的引用，整体替换会造成引用分裂（部分持有已配置新实例、
    部分持有未配置旧实例）。幂等：已配置且 settings 未变时直接返回。
    """
    if settings is not None and db.configured and db._settings is settings:
        return db
    db.configure(settings)
    return db


def shutdown_database() -> None:
    """关闭全局 DB 连接池（幂等）。"""
    db.close()


# ============================================================
#  兼容工具：DbUtil / ThreadLocalDbPool
# ------------------------------------------------------------
#  供尚未改造的调用方使用，与 Database 共存于同一模块，对外只认
#  ``gylapi.core.db`` 一个 DB 入口。
#  行为约定：execute 失败返回 -1、query 失败默认返回 None/()；
#  新写代码请用 Database（失败抛错 + 参数化）。
# ============================================================

class DbError(Exception):
    """数据库异常基类"""
    pass


class DbConnectionError(DbError):
    """连接类错误（可重试）"""
    pass


class DbUtil:
    """
    生产级 MySQL 工具类（旧代码兼容实现）。

    设计约定：
    - 每个实例对应一个独立连接，实例内部**不是线程安全**的；
      多线程场景请每个线程一个实例（用 ThreadLocalDbPool）。
    - 上下文管理器 `with DbUtil(...) as db:` 自动关闭。
    - `execute` / `query_*` 均支持 `args` 参数化，务必使用参数化防注入。
    - execute 失败返回 -1、query 失败返回 None/()；需区分"真空"与
      "查询失败"时传 `strict=True`，失败会抛 :class:`DbError`。
    """

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        database: str,
        port: int = 3306,
        connect_timeout: int = 5,
        read_timeout: int = 30,
        write_timeout: int = 30,
        max_retries: int = 2,
        retry_delay: float = 0.5,
        connect_retries: int = 3,
        max_idle_time: int = 300,
        max_lifetime: int = 1800,
        slow_query_threshold: float = 2.0,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.connect_retries = connect_retries
        self.max_idle_time = max_idle_time
        self.max_lifetime = max_lifetime
        self.slow_query_threshold = slow_query_threshold

        self._conn = None
        self._cursor = None
        self._created_at = 0.0
        self._last_used = 0.0
        self._in_tx = False

    # ---- 连接管理 ----
    def _connect(self):
        last_err = None
        for attempt in range(self.connect_retries):
            try:
                self._conn = pymysql.connect(
                    host=self.host,
                    port=self.port,
                    user=self.user,
                    password=self.password,
                    database=self.database,
                    connect_timeout=self.connect_timeout,
                    read_timeout=self.read_timeout,
                    write_timeout=self.write_timeout,
                    cursorclass=DictCursor,
                    autocommit=False,
                    client_flag=CLIENT.MULTI_STATEMENTS,
                )
                self._cursor = self._conn.cursor()
                now = time.monotonic()
                self._created_at = now
                self._last_used = now
                logger.debug(
                    "数据库连接成功: %s:%s/%s", self.host, self.port, self.database
                )
                return
            except Exception as e:
                last_err = e
                if not self._is_retryable(e):
                    break
                if attempt < self.connect_retries - 1:
                    sleep = self.retry_delay * (2 ** attempt) + random.uniform(0, 0.1)
                    logger.warning(
                        "数据库连接失败 (尝试 %d/%d)，%.2fs 后重试: %s",
                        attempt + 1, self.connect_retries, sleep, e,
                    )
                    time.sleep(sleep)

        logger.error(
            "数据库连接最终失败: %s:%s/%s, 错误: %s",
            self.host, self.port, self.database, last_err,
        )
        raise DbConnectionError(str(last_err)) from last_err

    def _close_resources(self):
        if self._cursor is not None:
            try:
                self._cursor.close()
            except Exception:
                pass
            self._cursor = None

        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

        self._in_tx = False
        self._created_at = 0.0
        self._last_used = 0.0

    def _ensure_connection(self):
        now = time.monotonic()

        if self._conn is None or not getattr(self._conn, "open", False):
            self._close_resources()
            self._connect()
            return

        if (
            self.max_idle_time > 0
            and self._last_used > 0
            and now - self._last_used > self.max_idle_time
        ):
            logger.debug("连接空闲超过 %ss，主动重连", self.max_idle_time)
            self._close_resources()
            self._connect()
            return

        if (
            self.max_lifetime > 0
            and self._created_at > 0
            and now - self._created_at > self.max_lifetime
        ):
            logger.debug("连接超过最大生命周期 %ss，主动重连", self.max_lifetime)
            self._close_resources()
            self._connect()
            return

        try:
            self._conn.ping(reconnect=False)
        except Exception:
            logger.debug("连接 ping 失败，主动重连")
            self._close_resources()
            self._connect()

    def _is_retryable(self, e: BaseException) -> bool:
        if isinstance(e, InterfaceError):
            return True
        if isinstance(e, OperationalError):
            return bool(e.args) and e.args[0] in _RETRYABLE_ERRNOS
        return False

    # ---- 上下文管理器 ----
    def __enter__(self):
        self._ensure_connection()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None and self._conn is not None and self._in_tx:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self._close_resources()

    def close(self):
        self._close_resources()

    def __del__(self):
        try:
            self._close_resources()
        except Exception:
            pass

    # ---- 写操作 ----
    def execute(self, sql, args=None, need_commit=False, print_log=True):
        """单条 SQL（INSERT/UPDATE/DELETE）。返回 lastrowid，失败返回 -1。"""
        return self._execute_with_retry(
            sql, args, need_commit, is_many=False, print_log=print_log
        )

    def execute_many(self, sql, args=None, need_commit=False, print_log=True):
        """批量执行。args 必须是 list[tuple]。"""
        return self._execute_with_retry(
            sql, args, need_commit, is_many=True, print_log=print_log
        )

    def _execute_with_retry(self, sql, args, need_commit, is_many, print_log):
        for attempt in range(self.max_retries + 1):
            try:
                self._ensure_connection()
                start = time.monotonic()

                if is_many:
                    self._cursor.executemany(sql, args)
                elif args is None:
                    self._cursor.execute(sql)
                else:
                    self._cursor.execute(sql, args)

                last_rowid = self._cursor.lastrowid

                if need_commit and not self._in_tx:
                    self._conn.commit()

                self._last_used = time.monotonic()
                elapsed = self._last_used - start
                if elapsed > self.slow_query_threshold:
                    logger.warning("慢查询 (%.2fs): %s", elapsed, sql[:200])
                return last_rowid

            except Exception as e:
                retryable = self._is_retryable(e)

                if not retryable:
                    if need_commit and self._conn and not self._in_tx:
                        try:
                            self._conn.rollback()
                        except Exception:
                            pass
                    if print_log:
                        logger.error("SQL执行失败（不可重试）: %s, SQL: %s", e, sql)
                    else:
                        logger.debug("SQL执行失败: %s", e)
                    return -1

                if attempt < self.max_retries:
                    sleep = self.retry_delay * (2 ** attempt) + random.uniform(0, 0.1)
                    if print_log:
                        logger.warning(
                            "SQL执行失败 (可重试 %d/%d)，%.2fs 后重试: %s",
                            attempt + 1, self.max_retries + 1, sleep, e,
                        )
                    self._close_resources()
                    time.sleep(sleep)
                    continue

                if need_commit and self._conn and not self._in_tx:
                    try:
                        self._conn.rollback()
                    except Exception:
                        pass
                logger.error(
                    "SQL执行最终失败 (重试 %d 次后放弃): %s, SQL: %s",
                    self.max_retries, e, sql,
                )
                return -1

        return -1

    # ---- 读操作 ----
    def query_one(self, sql, args=None, print_log=True, strict=False):
        """查询单条，返回 dict 或 None。strict=True 时失败抛 DbError。"""
        return self._query_with_retry(sql, args, fetch_one=True, print_log=print_log, strict=strict)

    def query_all(self, sql, args=None, print_log=True, strict=False):
        """查询多条，返回 tuple[dict]。strict=True 时失败抛 DbError。"""
        return self._query_with_retry(sql, args, fetch_one=False, print_log=print_log, strict=strict)

    def _query_with_retry(self, sql, args, fetch_one, print_log, strict=False):
        """
        strict=False（默认，兼容旧调用）: 失败返回 None/()，调用方需自行判空。
        strict=True（写路径/需区分"真空"与"查询失败"的场景）: 失败抛 DbError。
        """
        for attempt in range(self.max_retries + 1):
            try:
                self._ensure_connection()
                start = time.monotonic()

                if args is None:
                    self._cursor.execute(sql)
                else:
                    self._cursor.execute(sql, args)

                result = self._cursor.fetchone() if fetch_one else self._cursor.fetchall()

                self._last_used = time.monotonic()
                elapsed = self._last_used - start
                if elapsed > self.slow_query_threshold:
                    logger.warning("慢查询 (%.2fs): %s", elapsed, sql[:200])
                return result

            except Exception as e:
                retryable = self._is_retryable(e)

                if not retryable:
                    if print_log:
                        logger.warning("查询失败（不可重试）: %s, SQL: %s", e, sql)
                    else:
                        logger.debug("查询失败: %s", e)
                    if strict:
                        raise DbError(f"查询失败（不可重试）: {e}") from e
                    return None if fetch_one else ()

                if attempt < self.max_retries:
                    sleep = self.retry_delay * (2 ** attempt)
                    if print_log:
                        logger.warning(
                            "查询失败 (可重试 %d/%d)，%.2fs 后重试: %s",
                            attempt + 1, self.max_retries + 1, sleep, e,
                        )
                    self._close_resources()
                    time.sleep(sleep)
                    continue

                logger.error("查询最终失败: %s, SQL: %s", e, sql)
                if strict:
                    raise DbError(f"查询最终失败: {e}") from e
                return None if fetch_one else ()

        if strict:
            raise DbError("查询失败：重试循环异常退出")
        return None if fetch_one else ()

    # ---- 事务 ----
    @contextmanager
    def transaction(self):
        """
        事务上下文。内部的 execute/query 不会自动 commit，
        由 with 块结束时统一 commit / 异常时 rollback。
        """
        self._ensure_connection()
        self._in_tx = True
        try:
            yield self
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._in_tx = False


class ThreadLocalDbPool:
    """每个线程一个 DbUtil，避免跨线程共享连接（旧代码兼容）。"""

    def __init__(self, host, user, password, database, port=3306, **kwargs):
        self._config = {
            "host": host,
            "user": user,
            "password": password,
            "database": database,
            "port": port,
            **kwargs,
        }
        self._local = threading.local()

    def get_connection(self) -> DbUtil:
        db = getattr(self._local, "db", None)
        if db is None:
            db = DbUtil(**self._config)
            self._local.db = db
        return db

    def close(self):
        db = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None
