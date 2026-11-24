"""API 调用费用计算与落库（DeepSeek token / 阿里云实时语音时长）。"""
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from ..config import settings
from ..database import db

logger = logging.getLogger(__name__)

_MONEY = Decimal("0.00000001")
_BEIJING = timezone(timedelta(hours=8))


def _dec(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except Exception:
        return Decimal("0")


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _json_dumps(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return "{}"


def is_deepseek_peak(now: Optional[datetime] = None) -> bool:
    """DeepSeek 高峰时段：北京时间工作日 09:00-12:00、14:00-18:00。

    仅按工作日判断，未接入法定节假日日历；如不需要峰谷价，可设置
    DEEPSEEK_PRICE_PEAK_ENABLED=false。
    """
    if not settings.DEEPSEEK_PRICE_PEAK_ENABLED:
        return False
    dt = now or datetime.now(_BEIJING)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_BEIJING)
    else:
        dt = dt.astimezone(_BEIJING)
    if dt.weekday() >= 5:
        return False
    minutes = dt.hour * 60 + dt.minute
    return (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)


def calculate_deepseek_cost(usage: dict, now: Optional[datetime] = None) -> dict:
    """根据 usage 计算 DeepSeek 费用（CNY）。

    优先使用缓存命中/未命中 token 分开计价；接口未返回时按全部未命中计算。
    """
    usage = usage or {}
    prompt = _int(usage.get("prompt_tokens"))
    completion = _int(usage.get("completion_tokens"))
    total = _int(usage.get("total_tokens")) or (prompt + completion)
    hit = _int(usage.get("prompt_cache_hit_tokens"))
    miss = _int(usage.get("prompt_cache_miss_tokens"))

    if hit + miss == 0:
        miss = prompt
    elif hit + miss < prompt:
        miss = max(prompt - hit, 0)

    peak = is_deepseek_peak(now)
    multiplier = _dec(settings.DEEPSEEK_PRICE_PEAK_MULTIPLIER) if peak else Decimal("1")
    hit_price = _dec(settings.DEEPSEEK_PRICE_INPUT_CACHE_HIT)
    miss_price = _dec(settings.DEEPSEEK_PRICE_INPUT_CACHE_MISS)
    output_price = _dec(settings.DEEPSEEK_PRICE_OUTPUT)

    hit_amount = Decimal(hit) * hit_price / Decimal(1000000)
    miss_amount = Decimal(miss) * miss_price / Decimal(1000000)
    output_amount = Decimal(completion) * output_price / Decimal(1000000)
    amount = ((hit_amount + miss_amount + output_amount) * multiplier).quantize(
        _MONEY, rounding=ROUND_HALF_UP
    )

    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "amount": amount,
        "peak": peak,
        "breakdown": {
            "input_cache_hit": str(hit_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "input_cache_miss": str(miss_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "output": str(output_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "peak_multiplier": str(multiplier),
        },
        "pricing": {
            "currency": settings.USAGE_CURRENCY,
            "input_cache_hit_per_mtok": str(hit_price),
            "input_cache_miss_per_mtok": str(miss_price),
            "output_per_mtok": str(output_price),
            "peak_multiplier": str(multiplier),
        },
    }


def _insert_usage(values: tuple) -> Optional[int]:
    """写入一条费用记录，返回自增 ID（失败返回 None）。"""
    try:
        last_id, _ = db.execute(
            """INSERT INTO shm_api_usage
               (comp_name, pers_id, usage_type, biz_type, biz_id, model, request_id,
                input_tokens, output_tokens, total_tokens, cache_hit_tokens,
                audio_seconds, unit_price, amount, currency, status, error_msg, raw_usage)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            values,
        )
        return int(last_id) if last_id else None
    except Exception:
        logger.exception("保存 API 调用费用失败")
        return None


def link_usage_to_voice(usage_id: int, comp_name: str, session_id: str) -> Optional[int]:
    """把 ASR 费用记录回填到对应的语音记录（按前端传的 session_id 匹配）。

    前端点“保存”时实时语音会话通常还没结束，费用记录要等会话结束才产生，
    所以保存接口的单向 UPDATE 会落空；这里在费用落库后反向补一次关联。
    """
    if not usage_id or not session_id:
        return None
    try:
        voice = db.query_one(
            """SELECT id FROM shm_voice_record
               WHERE comp_name=%s AND asr_session_id=%s AND deleted_at IS NULL
               ORDER BY id DESC LIMIT 1""",
            (comp_name, session_id),
        )
        if not voice:
            return None
        db.execute(
            "UPDATE shm_api_usage SET biz_type='voice', biz_id=%s WHERE id=%s",
            (voice["id"], usage_id),
        )
        return int(voice["id"])
    except Exception:
        logger.exception("ASR 费用回填语音记录失败（session_id=%s）", session_id)
        return None


def record_deepseek_usage(
    *,
    comp_name: str,
    pers_id: Optional[str],
    model: str,
    usage: dict,
    request_id: str = "",
    biz_type: str = "report",
    biz_id: Optional[int] = None,
    status: int = 1,
    error_msg: Optional[str] = None,
) -> Decimal:
    """计算并保存一次 DeepSeek 调用费用，返回金额（CNY）。"""
    calc = calculate_deepseek_cost(usage)
    raw = {
        # 上游接口返回的完整 usage（含 reasoning_tokens、cached_tokens 等明细）
        "usage": usage or {},
        "breakdown": calc["breakdown"],
        "pricing": calc["pricing"],
        "peak": calc["peak"],
    }
    _insert_usage((
        comp_name,
        pers_id,
        "deepseek_ocr",
        biz_type,
        biz_id,
        model,
        request_id,
        calc["prompt_tokens"],
        calc["completion_tokens"],
        calc["total_tokens"],
        calc["cache_hit_tokens"],
        Decimal("0"),
        Decimal("0"),
        calc["amount"],
        settings.USAGE_CURRENCY,
        status,
        (error_msg or "")[:500] or None,
        _json_dumps(raw),
    ))
    return calc["amount"]


def merge_usage(target: Optional[dict], extra: Optional[dict]) -> dict:
    """递归累加两次调用的 usage（token 计数相加，其余字段保留首个非空值）。

    实时语音一个会话会有多轮 response.done，每轮都带 usage，
    必须累加而不是覆盖，否则只统计到最后一轮，费用严重偏低。
    """
    result = dict(target or {})
    for key, value in (extra or {}).items():
        if value is None:
            continue
        if isinstance(value, dict):
            result[key] = merge_usage(result.get(key), value)
        elif isinstance(value, bool):
            result.setdefault(key, value)
        elif isinstance(value, (int, float)):
            result[key] = (result.get(key) or 0) + value
        else:
            result.setdefault(key, value)
    return result


def _asr_usage_detail(usage: Optional[dict]) -> dict:
    """解析 Qwen-Audio usage，拆出音频/文本 token。"""
    usage = usage or {}
    in_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    out_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}

    audio_in = _int(usage.get("audio_input_tokens") or in_details.get("audio_tokens"))
    text_in = _int(usage.get("text_input_tokens") or in_details.get("text_tokens"))
    audio_out = _int(usage.get("audio_output_tokens") or out_details.get("audio_tokens"))
    text_out = _int(usage.get("text_output_tokens") or out_details.get("text_tokens"))
    total_in = _int(usage.get("input_tokens") or usage.get("prompt_tokens"))
    total_out = _int(usage.get("output_tokens") or usage.get("completion_tokens"))

    # 只有总量时，ASR 场景按“输入全是音频、输出全是文本”处理
    if audio_in + text_in == 0 and total_in:
        audio_in = total_in
    if audio_out + text_out == 0 and total_out:
        text_out = total_out

    return {
        "audio_input_tokens": audio_in,
        "text_input_tokens": text_in,
        "audio_output_tokens": audio_out,
        "text_output_tokens": text_out,
        "input_tokens": audio_in + text_in,
        "output_tokens": audio_out + text_out,
    }


def calculate_asr_cost(
    audio_seconds: float,
    usage: Optional[dict] = None,
    transcript_chars: int = 0,
) -> dict:
    """按 Qwen-Audio-3.0-Realtime 定价计算费用（CNY / 百万 tokens）。"""
    detail = _asr_usage_detail(usage)
    estimated_audio = False
    estimated_text = False
    if detail["audio_input_tokens"] == 0 and audio_seconds > 0:
        detail["audio_input_tokens"] = int(math.ceil(
            audio_seconds * settings.ASR_AUDIO_TOKENS_PER_SECOND
        ))
        estimated_audio = True
    if detail["text_output_tokens"] == 0 and transcript_chars > 0:
        detail["text_output_tokens"] = int(math.ceil(
            transcript_chars / max(settings.ASR_TEXT_CHARS_PER_TOKEN, 0.1)
        ))
        estimated_text = True
    detail["input_tokens"] = detail["audio_input_tokens"] + detail["text_input_tokens"]
    detail["output_tokens"] = detail["audio_output_tokens"] + detail["text_output_tokens"]

    audio_in_price = _dec(settings.ASR_PRICE_AUDIO_INPUT_PER_MTOK)
    text_in_price = _dec(settings.ASR_PRICE_TEXT_INPUT_PER_MTOK)
    text_out_price = _dec(settings.ASR_PRICE_TEXT_OUTPUT_PER_MTOK)
    audio_out_price = _dec(settings.ASR_PRICE_AUDIO_OUTPUT_PER_MTOK)

    audio_in_amount = Decimal(detail["audio_input_tokens"]) * audio_in_price / Decimal(1000000)
    text_in_amount = Decimal(detail["text_input_tokens"]) * text_in_price / Decimal(1000000)
    text_out_amount = Decimal(detail["text_output_tokens"]) * text_out_price / Decimal(1000000)
    audio_out_amount = Decimal(detail["audio_output_tokens"]) * audio_out_price / Decimal(1000000)

    amount = (audio_in_amount + text_in_amount + text_out_amount + audio_out_amount).quantize(
        _MONEY, rounding=ROUND_HALF_UP
    )

    return {
        **detail,
        "amount": amount,
        "breakdown": {
            "audio_input": str(audio_in_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "text_input": str(text_in_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "text_output": str(text_out_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
            "audio_output": str(audio_out_amount.quantize(_MONEY, rounding=ROUND_HALF_UP)),
        },
        "estimated": {
            "audio_input_from_seconds": estimated_audio,
            "text_output_from_transcript": estimated_text,
        },
        "pricing": {
            "currency": settings.USAGE_CURRENCY,
            "audio_input_per_mtok": str(audio_in_price),
            "text_input_per_mtok": str(text_in_price),
            "text_output_per_mtok": str(text_out_price),
            "audio_output_per_mtok": str(audio_out_price),
            "audio_tokens_per_second": str(settings.ASR_AUDIO_TOKENS_PER_SECOND),
        },
    }


def record_asr_usage(
    *,
    comp_name: str,
    pers_id: Optional[str],
    model: str,
    audio_seconds: float,
    usage: Optional[dict] = None,
    usage_events: Optional[list] = None,
    transcript_chars: int = 0,
    request_id: str = "",
    biz_type: str = "voice_session",
    biz_id: Optional[int] = None,
    status: int = 1,
    error_msg: Optional[str] = None,
) -> Decimal:
    """按 Qwen-Audio token 价格计算并保存一次实时语音费用，返回金额（CNY）。

    usage 为整个会话累加后的用量；usage_events 为上游每轮返回的原始 usage，
    一并存入 raw_usage，便于事后按官方用量复核费用。
    """
    seconds = _dec(audio_seconds).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if seconds <= 0:
        return Decimal("0")

    calc = calculate_asr_cost(float(seconds), usage, transcript_chars)
    events = list(usage_events or [])
    raw = {
        "audio_seconds": str(seconds),
        # 上游 response.done 每轮的原始 usage（最多留 50 条，避免超出 TEXT 字段）
        "usage_events": events[:50],
        "usage": usage or {},
        "token_usage": calc,
        "transcript_chars": transcript_chars,
    }
    if len(events) > 50:
        raw["usage_events_total"] = len(events)
    raw_text = _json_dumps(raw)
    if len(raw_text) > 60000:
        # 极端情况下（轮次非常多）只保留汇总用量，保证记录仍能落库
        raw["usage_events"] = []
        raw["usage_events_total"] = len(events)
        raw["usage_events_note"] = "原始事件过大已省略，仅保留会话汇总 usage"
        raw_text = _json_dumps(raw)
    usage_id = _insert_usage((
        comp_name,
        pers_id,
        "asr_realtime",
        biz_type,
        biz_id,
        model,
        request_id,
        calc["input_tokens"],
        calc["output_tokens"],
        calc["input_tokens"] + calc["output_tokens"],
        0,
        seconds,
        Decimal("0"),
        calc["amount"],
        settings.USAGE_CURRENCY,
        status,
        (error_msg or "")[:500] or None,
        raw_text,
    ))
    # 前端“保存”早于会话结束，这里反向按 session_id 补关联，历史列表才能显示费用
    if usage_id and biz_id is None and request_id:
        link_usage_to_voice(usage_id, comp_name, request_id)
    return calc["amount"]


def usage_summary(
    *,
    comp_name: Optional[str] = None,
    pers_id: Optional[str] = None,
    start_at: Optional[datetime] = None,
    end_at: Optional[datetime] = None,
    group_by: str = "type",
) -> dict:
    """汇总费用；group_by=type 按调用类型，group_by=user 按用户。"""
    where = []
    params = []
    if comp_name:
        where.append("a.comp_name=%s")
        params.append(comp_name)
    if pers_id:
        where.append("a.pers_id=%s")
        params.append(pers_id)
    if start_at:
        where.append("a.created_at >= %s")
        params.append(start_at)
    if end_at:
        where.append("a.created_at < %s")
        params.append(end_at)
    where_sql = " AND ".join(where) if where else "1=1"

    metrics = """COUNT(*) AS calls,
                 COALESCE(SUM(a.input_tokens), 0) AS input_tokens,
                 COALESCE(SUM(a.output_tokens), 0) AS output_tokens,
                 COALESCE(SUM(a.total_tokens), 0) AS total_tokens,
                 COALESCE(SUM(a.audio_seconds), 0) AS audio_seconds,
                 COALESCE(SUM(CASE WHEN a.usage_type = 'deepseek_ocr' THEN a.amount ELSE 0 END), 0) AS deepseek_amount,
                 COALESCE(SUM(CASE WHEN a.usage_type = 'asr_realtime' THEN a.amount ELSE 0 END), 0) AS asr_amount,
                 COALESCE(SUM(a.amount), 0) AS amount"""

    if group_by == "user":
        sql = f"""SELECT a.pers_id,
                         COALESCE(u.username, '') AS username,
                         COALESCE(u.pers_name, '') AS pers_name,
                         COALESCE(u.comp_name, a.comp_name) AS comp_name,
                         {metrics}
                  FROM shm_api_usage a
                  LEFT JOIN shm_user u ON u.pers_id = a.pers_id
                  WHERE {where_sql}
                  GROUP BY a.pers_id, u.username, u.pers_name, u.comp_name, a.comp_name
                  ORDER BY amount DESC"""
    else:
        sql = f"""SELECT a.usage_type, {metrics}
                  FROM shm_api_usage a
                  WHERE {where_sql}
                  GROUP BY a.usage_type
                  ORDER BY amount DESC"""

    rows = db.query_all(sql, tuple(params))

    items = []
    total_amount = Decimal("0")
    for row in rows or []:
        amount = _dec(row.get("amount"))
        deepseek_amount = _dec(row.get("deepseek_amount"))
        asr_amount = _dec(row.get("asr_amount"))
        total_amount += amount
        items.append({
            "usage_type": row.get("usage_type"),
            "pers_id": row.get("pers_id"),
            "username": row.get("username"),
            "pers_name": row.get("pers_name"),
            "comp_name": row.get("comp_name"),
            "calls": int(row.get("calls") or 0),
            "input_tokens": int(row.get("input_tokens") or 0),
            "output_tokens": int(row.get("output_tokens") or 0),
            "total_tokens": int(row.get("total_tokens") or 0),
            "audio_seconds": float(row.get("audio_seconds") or 0),
            "deepseek_amount": f"{deepseek_amount:.8f}",
            "asr_amount": f"{asr_amount:.8f}",
            "amount": f"{amount:.8f}",
        })

    return {
        "currency": settings.USAGE_CURRENCY,
        "total_amount": f"{total_amount:.8f}",
        "items": items,
    }
