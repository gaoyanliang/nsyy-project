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
    key = get_storage().save(data, "audio", f"record{ext}")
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

    last_id, _ = db.execute(
        """INSERT INTO shm_voice_record
           (comp_name, customer_id, customer_name, id_card, transcript, audio_key, audio_name, duration_seconds, created_by)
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
    return {"id": last_id, "message": "语音记录已保存"}
