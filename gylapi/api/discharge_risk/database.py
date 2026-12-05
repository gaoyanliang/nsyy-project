"""discharge_risk 域数据库会话（FastAPI 版）。

对应旧 ``gylmodules/discharge_risk/database.py``：
- 旧实现用 ``flask.g`` 存 session；此处改为按请求依赖注入，session 用后即关。
- engine 参数（pool_pre_ping / pool_recycle / reset_on_return）逐字保留。
- 连接串来自 ``GYL_DR_DATABASE_URL``，未配置则显式报错。
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

from ..legacy import LegacyBizError
from .config import DATABASE_URL

_engine: Any = None
_SessionLocal: Any = None


def _init() -> None:
    global _engine, _SessionLocal
    if _engine is not None:
        return
    if not DATABASE_URL:
        raise LegacyBizError("discharge_risk 数据库未配置：请注入 GYL_DR_DATABASE_URL")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    _engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_reset_on_return=None,
        future=True,
    )
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, future=True)


def make_session() -> Any:
    """创建独立 Session，供 cron/脚本调用方使用（用完须自行 close）。"""
    _init()
    return _SessionLocal()


def get_session() -> Generator[Any, None, None]:
    """FastAPI 依赖：每个请求一个独立 session，结束即关闭。"""
    session = make_session()
    try:
        yield session
    finally:
        session.close()


def shutdown() -> None:
    """应用关闭时释放 engine 连接池（幂等）。"""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
