"""实时语音 ASR 代理：浏览器 WS -> 本服务 -> 阿里云百炼 qwen-audio 实时模型。

密钥只在后端使用，前端无感。协议：
  前端 -> 后端: {type:"audio", data:"<base64 PCM16>"} / {type:"commit"} / {type:"ping"}
  后端 -> 前端: {type:"preview", text:"已确认", stash:"临时草稿"} / {type:"final", text:"整句"}
               {type:"speech_start"} / {type:"speech_stop"} / {type:"error", text:"..."} / {type:"pong"}
"""
import asyncio
import base64
import inspect
import json
import logging

from fastapi import WebSocket, WebSocketDisconnect
import websockets

from ..config import settings
from ..security import decode_access_token
from ..database import db
from .usage_service import merge_usage, record_asr_usage

logger = logging.getLogger(__name__)


def _websocket_headers_kwarg() -> str:
    """兼容不同 websockets 版本：旧版用 extra_headers，新版用 additional_headers。"""
    try:
        params = inspect.signature(websockets.connect).parameters
    except (TypeError, ValueError):
        return "additional_headers"
    if "additional_headers" in params:
        return "additional_headers"
    if "extra_headers" in params:
        return "extra_headers"
    return "additional_headers"


async def asr_websocket_endpoint(websocket: WebSocket):
    await websocket.accept()

    # 鉴权：前端通过 query param 传 JWT（WebSocket 无法自定义 header 的场景）
    token = websocket.query_params.get("token", "")
    payload = decode_access_token(token) if token else None
    if not payload or not payload.get("sub"):
        await websocket.send_json({"type": "error", "text": "未登录或 Token 无效"})
        await websocket.close()
        return
    user = db.query_one(
        "SELECT pers_id, comp_name FROM shm_user WHERE username=%s AND status=1",
        (payload["sub"],),
    )
    if not user:
        await websocket.send_json({"type": "error", "text": "账号不存在或已禁用"})
        await websocket.close()
        return
    comp_name = user.get("comp_name") or ""
    pers_id = user.get("pers_id")
    asr_session_id = (websocket.query_params.get("session_id") or "")[:64]

    if not settings.ALIYUN_API_KEY or not settings.ALIYUN_WORKSPACE_ID:
        await websocket.send_json({"type": "error", "text": "ASR 服务未配置：请设置 ALIYUN_API_KEY 和 ALIYUN_WORKSPACE_ID"})
        await websocket.close()
        return

    headers = {"Authorization": f"Bearer {settings.ALIYUN_API_KEY}"}
    connect_kwargs = {
        "ping_interval": 20,
        "ping_timeout": 60,
        "max_size": None,
        _websocket_headers_kwarg(): headers,
    }
    try:
        upstream = await websockets.connect(settings.asr_ws_url, **connect_kwargs)
    except Exception as e:
        logger.exception("连接阿里云 ASR 失败")
        await websocket.send_json({"type": "error", "text": f"连接语音服务失败：{e}"})
        await websocket.close()
        return

    # PCM16 / 16kHz / 单声道：字节数 / 32000 = 音频秒数
    audio_bytes = 0
    transcript_chars = 0
    response_usages = {}      # response_id -> 该轮 usage（去重）
    session_total_usage = {}  # 若上游在 session.* 事件里给了会话累计用量，优先用它
    usage_recorded = False
    frontend_done = asyncio.Event()

    def _summed_usage() -> tuple:
        """汇总本会话用量：优先用上游给的会话累计值（且必须不少于逐轮累加值）。"""
        total = {}
        events = []
        for rid, usage in response_usages.items():
            total = merge_usage(total, usage)
            events.append({"response_id": rid, "usage": usage})
        if session_total_usage:
            events.append({"type": "session_total", "usage": session_total_usage})
            try:
                st_total = int(session_total_usage.get("total_tokens") or 0)
                sum_total = int(total.get("total_tokens") or 0)
            except (TypeError, ValueError):
                st_total, sum_total = 0, 0
            if st_total >= sum_total:
                return dict(session_total_usage), events
            logger.warning(
                "ASR 会话累计 usage(%s) 小于逐轮累加(%s)，按逐轮计算", st_total, sum_total
            )
        return total, events

    def record_usage(status: int = 1, error_msg: str = "") -> None:
        nonlocal usage_recorded
        if usage_recorded:
            return
        usage_recorded = True
        seconds = round(audio_bytes / 32000.0, 2)
        if seconds <= 0 or not comp_name:
            return
        usage_sum, events = _summed_usage()
        try:
            amount = record_asr_usage(
                comp_name=comp_name,
                pers_id=pers_id,
                model=settings.ALIYUN_ASR_MODEL,
                audio_seconds=seconds,
                usage=usage_sum,
                usage_events=events,
                transcript_chars=transcript_chars,
                request_id=asr_session_id,
                status=status,
                error_msg=error_msg,
            )
            logger.info(
                "ASR 费用：%.8f %s，音频 %.2f 秒",
                amount, settings.USAGE_CURRENCY, seconds,
            )
        except Exception:
            logger.exception("保存 ASR 费用失败")

    session_config = {
        "type": "session.update",
        "session": {
            "input_audio_format": "pcm",
            "sample_rate": 16000,
            "input_audio_transcription": {"language": "zh"},
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.0,
                "silence_duration_ms": 400,
            },
        },
    }
    if settings.ASR_TEXT_ONLY_OUTPUT:
        # 只做转写：不要模型返回语音，避免按音频输出计费
        session_config["session"]["modalities"] = ["text"]
    await upstream.send(json.dumps(session_config))

    async def to_upstream():
        """接收前端音频，转发给阿里云，并累计音频字节数。"""
        nonlocal audio_bytes
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "audio":
                    audio_b64 = msg.get("data", "")
                    try:
                        audio_bytes += len(base64.b64decode(audio_b64))
                    except Exception:
                        pass
                    await upstream.send(json.dumps({
                        "type": "input_audio_buffer.append",
                        "audio": audio_b64,
                    }))
                elif mtype == "commit":
                    # VAD 模式下服务端会自动断句并提交，这里无需干预；
                    # 保持会话存活，以便用户停止后可继续录音
                    pass
                elif mtype == "finish":
                    await upstream.send(json.dumps({"type": "session.finish"}))
                elif mtype == "ping":
                    await websocket.send_json({"type": "pong"})
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            # 前端断开：先关上游，让 to_frontend 结束；再等它把缓冲的 usage 事件读完，
            # 最后统一记账（两个方向都已完成，用量完整）
            try:
                await upstream.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(frontend_done.wait(), timeout=3)
            except asyncio.TimeoutError:
                logger.warning("等待上游事件处理超时，按已收到的 usage 记账")
            record_usage()

    async def to_frontend():
        """接收阿里云事件，映射为前端协议。

        阿里云 Qwen-ASR-Realtime 协议（实测 qwen-audio-3.0-realtime-flash）：
          - conversation.item.input_audio_transcription.delta 高频事件：
              text   = 当前句子已确认前缀（通常为空）
              stash  = 临时草稿（整句替换、持续被修正，如 今→今天天→今天天气不错）
              实时预览 = text + stash
          - conversation.item.input_audio_transcription.completed：
              transcript = 该句最终识别结果
          注意：response.audio_transcript.* 是模型"回答"的文本，不是用户转写，必须忽略。
        """
        nonlocal transcript_chars, session_total_usage
        try:
            async for raw in upstream:
                try:
                    event = json.loads(raw)
                except Exception:
                    continue
                logger.debug(f"ASR 上游事件: {event}")
                etype = event.get("type", "")
                _usage = event.get("usage")
                if isinstance(_usage, dict) and _usage:
                    if etype.startswith("response."):
                        # 一轮回答结束，一题一条 usage；按 response id 去重后累加
                        resp = event.get("response") or {}
                        rid = (resp.get("id") if isinstance(resp, dict) else None) \
                            or event.get("response_id") or f"seq{len(response_usages)}"
                        response_usages[rid] = _usage
                    elif etype.startswith("session."):
                        # 会话级累计用量，直接作为总量
                        session_total_usage = _usage

                if etype in (
                    "conversation.item.input_audio_transcription.delta",
                    "conversation.item.input_audio_transcription.text",
                ):
                    # 整句预览：已确认 text + 临时 stash，前端做整句替换
                    confirmed = event.get("text") or ""
                    tentative = event.get("stash") or ""
                    if confirmed or tentative:
                        await websocket.send_json({
                            "type": "preview", "text": confirmed, "stash": tentative,
                        })
                elif etype == "conversation.item.input_audio_transcription.completed":
                    text = (event.get("transcript") or "").strip()
                    if text:
                        transcript_chars += len(text)
                        await websocket.send_json({"type": "final", "text": text})
                elif etype == "conversation.item.input_audio_transcription.failed":
                    err = event.get("error", {})
                    msg = err.get("message", "识别失败") if isinstance(err, dict) else str(err)
                    await websocket.send_json({"type": "error", "text": f"本句识别失败：{msg}"})
                elif etype == "input_audio_buffer.speech_started":
                    await websocket.send_json({"type": "speech_start"})
                elif etype == "input_audio_buffer.speech_stopped":
                    await websocket.send_json({"type": "speech_stop"})
                elif etype == "session.finished":
                    record_usage()
                    await websocket.send_json({"type": "done"})
                    break
                elif etype == "error":
                    err = event.get("error", {})
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    await websocket.send_json({"type": "error", "text": msg})
        except Exception as e:
            logger.warning(f"ASR 上游读取结束：{e}")
        finally:
            # 上游结束（session.finished / 报错 / 空闲超时关闭）时 usage 已全部处理完，
            # 立即记账，避免等前端断开（页面一直开着时会拖到几分钟后）
            frontend_done.set()
            record_usage()

    try:
        await asyncio.gather(to_upstream(), to_frontend())
    finally:
        record_usage()
        try:
            await upstream.close()
        except Exception:
            pass
