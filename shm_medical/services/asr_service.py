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
    user = db.query_one("SELECT 1 FROM shm_user WHERE username=%s AND status=1", (payload["sub"],))
    if not user:
        await websocket.send_json({"type": "error", "text": "账号不存在或已禁用"})
        await websocket.close()
        return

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
    await upstream.send(json.dumps(session_config))

    async def to_upstream():
        """接收前端音频，转发给阿里云。"""
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "audio":
                    await upstream.send(json.dumps({
                        "type": "input_audio_buffer.append",
                        "audio": msg.get("data", ""),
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
        try:
            async for raw in upstream:
                try:
                    event = json.loads(raw)
                except Exception:
                    continue
                etype = event.get("type", "")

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
                    await websocket.send_json({"type": "done"})
                    break
                elif etype == "error":
                    err = event.get("error", {})
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    await websocket.send_json({"type": "error", "text": msg})
        except Exception as e:
            logger.warning(f"ASR 上游读取结束：{e}")

    try:
        await asyncio.gather(to_upstream(), to_frontend())
    finally:
        try:
            await upstream.close()
        except Exception:
            pass
