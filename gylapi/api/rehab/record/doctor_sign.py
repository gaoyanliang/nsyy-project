"""康复医生电子签名编排（CA 云签 + 可信时间戳 + 文书回填）。

对接方式参照交接班 ``shift_change/server.py::save_shift_info`` 的医生签名链路：
  1. 取医生签名图（复用 scs_doc_sign_img 表 + global_tools 拉取/上传）
  2. 生成有举证意义的签名原文 sign_msg
  3. 云签推送 sign_push（type/bizSn/msg/desc 齐全，3 次重试、业务原因透出）
  4. 时间戳签发 ts_gene（与交接班同一 SOAP 服务）
  5. 落 rehab_sign_log（含 sign_ret/ts_sign_ret/biz_sn/sign_msg）
  6. 回填文书医生签名 image 字段 + 落 signed 状态（方案 A：一个接口一次完成）

设计原则：
- 不 import 交接班模块（康复与交接班独立）：签名图/职称在 rehab 侧同样的方式实现，
  只复用 global_tools 的通用工具函数与 scs_doc_sign_img 数据表。
- 所有外部调用失败抛 SignError，路由层透出业务原因（如 20002 用户暂未登录），不伪装成功。
- 无模块级可变状态，多 worker 安全。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Any

from ....common.global_tools import (
    SignError,
    call_yangcheng_sign_serve,
    fetch_yun_sign_img,
    upload_sign_file,
)
from ....core.db import db
from ....core.logging import get_logger
from ....core.redis import redis_client
from .. import clinical_config as cfg
from ..master import schema as form_schema
from ..master import store as form_store_mod
from ..schedule.store import RehabStore
from . import store as clinical_store_mod

logger = get_logger("gylapi.rehab.doctor_sign")

# 签名原文里的业务类型中文名，用于举证文案
_BIZ_CN = {
    "assessment": "评定",
    "treatment_log": "治疗记录",
    "record": "记录",
}

_SIGN_FIELD_RE = re.compile(r"^([^#]+)(?:#(\d+))?$")
_SIGN_VALUE_PREFIX = "rehab-sign:v1:"
_SIGN_IMG_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_SIGN_IMG_PATH_RE = re.compile(
    r"^(?:/|[A-Za-z]:[\\/])[^\r\n\x00]+\.(?:png|jpe?g|bmp|gif|webp)$", re.I
)


def _parse_int_id(value: Any, field_name: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise SignError(f"{field_name} 格式错误") from exc


def _validate_sign_field(record_id: str, sign_field: str) -> str:
    """校验签名字段必须是目标记录所属模板中 role=doctor_sign 的字段。

    动态行 key 统一为 `{part.key}#{rowIndex}`（含 #0）；评估单等固定签名位不带 #N。
    不再依赖中文标签或默认字段兜底。
    """
    field = str(sign_field or "").strip()
    m = _SIGN_FIELD_RE.match(field)
    if not m:
        raise SignError("签名字段 key 格式不合法")
    base = m.group(1)
    rid = str(record_id or "").strip()
    if not rid:
        raise SignError("缺少文书记录 ID，无法确定签名字段")
    rec = db.query_one("SELECT template_id FROM rehab_form_record WHERE record_id = %s", (_parse_int_id(rid, "record_id"),))
    if not rec:
        raise SignError(f"文书记录 #{rid} 不存在")
    tpl = db.query_one("SELECT schema_json FROM rehab_form_template WHERE template_id = %s", (int(rec["template_id"]),))
    schema = json.loads((tpl or {}).get("schema_json") or "{}")
    if base not in form_schema.doctor_sign_fields(schema):
        raise SignError(f"签名字段 {field} 不是该模板声明的医生签名位")
    return field


def _biz_cn(biz_type: str) -> str:
    return _BIZ_CN.get(str(biz_type or ""), "文书")


def _record_schema(form: Any, record: dict[str, Any]) -> dict[str, Any]:
    """读取记录所属模板 schema；签名状态推导只信任模板声明的签名位。"""
    template_id = int(record.get("template_id") or 0)
    if not template_id:
        raise SignError("文书记录缺少 template_id，无法推导签名状态")
    template = form.get_template(template_id=template_id, include_deleted=True)
    # get_template() 已把 schema_json 解析并改名为 schema（dict），不再有 schema_json 键；
    # 两种形态都兼容，避免再次误判「schema 为空」。
    schema = (template or {}).get("schema")
    if not isinstance(schema, dict) or not schema:
        raw = (template or {}).get("schema_json")
        schema = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    if not isinstance(schema, dict) or not schema:
        raise SignError(f"文书模板 #{template_id} 不存在或 schema 为空")
    return schema


def expected_sign_fields(template: dict[str, Any], values: dict[str, Any]) -> list[str]:
    """返回当前文书必须签名的完整字段集合。

    - 固定签名位直接返回 base key；
    - repeat 块内签名位按该块实际出现的行号展开为 ``base#0 .. base#N``；
    - 行号来自同一 repeat 块内任意字段，不依赖签名位自身是否已有值，
      避免旧记录缺少未签行 key 时被误判为「全部签完」。
    """
    values = values if isinstance(values, dict) else {}
    expected: list[str] = []
    repeat_blocks = [
        block for block in (template.get("blocks") or [])
        if isinstance(block, dict) and block.get("kind") == form_schema.BLOCK_REPEAT
    ]
    dynamic_bases: set[str] = set()
    for block in repeat_blocks:
        bases = {
            str(part.get("key") or "")
            for cell in (block.get("cells") or [])
            for part in (cell.get("parts") or [])
            if isinstance(part, dict) and part.get("key")
        }
        sign_bases = {
            str(part.get("key") or "")
            for cell in (block.get("cells") or [])
            for part in (cell.get("parts") or [])
            if isinstance(part, dict) and part.get("role") == form_schema.ROLE_DOCTOR_SIGN
            and part.get("key")
        }
        dynamic_bases.update(sign_bases)
        row_indices: set[int] = set()
        for key in values:
            for base in bases:
                prefix = base + "#"
                if key.startswith(prefix) and key[len(prefix):].isdigit():
                    row_indices.add(int(key[len(prefix):]))
        for base in sorted(sign_bases):
            expected.extend(f"{base}#{idx}" for idx in sorted(row_indices))
    for base in sorted(form_schema.doctor_sign_fields(template) - dynamic_bases):
        expected.append(base)
    return expected


def derive_sign_state(template: dict[str, Any], values: dict[str, Any]) -> tuple[bool, list[str]]:
    """由模板完整签名位集合推导整单签名状态；任一位缺失即未签完。"""
    expected = expected_sign_fields(template, values)
    signed = bool(expected) and all(_is_sign_img_value((values or {}).get(key)) for key in expected)
    return signed, expected


def is_sign_img_token(value: Any) -> bool:
    """严格校验 OA ``download_path``：必须是绝对图片路径的合法 base64。"""
    if not isinstance(value, str):
        return False
    token = value.strip()
    if not token or not _SIGN_IMG_TOKEN_RE.fullmatch(token):
        return False
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    return bool(_SIGN_IMG_PATH_RE.fullmatch(decoded))


def encode_sign_img(value: Any) -> str:
    """把受信 OA 图片路径编码为文书签名值，带不可混淆的版本标记。"""
    token = str(value or "").strip()
    if not is_sign_img_token(token):
        raise SignError("医生签名图片路径格式不合法")
    return _SIGN_VALUE_PREFIX + token


def get_doctor_sign_img(user_id: str) -> str:
    """取医生签名图：命中 scs_doc_sign_img 直接用，否则从云签拉取并上传入库。

    与交接班共用同一张签名图表，保证康复与交接班展示同一签名图样。
    失败抛 SignError（含原因），不返回空串伪装成功。
    """
    uid = str(user_id or "").strip()
    if not uid:
        raise SignError("云签账号 user_id 不能为空")
    record = db.query_one(
        "SELECT sign_img FROM nsyy_gyl.scs_doc_sign_img WHERE user_id = %s", (uid,)
    )
    if record and record.get("sign_img"):
        sign_img = str(record["sign_img"]).strip()
        if not is_sign_img_token(sign_img):
            raise SignError("医生签名图片缓存格式不合法，请重新上传签名图")
        return sign_img

    img_base64 = fetch_yun_sign_img(uid)
    sign_img = upload_sign_file(img_base64, is_pdf=False) if img_base64 else ""
    if not is_sign_img_token(sign_img):
        raise SignError("获取医生签名图片失败，请确认云医签已配置且账号已登录")
    # user_id 已有唯一键：并发首次拉取时只允许一行插入，其它请求复用已落库图片。
    db.execute(
        "INSERT INTO nsyy_gyl.scs_doc_sign_img (user_id, sign_img) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE user_id = VALUES(user_id)",
        (uid, sign_img),
    )
    saved = db.query_one(
        "SELECT sign_img FROM nsyy_gyl.scs_doc_sign_img WHERE user_id = %s", (uid,)
    )
    final_img = str((saved or {}).get("sign_img") or sign_img).strip()
    if not is_sign_img_token(final_img):
        raise SignError("医生签名图片保存结果格式不合法")
    return final_img


def _doctor_title(user_id: str) -> str:
    """医生职称：读 Redis doctor_title:{工号}，与交接班同源；失败不影响签名。"""
    uid = str(user_id or "").replace("U", "").replace("u", "")
    if not uid:
        return ""
    try:
        raw = redis_client.raw
        # 云签账号补零（u0392 -> 0392），Redis 职称 key 来自排班职工工号（常见 392），两者都试。
        for key in (f"doctor_title:{uid}", f"doctor_title:{uid.lstrip('0')}"):
            value = raw.get(key)
            if value:
                return value.decode("utf-8") if isinstance(value, bytes) else str(value)
        return ""
    except Exception as exc:  # noqa: BLE001 - 职称非签名必需，读失败仅记日志不影响签名
        logger.warning("rehab_doctor_title_read_failed: %s: %s", type(exc).__name__, exc)
        return ""


def build_sign_msg(*, biz_type: str, patient_name: str, visit_no: str,
                   record_id: str, dept_name: str = "", sign_field: str = "") -> str:
    """生成签名原文：绑定业务类型/患者/就诊/记录号与签名位，具备举证意义。

    格式与交接班 ``{dept} - {date} {class} 交班`` 同构，但更精确地绑到具体单据与行。
    """
    parts = [
        f"康复{_biz_cn(biz_type)}签名",
        f"患者：{patient_name or ''}",
        f"就诊：{visit_no or ''}",
        f"记录：{record_id or ''}",
    ]
    if sign_field:
        parts.append(f"签名位：{sign_field}")
    if dept_name:
        parts.append(f"科室：{dept_name}")
    return " - ".join(parts)


def doctor_sign(
    *,
    user_id: str,
    user_name: str,
    biz_type: str,
    biz_id: str,
    msg: str,
    operator: str,
    patient_name: str = "",
    visit_no: str = "",
    dept_name: str = "",
    record_id: str = "",
    sign_field: str = "",
    backfill: bool = True,
) -> dict[str, Any]:
    """医生签名完整链路：云签推送 + 时间戳 + 落痕 +（可选）回填文书 image 字段并落 signed。

    Args:
        user_id: 云签账号（HIS 工号转 u0392，与交接班同源），必填
        user_name: 医生姓名，必填
        biz_type: assessment / treatment_log / record
        biz_id: 业务对象 id（评定 id / 记录 id 等）
        msg: 前端传入的补充原文；为空则用 build_sign_msg 生成
        operator: OA 操作人（审计用）
        patient_name / visit_no / dept_name: 签名原文与 desc 的患者信息
        record_id: 文书记录 id，提供且 backfill=true 时回填签名字段
        sign_field: 文书里签名字段 key（前端按 schema role=doctor_sign 解析），必填。
            动态行统一 `{part.key}#{rowIndex}`（含 #0），只回填当前行。
        backfill: 是否回填签名字段并落 signed（默认 true）

    Returns:
        含 sign_ret/ts_sign_ret/biz_sn/sign_msg/sign_img/sign_time 的 dict

    Raises:
        SignError: 任一签名步骤失败（含业务原因），由路由层透出
    """
    uid = str(user_id or "").strip()
    name = str(user_name or "").strip()
    if not uid or not name:
        raise SignError("医生签名需要 user_id（云签账号）与 user_name")

    field = _validate_sign_field(record_id, sign_field)
    # 0) 该签名位已有有效签名时禁止覆盖：他人不得签，本人须先撤销再重签。
    #    治疗记录单每行一个独立签名位，只校验当前行，不牵动其它行。
    store = clinical_store_mod.ClinicalStore(db)
    existing = None
    if store.has_valid_sign(
        biz_type=str(biz_type or ""), biz_id=str(biz_id or ""),
        signer_type="doctor", sign_field=field,
    ):
        existing = store.latest_valid_sign(
            biz_type=str(biz_type or ""), biz_id=str(biz_id or ""),
            signer_type="doctor", sign_field=field,
        )
    if isinstance(existing, dict) and existing.get("sign_id"):
        sign_uid = str(existing.get("user_id") or "").strip().lower()
        sign_name = str(existing.get("user_name") or "").strip()
        if sign_uid and sign_uid != uid.lower():
            raise SignError(
                f"该签名位已由 {sign_name or sign_uid} 签名，不能覆盖；需由签名本人撤销后重签"
            )
        raise SignError("该签名位已由本人签名，如需重新签名请先撤销")

    # 1) 签名图（先取，失败不发签名）
    sign_img = get_doctor_sign_img(uid)
    # 2) 签名原文与流水
    sign_msg = str(msg or "").strip() or build_sign_msg(
        biz_type=biz_type, patient_name=patient_name, visit_no=visit_no,
        record_id=str(record_id or biz_id), dept_name=dept_name, sign_field=field,
    )
    desc = (f"康复{_biz_cn(biz_type)}签名 - 医生：{name}"
            + (f"，患者：{patient_name}" if patient_name else ""))

    # 3) 先落 pending 尝试：失败重试复用同一 bizSn，避免 CA 侧重复签署。
    attempt = store.ensure_sign_attempt(
        biz_type=str(biz_type or "assessment"), biz_id=str(biz_id or ""),
        user_id=uid, user_name=name, user_title=_doctor_title(uid), sign_field=field,
    )
    sign_id = int(attempt["sign_id"])
    biz_sn = str(attempt["biz_sn"])
    try:
        # 云签推送（参数齐全；3 次重试与业务原因透出由 call_yangcheng_sign_serve 负责）
        sign_param = {
            "type": "sign_push",
            "user_id": uid,
            "bizSn": biz_sn,
            "msg": sign_msg,
            "desc": desc,
        }
        sign_ret = call_yangcheng_sign_serve(sign_param)

        # 4) 可信时间戳（与交接班同一 SOAP 服务）
        ts_param = {"type": "ts_gene", "sign_org": sign_msg}
        ts_ret = call_yangcheng_sign_serve(ts_param, ts_sign=True)
    except Exception as exc:  # noqa: BLE001 - 失败必须留痕并保留 bizSn 供重试
        store.fail_sign(sign_id=sign_id, error=str(exc))
        raise

    sign_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sign_data = {
        "sign_ret": sign_ret,
        "ts_sign_ret": ts_ret,
        "biz_sn": biz_sn,
        "sign_msg": sign_msg,
        # 撤销时据此定位回填字段（精确到行），避免依赖前端再次传 sign_field
        "sign_field": field,
    }

    # 5) 同一尝试置 completed；并发/重复完成由条件 UPDATE 拒绝。
    store.complete_sign(
        sign_id=sign_id, sign_img=sign_img, sign_data=sign_data,
        sign_time=sign_time, operator=operator, action=cfg.ACTION_SIGN_DOCTOR,
    )

    # 6) 回填文书 image 字段 + 落 signed（方案 A）
    backfilled = False
    if backfill and record_id:
        backfilled = _backfill_form_record(
            record_id=str(record_id), sign_img=sign_img, sign_time=sign_time,
            signer=name, signer_id=uid, sign_field=field, operator=operator,
        )

    return {
        **sign_data,
        "sign_img": sign_img,
        "sign_time": sign_time,
        "user_name": name,
        "user_title": _doctor_title(uid),
        "record_id": str(record_id),
        "sign_field": field,
        "sign_id": sign_id,
        "attempt_no": attempt.get("attempt_no"),
        "backfilled": backfilled,
    }


def _is_sign_img_value(val: Any) -> bool:
    """只认服务端写入的带版本标记签名值，不再按扩展名启发式猜测。"""
    if not isinstance(val, str) or not val.startswith(_SIGN_VALUE_PREFIX):
        return False
    return is_sign_img_token(val[len(_SIGN_VALUE_PREFIX):])


def _backfill_form_record(*, record_id: str, sign_img: str, sign_time: str,
                          signer: str, signer_id: str, sign_field: str, operator: str) -> bool:
    """把签名图只写入指定签名位（治疗记录单按行独立签名），全行签完才落 signed。

    - 仅改当前行 key（及其 _time/_name），其它行与其它字段保持原值；
    - 通过 FormStore.update_record 升 revision + 字段级审计；
    - 仅当该签名字段的所有行变体都有签名图时才 form.sign_record；
    - 文书不存在时返回 False，不影响签名主流程。
    """
    form = form_store_mod.FormStore(db)
    item = form.get_record(_parse_int_id(record_id, "record_id"))
    if not item:
        logger.warning("rehab_sign_backfill_record_missing: record_id=%s", record_id)
        return False

    schema = _record_schema(form, item)
    values = dict(item.get("values") or {})
    field = str(sign_field)
    values[field] = encode_sign_img(sign_img)
    values[f"{field}_time"] = sign_time
    values[f"{field}_name"] = signer
    form.update_record(
        _parse_int_id(record_id, "record_id"), values, operator,
        expected_revision=int(item.get("revision") or 0), allow_sign_fields=True,
    )
    # 与撤销共用同一套完整签名位集合；缺任一行都不落 signed。
    signed, _expected = derive_sign_state(schema, values)
    if signed:
        try:
            form.sign_record(_parse_int_id(record_id, "record_id"), operator, signer_id=signer_id)
        except form_store_mod.FormError as exc:
            # 已签名属幂等场景，忽略；其它状态异常仅记日志不影响签名结果
            if "已签名" not in str(exc):
                logger.warning("rehab_sign_record_state_skip: %s", type(exc).__name__)
    return True


def _sign_data_dict(raw: Any) -> dict[str, Any]:
    """sign_log.sign_data 兼容 dict / JSON 文本。"""
    if not raw:
        return {}
    try:
        data = raw if isinstance(raw, dict) else json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _sign_field_from_data(raw: Any) -> str:
    """从 sign_log.sign_data 里取签名时用的字段 key，兼容 dict/JSON 文本。"""
    return str(_sign_data_dict(raw).get("sign_field") or "")


def revoke_doctor_sign(*, biz_type: str, biz_id: str, user_id: str, user_name: str,
                       operator: str, record_id: str = "", sign_field: str = "") -> dict[str, Any]:
    """撤销本人某一签名位的医生签名：sign_log 打标保留原文，文书对应签名位清空。

    归属以云签账号 user_id 判定（大小写不敏感）；旧数据 user_id 为空时按 user_name。
    UPDATE 再次带归属与「未撤销」条件，防止并发或绕过前端时撤销他人签名。
    所有写操作同事务：签名打标、文书字段清空、状态回退、审计同时成功或回滚。
    """
    uid = str(user_id or "").strip().lower()
    name = str(user_name or "").strip()
    if not uid or not name:
        raise SignError("撤销签名需要 user_id（云签账号）与 user_name")

    field = str(sign_field or "").strip()
    store = clinical_store_mod.ClinicalStore(db)
    sign = store.latest_valid_sign(
        biz_type=str(biz_type or ""), biz_id=str(biz_id or ""),
        signer_type="doctor", sign_field=field or None,
    )
    if not sign:
        raise SignError("该签名位没有有效签名可撤销")

    sign_uid = str(sign.get("user_id") or "").strip().lower()
    sign_name = str(sign.get("user_name") or "").strip()
    if (sign_uid and sign_uid != uid) or (not sign_uid and sign_name != name):
        raise SignError("只能撤销本人签名")

    field = field or _sign_field_from_data(sign.get("sign_data"))
    if not field:
        raise SignError("签名日志缺少签名字段 key，无法撤销")
    sign_id = int(sign["sign_id"])
    who = str(operator or name)[:64]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    form = form_store_mod.FormStore(db)
    item = form.get_record(_parse_int_id(record_id, "record_id")) if record_id else None
    values: dict[str, Any] = {}
    new_rev = 0
    rollback_status = False
    if item:
        schema = _record_schema(form, item)
        values = dict(item.get("values") or {})
        # 与回填对称：只清当前签名位（动态行精确到 #N），不触碰其它行
        values[field] = ""
        values[f"{field}_time"] = ""
        values[f"{field}_name"] = ""
        new_rev = int(item.get("revision") or 0) + 1
        # 状态由模板完整签名位集合推导：撤销任意一行后，只要仍有缺位就回退，
        # 不再用「是否还有其它签名日志」判断，避免整单 signed 后无法补签。
        still_signed, _expected = derive_sign_state(schema, values)
        rollback_status = item.get("status") == form_schema.RECORD_SIGNED and not still_signed

    with db.transaction() as cur:
        cur.execute(
            "UPDATE rehab_sign_log SET revoked_at = %s, revoked_by = %s "
            "WHERE sign_id = %s AND revoked_at IS NULL "
            "AND (user_id = %s OR (user_id = '' AND user_name = %s))",
            (now, who, sign_id, uid, name),
        )
        if cur.rowcount != 1:
            raise SignError("该签名已被撤销或不是本人签名")
        if item:
            status_sql = (
                "status = CASE WHEN status = %s THEN %s ELSE status END, "
                "signed_at = NULL, signed_by = '', "
                if rollback_status else ""
            )
            params: list[Any] = [
                json.dumps(values, ensure_ascii=False, default=str), new_rev
            ]
            if rollback_status:
                params.extend([form_schema.RECORD_SIGNED, form_schema.RECORD_SUBMITTED])
            params.extend([who, _parse_int_id(record_id, "record_id")])
            cur.execute(
                "UPDATE rehab_form_record SET values_json = %s, revision = %s, "
                + status_sql + "updated_by = %s WHERE record_id = %s",
                tuple(params),
            )
            if rollback_status:
                cur.execute(
                    "UPDATE rehab_form_session SET status = %s, updated_at = %s WHERE session_id = %s",
                    (form_schema.RECORD_SUBMITTED, now, int(item.get("session_id") or 0)),
                )
        RehabStore._log_change(
            cur, operator=operator, action="form_sign_revoke",
            target_type="sign_log", target_key=str(sign_id),
            summary=f"撤销本人医生签名 {biz_type}#{biz_id}"
                    + (f"，清空文书字段 {field}" if item else ""),
            before={"sign_id": sign_id, "user_id": sign.get("user_id"),
                    "sign_time": str(sign.get("sign_time") or ""), "revoked_at": None},
            after={"sign_id": sign_id, "revoked_at": now, "revoked_by": who,
                   "sign_field": field if item else ""},
        )

    return {
        "sign_id": sign_id,
        "revoked": True,
        "revoked_at": now,
        "revoked_by": who,
        "record_id": str(record_id),
        "cleared": bool(item),
        "sign_field": field,
    }
