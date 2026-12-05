"""交接班模块迁移到新架构 Database 的契约测试。

锁定 2026-12-03 的迁移结果：
- server.py / task.py 不再有 DbUtil，统一用 gylapi.core.db.db 全局单例。
- GYL_DB_ENABLED=false 时接口明确失败，不静默返回空数据。
- cron 入口 __main__ 显式 configure_database + try/finally shutdown_database。
- 含住院号/医生姓名/患者病情的 SQL 已参数化。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gylapi.api.shift_change import server as scs_server
from gylapi.api.shift_change import task as scs_task
from gylapi.core import db as db_module
from gylapi.main import create_app

PKG_DIR = Path(__file__).resolve().parents[1] / "api" / "shift_change"


def _source(name: str) -> str:
    return (PKG_DIR / name).read_text(encoding="utf-8")


def test_no_dbutil_remains_in_business_files() -> None:
    """用 AST 检查真实的 DbUtil 引用，忽略文档注释里的历史说明。"""
    for name in ("server.py", "task.py"):
        tree = ast.parse(_source(name))
        used = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "DbUtil"
        }
        assert not used, f"{name} 仍有 DbUtil 引用"
        # 确认没有真实的 with 语句使用 DbUtil（AST 层，忽略文档字符串）
        with_calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.With)
            and any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "DbUtil"
                for item in node.items
            )
        ]
        assert not with_calls, f"{name} 仍有 with DbUtil(...)"


def test_business_modules_bind_global_db_singleton() -> None:
    assert scs_server.db is db_module.db
    assert scs_task.db is db_module.db


def test_no_need_commit_or_args_keyword_remains() -> None:
    for name in ("server.py", "task.py"):
        source = _source(name)
        assert "need_commit=" not in source, f"{name} 仍有 need_commit"
        assert "args=" not in source, f"{name} 仍有 args= 关键字（应为 params=）"


def test_three_table_writes_use_single_transaction() -> None:
    """三张表写入必须走单事务批量接口，不能各自独立自动提交。"""
    source = _source("task.py")
    assert "db.execute_many_transactional(write_batch)" in source
    # 三批数据都加入同一 write_batch，而不是各自 db.execute_many
    assert source.count("write_batch.append(") == 3
    assert "db.execute_many(" not in source


def test_reg_sqls_empty_is_explicit_error() -> None:
    """配置表为空必须抛错，不允许 reg_sqls={} 导致后续 AttributeError 被吞。"""
    source = _source("task.py")
    assert source.count("交接班 SQL 配置表 scs_reg_sql 为空") == 2


def test_cron_main_initializes_and_closes_db() -> None:
    """cron 独立进程没有 lifespan，__main__ 必须自己建池并 try/finally 关闭。"""
    tree = ast.parse(_source("task.py"))
    main_block = None
    for node in tree.body:
        if isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'":
            main_block = node
            break
    assert main_block is not None, "缺少 __main__ 块"
    body_src = ast.unparse(main_block)
    assert "configure_database()" in body_src
    assert "shutdown_database()" in body_src
    assert "try" in body_src and "finally" in body_src, "关闭连接必须在 finally 中"


def test_task_script_mode_sets_package_for_relative_imports() -> None:
    """PyCharm 以脚本路径直接运行 task.py 时，必须补齐包上下文才能相对导入。"""
    import runpy

    ns = runpy.run_path(str(PKG_DIR / "task.py"), run_name="_gyl_import_probe")
    assert ns["__package__"] == "gylapi.api.shift_change"
    assert ns["db"] is db_module.db


def test_write_fields_are_clipped_to_db_column_width() -> None:
    """诊断等 varchar 字段超长时裁剪，避免 MySQL 严格模式 DataError 回滚整批。"""
    assert scs_task._clip_for_db("x" * 263, "zhenduan") == "x" * 255
    assert scs_task._clip_for_db("短诊断", "zhenduan") == "短诊断"
    assert scs_task._clip_for_db(12345, "zhenduan") == 12345
    assert scs_task._clip_for_db("y" * 80, "patient_dept") == "y" * 50


def test_db_disabled_returns_explicit_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """DB 未启用时交接班接口返回 code=50000，不伪造空数据。"""
    monkeypatch.setenv("GYL_FEATURE_SHIFT_CHANGE", "true")
    monkeypatch.setenv("GYL_DB_ENABLED", "false")
    client = TestClient(create_app())
    resp = client.post(
        "/scs/shift_change_report",
        json={"start_date": "2026-11-01", "end_date": "2026-11-30", "shift_type": "1"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 50000
    assert "data" not in body
    assert "res" in body


def test_patient_identifiers_are_parameterized() -> None:
    """住院号、医生姓名、患者病情不得出现在 SQL 模板字符串里。"""
    source = _source("server.py")
    assert "zhuyuanhao = %s" in source
    assert "zhuyuanhao = '{zhuyuanhao}'" not in source
    assert "doctor_name like %s" in source
    assert "doctor_name like '%{doctor_name}%'" not in source
    assert "set_condition.append(f\"{key} = %s\")" in source
    assert 'f"{key} = \'{value}\'"' not in source


def test_single_run_does_not_swallow_exceptions() -> None:
    """/refresh_shift_data 不得假成功：single_run 必须向上抛异常。"""
    source = _source("task.py")
    # single_run_shift_change 的 except 必须 re-raise，不能只 log_dept_exception 后返回
    import ast

    tree = ast.parse(source)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "single_run_shift_change"
    )
    fn_src = ast.unparse(fn)
    tail = fn_src[fn_src.rfind("except Exception"):]
    assert "raise" in tail, "single_run_shift_change 吞掉了异常，接口会返回假成功"


def test_timed_task_aggregates_dept_failures() -> None:
    """任一分科室失败必须聚合上抛，cron 才不会静默成功。"""
    source = _source("task.py")
    assert "交接班批量任务有" in source
    assert "failures: list[str] = []" in source
    assert source.count("except Exception:\n        # 顶层异常向上抛") >= 1 or "raise\n    finally:\n        release_lock(redis_client, TIMED_LOCK" in source


def test_cron_exits_nonzero_on_failure() -> None:
    """cron __main__ 失败必须 sys.exit(1)，成功 sys.exit(0)。"""
    import ast

    tree = ast.parse(_source("task.py"))
    main_block = next(
        n for n in tree.body
        if isinstance(n, ast.If) and ast.unparse(n.test) == "__name__ == '__main__'"
    )
    src = ast.unparse(main_block)
    assert "sys.exit(exit_code)" in src
    assert "exit_code = 1" in src and "exit_code = 0" in src
