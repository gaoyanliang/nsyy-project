"""费用复核：按 raw_usage 中保存的上游 usage 重新计算，与落库金额逐条比对。

用法（在项目根目录执行）：
    python -m shm_medical.verify_usage                 # 最近 50 条
    python -m shm_medical.verify_usage --limit 500
    python -m shm_medical.verify_usage --id 12
    python -m shm_medical.verify_usage --type asr_realtime

说明：
- DeepSeek：用 raw_usage.usage 重新套价（含缓存命中/未命中、高峰倍率）
- 实时语音：优先用 raw_usage.usage（整场累加值）重算；
  老记录只有 token_usage 时无法还原上游用量，会标记为「无原始 usage」
- 有差异时退出码为 1，方便放进巡检脚本
"""
import argparse
import json
import sys
from decimal import Decimal

from .database import db
from .services.usage_service import calculate_asr_cost, calculate_deepseek_cost

_TOLERANCE = Decimal("0.00000001")


def _load_raw(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        return json.loads(value)
    except Exception:
        return {}


def _check_row(row: dict) -> dict:
    raw = _load_raw(row.get("raw_usage"))
    stored_amount = Decimal(str(row.get("amount") or 0))
    usage_type = row.get("usage_type")

    result = {
        "id": row.get("id"),
        "usage_type": usage_type,
        "model": row.get("model"),
        "request_id": row.get("request_id") or "",
        "stored_amount": stored_amount,
        "recomputed_amount": None,
        "status": "OK",
        "note": "",
    }

    if usage_type == "deepseek_ocr":
        usage = raw.get("usage") or {}
        if not usage:
            result["status"] = "NO_USAGE"
            result["note"] = "raw_usage 中没有上游 usage"
            return result
        calc = calculate_deepseek_cost(usage)
        result["recomputed_amount"] = calc["amount"]
        result["usage"] = usage
        result["breakdown"] = calc["breakdown"]
        if calc["prompt_tokens"] != int(row.get("input_tokens") or 0):
            result["status"] = "TOKEN_MISMATCH"
            result["note"] = (
                f"输入 token 记录 {row.get('input_tokens')} != usage {calc['prompt_tokens']}"
            )
        elif calc["completion_tokens"] != int(row.get("output_tokens") or 0):
            result["status"] = "TOKEN_MISMATCH"
            result["note"] = (
                f"输出 token 记录 {row.get('output_tokens')} != usage {calc['completion_tokens']}"
            )

    elif usage_type == "asr_realtime":
        usage = raw.get("usage") or {}
        seconds = float(raw.get("audio_seconds") or row.get("audio_seconds") or 0)
        if not usage:
            token_usage = raw.get("token_usage") or {}
            amount = Decimal(str(token_usage.get("amount") or 0))
            result["recomputed_amount"] = amount
            result["status"] = "NO_USAGE"
            result["note"] = "只有估算 token，无上游 usage（历史记录）"
            if amount != stored_amount:
                result["status"] = "AMOUNT_MISMATCH"
                result["note"] = "token_usage.amount 与落库金额不一致"
            return result
        calc = calculate_asr_cost(seconds, usage, int(raw.get("transcript_chars") or 0))
        result["recomputed_amount"] = calc["amount"]
        result["usage"] = usage
        result["breakdown"] = calc["breakdown"]
        result["estimated"] = calc.get("estimated")
        if calc["input_tokens"] != int(row.get("input_tokens") or 0):
            result["status"] = "TOKEN_MISMATCH"
            result["note"] = (
                f"输入 token 记录 {row.get('input_tokens')} != usage {calc['input_tokens']}"
            )
        elif calc["output_tokens"] != int(row.get("output_tokens") or 0):
            result["status"] = "TOKEN_MISMATCH"
            result["note"] = (
                f"输出 token 记录 {row.get('output_tokens')} != usage {calc['output_tokens']}"
            )
    else:
        result["status"] = "SKIPPED"
        return result

    if result["status"] == "OK" and result["recomputed_amount"] is not None:
        diff = abs(result["recomputed_amount"] - stored_amount)
        if diff > _TOLERANCE:
            result["status"] = "AMOUNT_MISMATCH"
            result["note"] = f"差额 {diff}"
    return result


def verify(limit: int = 50, record_id: int = 0, usage_type: str = "") -> int:
    where = []
    params = []
    if record_id:
        where.append("id=%s")
        params.append(record_id)
    if usage_type:
        where.append("usage_type=%s")
        params.append(usage_type)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    rows = db.query_all(
        f"""SELECT id, usage_type, model, request_id, input_tokens, output_tokens,
                   total_tokens, audio_seconds, amount, status, created_at, raw_usage
            FROM shm_api_usage {where_sql}
            ORDER BY id DESC LIMIT %s""",
        tuple(params) + (int(limit),),
    ) or []

    print(f"{'ID':>5}  {'类型':<14} {'记录金额':>13} {'重算金额':>13}  {'状态':<16} 说明")
    print("-" * 100)
    problems = 0
    checked = 0
    for row in rows:
        item = _check_row(row)
        if item["status"] == "SKIPPED":
            continue
        checked += 1
        recomputed = item["recomputed_amount"]
        recomputed_str = f"{recomputed:.8f}" if recomputed is not None else "-"
        if item["status"] not in ("OK", "NO_USAGE"):
            problems += 1
        flag = "" if item["status"] == "OK" else "  <<<"
        print(
            f"{item['id']:>5}  {item['usage_type']:<14} "
            f"{item['stored_amount']:>13.8f} {recomputed_str:>13}  "
            f"{item['status']:<16} {item['note']}{flag}"
        )

    print("-" * 100)
    print(f"共检查 {checked} 条，异常 {problems} 条")
    return 0 if problems == 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按上游 usage 复核 API 费用")
    parser.add_argument("--limit", type=int, default=50, help="检查最近多少条（默认 50）")
    parser.add_argument("--id", type=int, default=0, help="只检查指定记录 ID")
    parser.add_argument("--type", default="", help="只检查指定类型：deepseek_ocr / asr_realtime")
    args = parser.parse_args(argv)
    return verify(limit=args.limit, record_id=args.id, usage_type=args.type)


if __name__ == "__main__":
    sys.exit(main())
