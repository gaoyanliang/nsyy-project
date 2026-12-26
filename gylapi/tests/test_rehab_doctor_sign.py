"""康复医生电子签名编排单元测试。

不连真实云签/时间戳/DB：mock 掉外部调用与存储，验证：
- sign_push 参数齐全（type/bizSn/msg/desc/user_id）
- 时间戳 ts_gene 被调用一次
- 签名图获取失败时抛 SignError、不发签名
- 文书回填写入 image 字段 + signed 状态
"""

from __future__ import annotations

import base64
import json
from unittest.mock import MagicMock, patch

import pytest

from gylapi.api.rehab.record import doctor_sign as ds

SIGN_BASE = "t72.f4"
SIGN_IMG_TOKEN = base64.b64encode(b"/home/cc/att/2026/doctor-sign.png").decode("ascii")
SIGN_VALUE = ds._SIGN_VALUE_PREFIX + SIGN_IMG_TOKEN


def _role_schema(base: str = SIGN_BASE, *, dynamic: bool = False):
    """提供带 role=doctor_sign 的模板 schema，供字段校验与状态推导使用。"""
    part = {"key": base, "type": "textarea", "label": "治疗师签名", "role": "doctor_sign"}
    if dynamic:
        block = {"kind": "repeat", "cells": [{"parts": [
            {"key": "t72.f1", "type": "date", "label": "日期"}, part,
        ]}]}
    else:
        block = {"kind": "table", "rows": [{"cells": [{"parts": [part]}]}]}
    return {"blocks": [block]}


def _role_db(base: str = SIGN_BASE, *, dynamic: bool = False):
    db = MagicMock()
    schema = _role_schema(base, dynamic=dynamic)

    def query_one(sql, params=None):
        if "rehab_form_record" in sql:
            return {"template_id": 72}
        if "rehab_form_template" in sql:
            return {"schema_json": json.dumps(schema, ensure_ascii=False)}
        return None

    db.query_one.side_effect = query_one
    return db


def _form_with_record(values: dict, *, dynamic: bool = False, status: str = "submitted"):
    form = MagicMock()
    form.get_record.return_value = {"template_id": 72, "values": values, "status": status}
    form.get_template.return_value = {
        "schema_json": json.dumps(_role_schema(dynamic=dynamic), ensure_ascii=False)
    }
    return form


def _mock_store():
    store = MagicMock()
    store.latest_valid_sign.return_value = None
    store.has_valid_sign.return_value = False
    store.ensure_sign_attempt.return_value = {
        "sign_id": 1, "biz_sn": "biz-sn-1", "attempt_no": 1, "sign_state": "pending",
    }
    return store

from gylapi.common.global_tools import SignError


def test_sign_failure_marks_failed_and_retry_reuses_biz_sn(monkeypatch):
    """云签失败落 failed；重试复用同一 pending 尝试与 bizSn，不重复落签名日志。"""
    store = _mock_store()
    pending = {"sign_id": 9, "biz_sn": "stable-biz", "attempt_no": 1, "sign_state": "failed"}
    store.ensure_sign_attempt.return_value = pending
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: _form_with_record({}))
    monkeypatch.setattr(ds, "db", _role_db())
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "")
    push = MagicMock(side_effect=[SignError("云签拒绝"), {"ok": 1}, {"ts": "t"}])
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", push)

    with pytest.raises(SignError, match="云签拒绝"):
        ds.doctor_sign(
            user_id="u0392", user_name="王医生", biz_type="record", biz_id="304",
            msg="", operator="王医生", record_id="304", sign_field=SIGN_BASE,
        )
    store.fail_sign.assert_called_once_with(sign_id=9, error="云签拒绝")

    result = ds.doctor_sign(
        user_id="u0392", user_name="王医生", biz_type="record", biz_id="304",
        msg="", operator="王医生", record_id="304", sign_field=SIGN_BASE,
    )
    assert result["biz_sn"] == "stable-biz"
    assert push.call_args_list[0].args[0]["bizSn"] == "stable-biz"
    assert push.call_args_list[1].args[0]["bizSn"] == "stable-biz"
    assert store.ensure_sign_attempt.call_count == 2
    store.complete_sign.assert_called_once()


def test_get_doctor_sign_img_uses_unique_upsert(monkeypatch):
    db = MagicMock()
    db.query_one.side_effect = [None, {"sign_img": SIGN_IMG_TOKEN}]
    monkeypatch.setattr(ds, "db", db)
    monkeypatch.setattr(ds, "fetch_yun_sign_img", lambda uid: "base64")
    monkeypatch.setattr(ds, "upload_sign_file", lambda img, is_pdf=False: SIGN_IMG_TOKEN)
    assert ds.get_doctor_sign_img("u0392") == SIGN_IMG_TOKEN
    sql = db.execute.call_args.args[0]
    assert "ON DUPLICATE KEY UPDATE" in sql


def test_sign_state_uses_complete_repeat_rows():
    """应签集合由 repeat 实际行号决定；签名位缺 key 也不能被判为已签完。"""
    schema = _role_schema(dynamic=True)
    values = {
        "t72.f1#0": "2026-12-23",
        "t72.f1#1": "2026-12-24",
        SIGN_BASE + "#0": SIGN_VALUE,
    }
    signed, expected = ds.derive_sign_state(schema, values)
    assert expected == [SIGN_BASE + "#0", SIGN_BASE + "#1"]
    assert signed is False


def test_sign_state_only_accepts_controlled_signature_marker():
    """普通文本、裸 base64 路径、任意 .png 文本都不能再被当作签名。"""
    schema = _role_schema()
    raw_token = SIGN_IMG_TOKEN
    fake_png = base64.b64encode(b"ordinary-name.png").decode("ascii")
    for value in ("/home/cc/att/x.png", raw_token, fake_png, "data:image/png;base64,xxx", "王医生.png"):
        signed, expected = ds.derive_sign_state(schema, {SIGN_BASE: value})
        assert expected == [SIGN_BASE]
        assert signed is False
    assert ds.derive_sign_state(schema, {SIGN_BASE: SIGN_VALUE})[0] is True


def test_validate_sign_field_rejects_non_numeric_record_id(monkeypatch):
    monkeypatch.setattr(ds, "db", MagicMock())
    with pytest.raises(SignError, match="record_id 格式错误"):
        ds._validate_sign_field("abc", SIGN_BASE)


def test_build_sign_msg_binds_patient_and_record():
    msg = ds.build_sign_msg(
        biz_type="assessment", patient_name="赵雷", visit_no="6045527", record_id="123"
    )
    assert "康复评定签名" in msg
    assert "赵雷" in msg and "6045527" in msg and "123" in msg


def test_doctor_sign_calls_push_and_timestamp(monkeypatch):
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "主任医师")
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", MagicMock(
        side_effect=[{"isTrust": 2, "cert": "c", "signValue": "s"}, {"ts": "ts-val"}]))

    store = _mock_store()
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    form = _form_with_record({"诊断": "腰椎间盘突出"})
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    monkeypatch.setattr(ds, "db", _role_db())

    result = ds.doctor_sign(
        user_id="13800138000", user_name="王医生", biz_type="assessment",
        biz_id="88", msg="", operator="王医生", patient_name="赵雷",
        visit_no="6045527", record_id="123", sign_field=SIGN_BASE, backfill=True,
    )

    calls = ds.call_yangcheng_sign_serve.call_args_list
    assert len(calls) == 2
    push = calls[0].args[0]
    assert push["type"] == "sign_push" and push["user_id"] == "13800138000"
    assert push["bizSn"] and push["msg"] and push["desc"]
    assert calls[1].args[0]["type"] == "ts_gene"
    assert calls[1].kwargs.get("ts_sign") is True

    assert result["sign_img"] == SIGN_IMG_TOKEN
    assert result["ts_sign_ret"] == {"ts": "ts-val"}
    assert store.complete_sign.call_args.kwargs["sign_data"]["ts_sign_ret"] == {"ts": "ts-val"}
    assert store.complete_sign.call_args.kwargs["sign_data"]["biz_sn"] == "biz-sn-1"
    assert result["backfilled"] is True
    # 回填保留原字段，写入签名 image + 时间 + 姓名
    written = form.update_record.call_args.args[1]
    assert written["诊断"] == "腰椎间盘突出"
    assert written[SIGN_BASE] == SIGN_VALUE
    assert written[SIGN_BASE + "_time"] == result["sign_time"]
    form.sign_record.assert_called_once()


def test_doctor_sign_no_backfill_when_no_record(monkeypatch):
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "")
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", MagicMock(
        side_effect=[{"ok": 1}, {"ts": "t"}]))
    store = _mock_store()
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    form = MagicMock()
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    monkeypatch.setattr(ds, "db", _role_db())

    result = ds.doctor_sign(
        user_id="u", user_name="王", biz_type="assessment", biz_id="1",
        msg="m", operator="王", record_id="123", sign_field=SIGN_BASE, backfill=False,
    )
    assert result["backfilled"] is False
    form.update_record.assert_not_called()


def test_backfill_writes_only_target_row(monkeypatch):
    """治疗记录单每行一个签名位：一次签名只回填当前行，不覆盖其它行。"""
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "")
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", MagicMock(
        side_effect=[{"ok": 1}, {"ts": "t"}]))
    store = _mock_store()
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    base = SIGN_BASE
    form = _form_with_record({
        base + "#0": "庞小苗",
        base + "#1": "庞小苗",
        base + "#2": "庞小苗",
        "t72.f1": "2026-03-30",
    }, dynamic=True)
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    monkeypatch.setattr(ds, "db", _role_db(dynamic=True))

    ds.doctor_sign(
        user_id="u0392", user_name="王医生", biz_type="record", biz_id="304",
        msg="", operator="王", record_id="304",
        sign_field=base + "#1", backfill=True,
    )

    written = form.update_record.call_args.args[1]
    assert written[base + "#1"] == SIGN_VALUE
    assert written[base + "#0"] == "庞小苗" and written[base + "#2"] == "庞小苗"
    # 非签名字段不受影响
    assert written["t72.f1"] == "2026-03-30"
    # 只签了一行，整单不落 signed
    form.sign_record.assert_not_called()
    # 签名字段随 sign_data 落痕，按行定位撤销
    sign_data = store.complete_sign.call_args.kwargs["sign_data"]
    assert sign_data["sign_field"] == base + "#1"
    assert "签名位：" + base + "#1" in sign_data["sign_msg"]


def test_backfill_marks_signed_only_when_all_rows_signed(monkeypatch):
    """所有行均有签名图时才落 signed 状态。"""
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "")
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", MagicMock(
        side_effect=[{"ok": 1}, {"ts": "t"}]))
    store = _mock_store()
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    base = SIGN_BASE
    form = _form_with_record({
        base + "#0": SIGN_VALUE,
        base + "#1": SIGN_VALUE,
        base + "#2": "庞小苗",
    }, dynamic=True)
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    monkeypatch.setattr(ds, "db", _role_db(dynamic=True))

    ds.doctor_sign(
        user_id="u0392", user_name="王医生", biz_type="record", biz_id="304",
        msg="m", operator="王", record_id="304",
        sign_field=base + "#2", backfill=True,
    )
    form.sign_record.assert_called_once()


def test_doctor_sign_checks_existing_by_sign_field(monkeypatch):
    """已有签名校验精确到签名位：他人的其它行不妨碍本行签名。"""
    push = MagicMock(side_effect=[{"ok": 1}, {"ts": "t"}])
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", push)
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    monkeypatch.setattr(ds, "_doctor_title", lambda uid: "")
    store = _mock_store()
    store.latest_valid_sign.return_value = None
    store.has_valid_sign.return_value = True
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    form = _form_with_record({SIGN_BASE + "#1": "name"}, dynamic=True)
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    monkeypatch.setattr(ds, "db", _role_db(dynamic=True))

    ds.doctor_sign(
        user_id="u0392", user_name="王医生", biz_type="record", biz_id="304",
        msg="m", operator="王", record_id="304", sign_field=SIGN_BASE + "#1", backfill=True,
    )
    assert store.latest_valid_sign.call_args.kwargs["sign_field"] == SIGN_BASE + "#1"
    assert push.call_count == 2


def test_latest_valid_sign_filters_by_sign_field_in_sql():
    """签名位在 SQL 中精确过滤，不拉全表、不解析 JSON，500+ 日志也不会漏判。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    target = {"sign_id": 501, "signer_type": "doctor", "user_id": "u2"}
    store_db = MagicMock()
    store_db.query_one.side_effect = [target, None]
    store = ClinicalStore(store_db)
    assert store.latest_valid_sign(
        biz_type="record", biz_id="304", sign_field=SIGN_BASE + "#2"
    )["sign_id"] == 501
    assert store.latest_valid_sign(
        biz_type="record", biz_id="304", sign_field=SIGN_BASE + "#3"
    ) is None
    store_db.query_all.assert_not_called()
    first_sql, first_params = store_db.query_one.call_args_list[0].args
    assert "sign_field = %s" in first_sql
    assert "sign_state = 'completed'" in first_sql
    assert first_params[-1] == SIGN_BASE + "#2"


def test_has_valid_sign_uses_count_without_loading_rows():
    from gylapi.api.rehab.record.store import ClinicalStore

    store_db = MagicMock()
    store_db.query_one.side_effect = [{"n": 1}, {"n": 0}]
    store = ClinicalStore(store_db)
    assert store.has_valid_sign(
        biz_type="record", biz_id="304", sign_field=SIGN_BASE + "#1",
    ) is True
    assert store.has_valid_sign(
        biz_type="record", biz_id="304", sign_field=SIGN_BASE + "#2",
    ) is False
    store_db.query_all.assert_not_called()
    sql, params = store_db.query_one.call_args.args
    assert "SELECT COUNT(1) AS n" in sql
    assert "sign_field = %s" in sql
    assert params[-1] == SIGN_BASE + "#2"


def test_doctor_sign_requires_credentials(monkeypatch):
    with pytest.raises(SignError):
        ds.doctor_sign(
            user_id="", user_name="王", biz_type="assessment", biz_id="1",
            msg="m", operator="王",
        )


def test_doctor_sign_rejects_overwriting_others_sign(monkeypatch):
    """已有他人有效签名时不得覆盖，也不推云签。"""
    push = MagicMock()
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", push)
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    store = _mock_store()
    store.latest_valid_sign.return_value = {
        "sign_id": 7, "user_id": "u0392", "user_name": "刘春敏",
    }
    store.has_valid_sign.return_value = True
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    monkeypatch.setattr(ds, "db", _role_db())

    with pytest.raises(SignError, match="已由 刘春敏 签名，不能覆盖"):
        ds.doctor_sign(
            user_id="u0001", user_name="其他医生", biz_type="record", biz_id="304",
            msg="m", operator="其他医生", record_id="304", sign_field=SIGN_BASE + "#1",
        )
    push.assert_not_called()


def test_doctor_sign_requires_revoke_before_resign(monkeypatch):
    """本人已签时须先撤销再重签，不重复推云签。"""
    push = MagicMock()
    monkeypatch.setattr(ds, "call_yangcheng_sign_serve", push)
    monkeypatch.setattr(ds, "get_doctor_sign_img", lambda uid: SIGN_IMG_TOKEN)
    store = _mock_store()
    store.latest_valid_sign.return_value = {
        "sign_id": 8, "user_id": "u0392", "user_name": "刘春敏",
    }
    store.has_valid_sign.return_value = True
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    monkeypatch.setattr(ds, "db", _role_db())

    with pytest.raises(SignError, match="请先撤销"):
        ds.doctor_sign(
            user_id="U0392", user_name="刘春敏", biz_type="record", biz_id="304",
            msg="m", operator="刘春敏", record_id="304", sign_field=SIGN_BASE + "#1",
        )
    push.assert_not_called()


# ---- 撤销签名（本人限定）----

class _FakeCursor:
    def __init__(self, rowcount: int = 1):
        self.rowcount = rowcount
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))


class _FakeTxDb:
    def __init__(self, cur: _FakeCursor):
        self.cur = cur

    def transaction(self):
        cur = self.cur

        class _Ctx:
            def __enter__(self):
                return cur

            def __exit__(self, *args):
                return False

        return _Ctx()


def _mock_revoke_env(monkeypatch, sign, record, rowcount=1, other_signs=None):
    cur = _FakeCursor(rowcount)
    monkeypatch.setattr(ds, "db", _FakeTxDb(cur))
    store = _mock_store()
    store.latest_valid_sign.return_value = sign
    store.list_signs.return_value = list(other_signs or [])
    monkeypatch.setattr(ds.clinical_store_mod, "ClinicalStore", lambda db: store)
    form = MagicMock()
    form.get_record.return_value = record
    if record is not None:
        record = {"template_id": 72, **record}
        form.get_record.return_value = record
        form.get_template.return_value = {
            "schema_json": json.dumps(_role_schema(dynamic=True), ensure_ascii=False)
        }
    monkeypatch.setattr(ds.form_store_mod, "FormStore", lambda db: form)
    return cur, form


def test_revoke_clears_only_target_row(monkeypatch):
    """按行签名撤销：只清当前 #0 行，保留其它行；无其它有效签名时退回 submitted。"""
    sign = {
        "sign_id": 7, "user_id": "u0392", "user_name": "刘春敏", "sign_img": "B64IMG",
        "sign_data": {"sign_field": SIGN_BASE + "#0"},
        "sign_time": "2026-12-22 18:00:00",
    }
    record = {
        "session_id": 11, "revision": 3, "status": "signed",
        "values": {
            SIGN_BASE + "#0": "B64IMG",
            SIGN_BASE + "#1": SIGN_VALUE,
            "t72.f1": "2026-12-22",
        },
    }
    cur, form = _mock_revoke_env(monkeypatch, sign, record)

    result = ds.revoke_doctor_sign(
        biz_type="record", biz_id="304", user_id="U0392", user_name="刘春敏",
        operator="刘春敏", record_id="304",
    )

    assert result["sign_id"] == 7 and result["cleared"] is True
    assert result["sign_field"] == SIGN_BASE + "#0"
    assert "SET revoked_at" in cur.executed[0][0]
    assert cur.executed[0][1][3] == "u0392"
    values = json.loads(cur.executed[1][1][0])
    assert values[SIGN_BASE + "#0"] == ""
    assert values[SIGN_BASE + "#1"] == SIGN_VALUE
    assert values["t72.f1"] == "2026-12-22"
    assert "signed_at = NULL" in cur.executed[1][0]
    # signed_by 是 NOT NULL DEFAULT ''，只能置空串不能置 NULL
    assert "signed_by = ''" in cur.executed[1][0]
    assert "signed_by = NULL" not in cur.executed[1][0]
    assert "rehab_form_session" in cur.executed[2][0]
    assert "form_sign_revoke" in cur.executed[3][1][2]


def test_revoke_row_scoped_sign_rolls_back_for_resign(monkeypatch):
    """按行撤销：只清目标行；因该行缺失，整单必须回退才能补签。"""
    base = SIGN_BASE
    sign = {
        "sign_id": 7, "user_id": "u0392", "user_name": "刘春敏", "sign_img": "B64IMG",
        "sign_data": {"sign_field": base + "#1", "row_scoped": True},
        "sign_time": "2026-12-22 18:00:00",
    }
    record = {
        "session_id": 11, "revision": 3, "status": "signed",
        "values": {
            base + "#0": SIGN_VALUE,
            base + "#1": SIGN_VALUE,
            base + "#2": SIGN_VALUE,
        },
    }
    cur, form = _mock_revoke_env(
        monkeypatch, sign, record, other_signs=[{"sign_id": 6}]
    )

    result = ds.revoke_doctor_sign(
        biz_type="record", biz_id="304", user_id="U0392", user_name="刘春敏",
        operator="刘春敏", record_id="304", sign_field=base + "#1",
    )

    assert result["sign_field"] == base + "#1"
    values = json.loads(cur.executed[1][1][0])
    assert values[base + "#1"] == ""
    assert values[base + "#0"] == SIGN_VALUE and values[base + "#2"] == SIGN_VALUE
    # 仍有其它行有效签名，但当前行已缺位：必须回退 status / signed_at / 会话，允许补签
    assert "signed_at = NULL" in cur.executed[1][0]
    assert "signed_by = ''" in cur.executed[1][0]
    assert len(cur.executed) == 4  # 撤销打标 + 文书更新 + 会话回退 + 审计
    assert "rehab_form_session" in cur.executed[2][0]
    assert "form_sign_revoke" in cur.executed[3][1][2]


def test_revoke_rejects_other_users_sign(monkeypatch):
    """别人的签名：直接拒绝，不执行任何写操作。"""
    sign = {
        "sign_id": 8, "user_id": "u0001", "user_name": "其他医生",
        "sign_data": {}, "sign_time": "2026-12-22 18:00:00",
    }
    cur, form = _mock_revoke_env(monkeypatch, sign, None)

    with pytest.raises(SignError, match="只能撤销本人签名"):
        ds.revoke_doctor_sign(
            biz_type="record", biz_id="304", user_id="u0392", user_name="刘春敏",
            operator="刘春敏", record_id="304",
        )
    assert cur.executed == []
    form.get_record.assert_not_called()


def test_revoke_rejects_already_revoked(monkeypatch):
    """条件 UPDATE 影响 0 行（并发/重复撤销）时按失败处理。"""
    sign = {
        "sign_id": 9, "user_id": "u0392", "user_name": "刘春敏",
        "sign_data": {"sign_field": SIGN_BASE + "#0"}, "sign_time": "2026-12-22 18:00:00",
    }
    cur, form = _mock_revoke_env(monkeypatch, sign, None, rowcount=0)

    with pytest.raises(SignError, match="已被撤销或不是本人签名"):
        ds.revoke_doctor_sign(
            biz_type="record", biz_id="304", user_id="u0392", user_name="刘春敏",
            operator="刘春敏", record_id="304",
        )


def test_revoke_reads_sign_field_from_json_text(monkeypatch):
    """无文书传 key 时，从 sign_log.sign_data 的 JSON 文本解析字段。"""
    sign = {
        "sign_id": 10, "user_id": "u0392", "user_name": "刘春敏",
        "sign_data": '{"sign_field": "f_text_v_1pma"}',
        "sign_time": "2026-12-22 18:00:00",
    }
    cur, form = _mock_revoke_env(monkeypatch, sign, None)

    result = ds.revoke_doctor_sign(
        biz_type="assessment", biz_id="218", user_id="u0392", user_name="刘春敏",
        operator="刘春敏", record_id="",
    )
    assert result["sign_field"] == "f_text_v_1pma"
    assert result["cleared"] is False
    form.get_record.assert_not_called()


def test_sign_router_reads_identity_from_body():
    """签名身份取 OA 登录态注入的 user_id / user_name，缺失则明确拒绝。"""
    from gylapi.api.rehab.record.router import _signer
    from gylapi.api.rehab.record.store import ClinicalError

    assert _signer({"user_id": "u0392", "user_name": "刘春敏"}) == ("u0392", "刘春敏")
    with pytest.raises(ClinicalError, match="缺少签名人身份"):
        _signer({"user_id": "u0392"})
    with pytest.raises(ClinicalError, match="缺少签名人身份"):
        _signer({"user_name": "刘春敏"})


def test_ensure_sign_attempt_sql_placeholders_match_params():
    """SELECT/INSERT 的 %s 占位符数量必须与参数数量一致，防止签名落痕 SQL 报错。"""
    from gylapi.api.rehab.record.store import ClinicalStore

    calls: list[tuple[str, tuple]] = []

    class _Cursor:
        lastrowid = 99

        def execute(self, sql, params=None):
            calls.append((sql, tuple(params or ())))

        def fetchone(self):
            return None

    class _DB:
        def transaction(self):
            class _Ctx:
                def __enter__(self):
                    return _Cursor()

                def __exit__(self, *args):
                    return False

            return _Ctx()

    result = ClinicalStore(_DB()).ensure_sign_attempt(
        biz_type="record", biz_id="344", user_id="u1694", user_name="admin",
        user_title="", sign_field="t72.f12#0",
    )
    assert len(calls) == 2
    for sql, params in calls:
        assert sql.count("%s") == len(params), f"SQL 参数不匹配: {sql}"
    assert "signer_type=%s" in calls[0][0]
    assert result["attempt_no"] == 1 and result["sign_state"] == "pending"


def test_doctor_title_reads_redis_property(monkeypatch):
    """raw 是 @property，必须直接 .raw.get，不能 .raw() 调用导致 TypeError。"""
    from types import SimpleNamespace

    monkeypatch.setattr(ds, "redis_client", SimpleNamespace(
        raw=SimpleNamespace(get=lambda key: "主任医师" if key == "doctor_title:392" else None)
    ))
    assert ds._doctor_title("u0392") == "主任医师"


def test_record_schema_reads_parsed_schema_from_get_template(monkeypatch):
    """回归：get_template() 返回解析后的 schema(dict)、不含 schema_json，签名回填不能误判 schema 为空。"""
    form = MagicMock()
    raw = _role_schema(dynamic=True)
    form.get_template.return_value = {"template_id": 72, "schema": raw}

    assert ds._record_schema(form, {"template_id": 72}) == raw

    # 旧形态（直接带 schema_json 字符串）仍兼容
    form.get_template.return_value = {"template_id": 72, "schema_json": json.dumps(raw)}
    assert ds._record_schema(form, {"template_id": 72}) == raw

    # 确实没有 schema 时才报错
    form.get_template.return_value = {"template_id": 72, "schema": {}}
    with pytest.raises(SignError, match="不存在或 schema 为空"):
        ds._record_schema(form, {"template_id": 72})
