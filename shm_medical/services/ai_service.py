"""DeepSeek 视觉模型：检查检验报告图片 OCR 文字提取。

2026 年 DeepSeek 官方 API 已支持图片理解（deepseek-flash），
可直接把报告图片以 base64 data URL 传入 Chat Completions 完成 OCR。

当前需求：只保留图片 OCR 原始文字，不做结构化解读；同时返回 token usage 供费用统计。
"""
import base64
import logging
from dataclasses import dataclass

from openai import OpenAI

from ..config import settings

logger = logging.getLogger(__name__)

OCR_PROMPT = """请识别这张图片中的所有文字，并原样输出。

要求：
1. 严格按照图片中的排版顺序输出文字，保持段落、换行和表格的行列结构。
2. 只输出识别出的文字本身，不要任何解读、分析、总结、Markdown 标记或说明性开头结尾。
3. 数字、单位、符号要准确识别，不确定的字用「?」标注，禁止编造。
4. 表格内容尽量用简洁的对齐方式呈现（如用空格或 | 分隔）。
5. 如果图片中没有文字，只输出「（未识别到文字）」。
"""


@dataclass
class OCRResult:
    text: str
    model: str
    request_id: str
    usage: dict


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _extract_usage(raw_usage) -> dict:
    """把 OpenAI/DeepSeek 的 usage 对象统一成可 JSON 序列化的 dict。"""
    if raw_usage is None:
        return {}
    if hasattr(raw_usage, "model_dump"):
        data = raw_usage.model_dump()
    elif isinstance(raw_usage, dict):
        data = dict(raw_usage)
    else:
        data = {
            "prompt_tokens": getattr(raw_usage, "prompt_tokens", 0),
            "completion_tokens": getattr(raw_usage, "completion_tokens", 0),
            "total_tokens": getattr(raw_usage, "total_tokens", 0),
            "prompt_cache_hit_tokens": getattr(raw_usage, "prompt_cache_hit_tokens", 0),
            "prompt_cache_miss_tokens": getattr(raw_usage, "prompt_cache_miss_tokens", 0),
        }

    data["prompt_tokens"] = _as_int(data.get("prompt_tokens"))
    data["completion_tokens"] = _as_int(data.get("completion_tokens"))
    data["total_tokens"] = _as_int(data.get("total_tokens")) or (
        data["prompt_tokens"] + data["completion_tokens"]
    )
    data["prompt_cache_hit_tokens"] = _as_int(data.get("prompt_cache_hit_tokens"))
    data["prompt_cache_miss_tokens"] = _as_int(data.get("prompt_cache_miss_tokens"))
    return data


def ocr_report(image_bytes: bytes, mime: str = "image/jpeg") -> OCRResult:
    """调用 DeepSeek 视觉模型提取报告图片中的原始文字。

    失败时抛出 RuntimeError（HTTP 层转为 502），调用方负责落库错误处理。
    """
    if not settings.DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY 未配置，请在 .env 中填写")

    client = OpenAI(
        api_key=settings.DEEPSEEK_API_KEY,
        base_url=settings.DEEPSEEK_BASE_URL,
        timeout=settings.DEEPSEEK_TIMEOUT,
    )
    b64 = base64.b64encode(image_bytes).decode("ascii")

    resp = client.chat.completions.create(
        model=settings.DEEPSEEK_MODEL,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": OCR_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{b64}",
                            "detail": "high",
                        },
                    },
                ],
            }
        ],
        temperature=0.0,
    )
    content = (resp.choices[0].message.content or "").strip()
    logger.debug("AI 识别结果：%r", content)
    logger.debug("AI 返回：%r", resp)
    # 去掉模型偶尔套上的 markdown 代码块围栏
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    if not content:
        raise RuntimeError("AI 未返回任何识别内容")

    return OCRResult(
        text=content,
        model=getattr(resp, "model", "") or settings.DEEPSEEK_MODEL,
        request_id=getattr(resp, "id", "") or "",
        usage=_extract_usage(getattr(resp, "usage", None)),
    )
