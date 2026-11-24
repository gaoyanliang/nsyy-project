"""初始化远程服务器上的 MySQL 数据库与表结构（不依赖 Docker）。

用法（在 nsyy-project 根目录执行）：
    python -m shm_medical.init_db           # 读取 shm_medical/.env 连接服务器，建库 + 建表
    python -m shm_medical.init_db --force   # 忽略已有表，重新执行建表语句（IF NOT EXISTS 安全）

说明：账号需具备 CREATE DATABASE 权限；若 DBA 已建好库，可只执行建表部分。
"""
import argparse
import re
import sys
from pathlib import Path

try:
    import pymysql
except ImportError:
    print("请先安装依赖：pip install -r requirements.txt")
    sys.exit(1)

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))

from shm_medical.config import settings  # noqa: E402


def strip_sql_comments(sql: str) -> str:
    sql = re.sub(r"/\*[\s\S]*?\*/", "", sql)
    sql = re.sub(r"^\s*--.*$", "", sql, flags=re.MULTILINE)
    return sql


def split_statements(sql: str):
    """按分号拆分建表语句（本项目 SQL 无存储过程/触发器，可直接拆分）。"""
    return [s.strip() for s in sql.split(";") if s.strip()]


def main():
    parser = argparse.ArgumentParser(description="初始化 MySQL 数据库")
    parser.add_argument("--force", action="store_true", help="显式重放建表语句")
    args = parser.parse_args()

    print(f"目标服务器：{settings.MYSQL_HOST}:{settings.MYSQL_PORT}")
    print(f"数据库：{settings.MYSQL_DATABASE}，用户：{settings.MYSQL_USER}")

    # 1) 先连服务器（不指定库）建库
    conn = pymysql.connect(
        host=settings.MYSQL_HOST,
        port=settings.MYSQL_PORT,
        user=settings.MYSQL_USER,
        password=settings.MYSQL_PASSWORD,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{settings.MYSQL_DATABASE}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        print("✅ 数据库已就绪")
    finally:
        conn.close()

    # 2) 连到目标库执行建表 SQL（跳过 CREATE DATABASE / USE）
    sql_file = PACKAGE_DIR / "sql" / "init.sql"
    raw = sql_file.read_text(encoding="utf-8")
    raw = strip_sql_comments(raw)
    statements = []
    for stmt in split_statements(raw):
        upper = stmt.upper()
        if upper.startswith("CREATE DATABASE") or upper.startswith("USE "):
            continue
        statements.append(stmt)

    conn = pymysql.connect(
        host=settings.MYSQL_HOST,
        port=settings.MYSQL_PORT,
        user=settings.MYSQL_USER,
        password=settings.MYSQL_PASSWORD,
        database=settings.MYSQL_DATABASE,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )
    try:
        with conn.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)
                m = re.match(r"CREATE TABLE IF NOT EXISTS\s+`?(\w+)`?", stmt, re.I)
                if m:
                    print(f"✅ 表 {m.group(1)} 已就绪")

            # 3) 已有表补列：对旧库自动加 deleted_at（CREATE IF NOT EXISTS 不会改已有表）
            for table in ("shm_voice_record", "shm_report_record"):
                cur.execute(f"SHOW COLUMNS FROM `{table}` LIKE 'deleted_at'")
                if not cur.fetchone():
                    cur.execute(
                        f"ALTER TABLE `{table}` ADD COLUMN deleted_at DATETIME DEFAULT NULL "
                        "COMMENT '软删除时间' AFTER created_at, ADD KEY idx_deleted (deleted_at)"
                    )
                    print(f"✅ 表 {table} 已补 deleted_at 字段")
                else:
                    print(f"   表 {table} 已有 deleted_at 字段")

            # 4) 语音表补 asr_session_id：用于把会话产生的 ASR 费用回填到语音记录
            cur.execute("SHOW COLUMNS FROM `shm_voice_record` LIKE 'asr_session_id'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE `shm_voice_record` ADD COLUMN asr_session_id VARCHAR(64) DEFAULT NULL "
                    "COMMENT '实时语音会话 ID，用于关联 ASR 费用' AFTER created_by, "
                    "ADD KEY idx_asr_session (comp_name, asr_session_id)"
                )
                print("✅ 表 shm_voice_record 已补 asr_session_id 字段")
            else:
                print("   表 shm_voice_record 已有 asr_session_id 字段")
    finally:
        conn.close()

    print(f"\n🎉 初始化完成（{'强制重放' if args.force else 'IF NOT EXISTS 幂等执行'}）")


if __name__ == "__main__":
    main()
