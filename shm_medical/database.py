"""MySQL 连接池（PyMySQL + 队列式连接池，线程安全）。"""
import queue
import threading
import logging
from contextlib import contextmanager
from typing import Optional

import pymysql
import pymysql.cursors

from .config import settings

logger = logging.getLogger(__name__)


class MySQLPool:
    _instance: Optional["MySQLPool"] = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def init(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self._pool = queue.Queue(maxsize=settings.MYSQL_POOL_SIZE)
            for _ in range(settings.MYSQL_POOL_SIZE):
                self._pool.put(self._create_connection())
            self._initialized = True
            logger.info(f"MySQL 连接池初始化完成，大小={settings.MYSQL_POOL_SIZE}")

    def _create_connection(self):
        return pymysql.connect(
            host=settings.MYSQL_HOST,
            port=settings.MYSQL_PORT,
            user=settings.MYSQL_USER,
            password=settings.MYSQL_PASSWORD,
            database=settings.MYSQL_DATABASE,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
            connect_timeout=10,
            read_timeout=30,
            write_timeout=30,
        )

    @contextmanager
    def connection(self):
        self.init()
        conn = self._pool.get(timeout=30)
        try:
            try:
                conn.ping(reconnect=True)
            except Exception:
                conn = self._create_connection()
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._pool.put(conn)

    @contextmanager
    def cursor(self):
        with self.connection() as conn:
            with conn.cursor() as cur:
                yield cur

    def execute(self, sql: str, params=None):
        with self.cursor() as cur:
            cur.execute(sql, params)
            return cur.lastrowid, cur.rowcount

    def query_one(self, sql: str, params=None):
        with self.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def query_all(self, sql: str, params=None):
        with self.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


db = MySQLPool()
