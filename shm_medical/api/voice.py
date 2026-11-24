"""语音录入：实时 ASR WebSocket + 录音文件上传 + 转写记录保存。"""
import logging
import mimetypes

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException, WebSocket, WebSocketDisconnect

from ..database import db
from ..security import validate_id_card_detail
from ..storage import get_storage
from ..services.asr_service import asr_websocket_endpoint
from .deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["语音录入"])

_AUDIO_EXT = {".webm", ".wav", ".mp3", ".ogg", ".m4a", ".aac"}
_AUDIO_MIME = {
    ".webm": "audio/webm",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
}


@router.websocket("/ws/transcribe")
async def ws_transcribe(websocket: WebSocket):
    """实时语音转写 WebSocket（密钥只在后端）。"""
    await asr_websocket_endpoint(websocket)


@router.post("/audio/upload", summary="上传录音文件")
async def upload_audio(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    name = file.filename or "record.webm"
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ".webm"
    if ext not in _AUDIO_EXT:
        ext = ".webm"
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    try:
        key = get_storage().save(data, "audio", f"record{ext}")
    except Exception as e:
        logger.exception("保存录音文件失败")
        raise HTTPException(status_code=503, detail="文件存储暂不可用，请稍后重试") from e
    return {
        "key": key,
        "filename": name,
        "size": len(data),
        "content_type": _AUDIO_MIME.get(ext, "audio/webm"),
    }


@router.post("/save", summary="保存语音转写记录")
def save_voice(
    customer_name: str = Form(...),
    id_card: str = Form(...),
    transcript: str = Form(""),
    audio_key: str = Form(""),
    duration_seconds: int = Form(0),
    asr_session_id: str = Form(""),
    current_user: dict = Depends(get_current_user),
):
    customer_name = customer_name.strip()
    id_card = id_card.strip()
    if not customer_name:
        raise HTTPException(status_code=400, detail="客户姓名不能为空")
    valid, reason = validate_id_card_detail(id_card)
    if not valid:
        raise HTTPException(status_code=400, detail=reason)

    customer = db.query_one(
        "SELECT id FROM shm_customer WHERE comp_name=%s AND id_card=%s",
        (current_user["comp_name"], id_card),
    )
    if customer:
        customer_id = customer["id"]
    else:
        customer_id, _ = db.execute(
            "INSERT INTO shm_customer (comp_name, name, id_card, created_by) VALUES (%s,%s,%s,%s)",
            (current_user["comp_name"], customer_name, id_card, current_user["pers_id"]),
        )

    # 记录本次实时会话 ID：会话结束、费用落库后会用它在费用侧反向关联本条语音记录
    try:
        last_id, _ = db.execute(
            """INSERT INTO shm_voice_record
               (comp_name, customer_id, customer_name, id_card, transcript, audio_key, audio_name,
                duration_seconds, created_by, asr_session_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                current_user["comp_name"],
                customer_id,
                customer_name,
                id_card,
                transcript,
                audio_key or None,
                (audio_key or "").split("/")[-1] or None,
                duration_seconds,
                current_user["pers_id"],
                asr_session_id or None,
            ),
        )
    except Exception:
        # 兼容尚未执行 asr_session_id 升级 SQL 的库
        logger.warning("shm_voice_record 缺少 asr_session_id 字段，请执行升级 SQL（见 init.sql）")
        last_id, _ = db.execute(
            """INSERT INTO shm_voice_record
               (comp_name, customer_id, customer_name, id_card, transcript, audio_key, audio_name,
                duration_seconds, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                current_user["comp_name"],
                customer_id,
                customer_name,
                id_card,
                transcript,
                audio_key or None,
                (audio_key or "").split("/")[-1] or None,
                duration_seconds,
                current_user["pers_id"],
            ),
        )

    # 把本次 WebSocket 会话产生的 ASR 费用关联到语音记录，历史列表可显示每条费用
    try:
        if asr_session_id:
            db.execute(
                """UPDATE shm_api_usage
                   SET biz_type='voice', biz_id=%s
                   WHERE request_id=%s AND usage_type='asr_realtime' AND comp_name=%s""",
                (last_id, asr_session_id, current_user["comp_name"]),
            )
        else:
            db.execute(
                """UPDATE shm_api_usage
                   SET biz_type='voice', biz_id=%s
                   WHERE id IN (
                       SELECT id FROM (
                           SELECT id FROM shm_api_usage
                           WHERE comp_name=%s AND pers_id=%s AND usage_type='asr_realtime'
                             AND biz_id IS NULL
                             AND created_at >= NOW() - INTERVAL 30 MINUTE
                           ORDER BY id DESC LIMIT 1
                       ) latest
                   )""",
                (last_id, current_user["comp_name"], current_user["pers_id"]),
            )
    except Exception:
        logger.exception("关联语音 ASR 费用失败")

    return {"id": last_id, "message": "语音记录已保存"}
