"""检查检验报告：上传 -> MD5 去重 -> DeepSeek OCR 文字提取 -> 结果落库 -> 下载。"""
import hashlib
import json
import logging
import mimetypes
from pathlib import Path

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, Response

from ..config import settings
from ..database import db
from ..security import validate_id_card_detail, mask_id_card
from ..storage import get_storage
from ..services.ai_service import ocr_report
from ..services.usage_service import record_deepseek_usage
from .deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/report", tags=["报告解读"])

_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
_MIME_FALLBACK = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff",
}


def _row_to_dict(row: dict) -> dict:
    d = dict(row)
    try:
        d["abnormal_items"] = json.loads(row.get("abnormal_items") or "[]")
    except Exception:
        d["abnormal_items"] = []
    if d.get("id_card"):
        d["id_card_masked"] = mask_id_card(d["id_card"])
    return d


@router.post("/interpret", summary="上传报告并 OCR 提取文字（MD5 命中则直接返回缓存）")
async def interpret(
    file: UploadFile = File(...),
    customer_name: str = Form(...),
    id_card: str = Form(...),
    current_user: dict = Depends(get_current_user),
):
    customer_name = customer_name.strip()
    id_card = id_card.strip()
    if not customer_name:
        raise HTTPException(status_code=400, detail="客户姓名不能为空")
    valid, reason = validate_id_card_detail(id_card)
    if not valid:
        raise HTTPException(status_code=400, detail=reason)

    name = file.filename or "report.png"
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in _IMAGE_EXT:
        raise HTTPException(status_code=400, detail="仅支持 jpg/png/gif/webp/bmp/tif 图片格式")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > 32 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="图片不能超过 32MB")
    file_md5 = hashlib.md5(data).hexdigest()
    comp = current_user["comp_name"]

    # 1) MD5 去重：同公司同一份报告直接读库，不重复调用 AI
    cached = db.query_one(
        "SELECT * FROM shm_report_record WHERE comp_name=%s AND file_md5=%s AND status=1 AND deleted_at IS NULL",
        (comp, file_md5),
    )
    if cached:
        return {"from_cache": True, "record": _row_to_dict(cached)}

    # 2) 未命中：先存文件，再调 DeepSeek 解读
    #    存储故障不应阻塞 OCR：存文件失败时降级为不保存原图（file_key 落空），
    #    识别文字、费用记录仍正常写入。
    try:
        key = get_storage().save(data, "report", name)
    except Exception as e:
        logger.exception("保存报告原图失败，继续执行 OCR：%s", e)
        key = ""
    mime = _MIME_FALLBACK.get(ext, "image/jpeg")

    customer = db.query_one(
        "SELECT id FROM shm_customer WHERE comp_name=%s AND id_card=%s", (comp, id_card)
    )
    customer_id = customer["id"] if customer else None

    try:
        result = ocr_report(data, mime)
    except Exception as e:
        logger.exception("DeepSeek 报告 OCR 失败")
        # 失败也落一条记录，便于重试（下次同 MD5 命中 status!=1 会重新解读）
        db.execute(
            """INSERT INTO shm_report_record
               (comp_name, customer_id, customer_name, id_card, file_md5, file_key, file_name, file_size,
                status, error_msg, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,2,%s,%s)""",
            (comp, customer_id, customer_name, id_card, file_md5, key, name, len(data),
             str(e)[:500], current_user["pers_id"]),
        )
        record_deepseek_usage(
            comp_name=comp,
            pers_id=current_user["pers_id"],
            model=settings.DEEPSEEK_MODEL,
            usage={},
            biz_type="report",
            status=2,
            error_msg=str(e),
        )
        raise HTTPException(status_code=502, detail=f"AI OCR 识别失败：{e}")

    if not customer_id:
        customer_id, _ = db.execute(
            "INSERT INTO shm_customer (comp_name, name, id_card, created_by) VALUES (%s,%s,%s,%s)",
            (comp, customer_name, id_card, current_user["pers_id"]),
        )

    last_id, _ = db.execute(
        """INSERT INTO shm_report_record
           (comp_name, customer_id, customer_name, id_card, file_md5, file_key, file_name, file_size,
            status, raw_text, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)""",
        (
            comp, customer_id, customer_name, id_card, file_md5, key, name, len(data),
            result.text, current_user["pers_id"],
        ),
    )
    try:
        amount = record_deepseek_usage(
            comp_name=comp,
            pers_id=current_user["pers_id"],
            model=result.model,
            usage=result.usage,
            request_id=result.request_id,
            biz_type="report",
            biz_id=last_id,
        )
        logger.info("DeepSeek OCR 费用：%.8f %s", amount, settings.USAGE_CURRENCY)
    except Exception:
        logger.exception("保存 DeepSeek OCR 费用失败")

    row = db.query_one("SELECT * FROM shm_report_record WHERE id=%s", (last_id,))
    return {"from_cache": False, "record": _row_to_dict(row)}


@router.get("/{record_id}", summary="报告 OCR 详情")
def get_report(record_id: int, current_user: dict = Depends(get_current_user)):
    row = db.query_one(
        "SELECT * FROM shm_report_record WHERE id=%s AND comp_name=%s AND deleted_at IS NULL",
        (record_id, current_user["comp_name"]),
    )
    if not row:
        raise HTTPException(status_code=404, detail="记录不存在")
    return _row_to_dict(row)


@router.get("/{record_id}/image", summary="查看报告原图")
def report_image(record_id: int, current_user: dict = Depends(get_current_user)):
    row = db.query_one(
        "SELECT file_key, file_name FROM shm_report_record WHERE id=%s AND comp_name=%s AND deleted_at IS NULL",
        (record_id, current_user["comp_name"]),
    )
    if not row:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not (row.get("file_key") or "").strip():
        raise HTTPException(status_code=404, detail="报告原图未保存")
    try:
        path = get_storage().get_path(row["file_key"])
    except Exception as e:
        logger.exception("读取报告原图失败")
        raise HTTPException(status_code=503, detail="文件存储暂不可用，请稍后重试") from e
    mime, _ = mimetypes.guess_type(row["file_name"] or "")
    return FileResponse(path, media_type=mime or "image/jpeg", filename=row["file_name"])


@router.get("/{record_id}/download", summary="下载 OCR 识别文字（TXT）")
def download_interpretation(record_id: int, current_user: dict = Depends(get_current_user)):
    row = db.query_one(
        "SELECT * FROM shm_report_record WHERE id=%s AND comp_name=%s AND deleted_at IS NULL",
        (record_id, current_user["comp_name"]),
    )
    if not row:
        raise HTTPException(status_code=404, detail="记录不存在")
    d = _row_to_dict(row)
    lines = [
        "检查检验报告 OCR 识别文字",
        "=" * 40,
        f"客户姓名：{d.get('customer_name')}",
        f"身份证号：{d.get('id_card_masked')}",
        f"报告文件：{d.get('file_name')}",
        f"识别时间：{d.get('created_at')}",
        "",
        d.get("raw_text") or "",
    ]
    content = "\n".join(lines)
    filename = f"报告文字_{d.get('customer_name')}_{record_id}.txt"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename*=UTF-8\'\'{_quote(filename)}'},
    )


def _quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s)
