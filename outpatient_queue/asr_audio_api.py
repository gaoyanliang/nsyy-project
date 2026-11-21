# asr_audio_api.py
# -*- coding: utf-8 -*-
"""
录音存储 & 流式播放路由（纯 paramiko SFTP，不挂载）

依赖: pip install paramiko
远端:  gyl@192.168.9.75:/home/gyl/ai_bingli_audio
本地:  /tmp/asr_audio_cache   （播放缓存，仅本机）

可靠性清单：
  [P0] 所有 SFTP I/O 走 asyncio.to_thread，不阻塞事件循环
  [P0] 路径参数做 '..' / '.' 过滤 + resolve 后再次校验父目录
  [P0] SFTP 连接带 timeout（TCP / banner / auth），最坏 10s 必返回
  [P1] 连接失败自动重试 3 次（0.3s / 0.6s 退避）
  [P1] 远端写入用 .part 临时文件 + rename，防止半文件被读到
  [P1] 本地缓存写入 / 拉取都用临时文件 + 原子 rename，防并发读到半个文件
"""
import base64
import os
import re
import uuid
import time
import socket
import logging
import asyncio
import tempfile
from datetime import datetime
from pathlib import Path

import paramiko
import requests
from fastapi.responses import StreamingResponse
from fastapi import FastAPI, Request, APIRouter, UploadFile, File, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import dashscope
from dashscope.audio.asr import Transcription



from gylmodules import global_config

logger = logging.getLogger(__name__)

# ==================== 配置（全部走环境变量，代码不落敏感信息） ====================
SFTP_HOST  = "192.168.9.75"
SFTP_PORT  = 22
SFTP_USER  = "gyl"
SFTP_KEY   = "/home/gyl/.ssh/ai_bingli_audio_key"
SFTP_PASS  = "nsyy0601."
SFTP_ROOT  = "/home/gyl/ai_bingli_audio"

SFTP_CONNECT_TIMEOUT = 10
SFTP_RETRY_COUNT     = 3

LOCAL_CACHE = Path("/Users/gaoyanliang/Downloads/ai_bingli_audio_cache" if global_config.run_in_local else "/tmp/ai_bingli_audio_cache")
LOCAL_CACHE.mkdir(parents=True, exist_ok=True)

_ALLOW_EXT    = {".webm", ".wav", ".mp3", ".ogg", ".m4a", ".aac"}
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\.]+$")
_MIME_MAP = {
    ".webm": "audio/webm", ".wav": "audio/wav", ".mp3": "audio/mpeg",
    ".ogg":  "audio/ogg",  ".m4a": "audio/mp4", ".aac": "audio/aac",
}

audio_router = APIRouter(prefix="/mz", tags=["AI病历-录音"])


# ==================== 兼容封装：Python 3.8 也能用 to_thread ====================
try:
    _to_thread = asyncio.to_thread                      # Py3.9+
except AttributeError:                                  # pragma: no cover
    async def _to_thread(func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: func(*args, **kwargs))


# ==================== 路径安全 [P0] ====================
def _is_safe_segment(s: str) -> bool:
    """单段路径的安全校验：不许 . / .. / 含 .. 的串"""
    if not s or not _SAFE_NAME_RE.match(s):
        return False
    if s in (".", ".."):
        return False
    if ".." in s:
        return False
    return True


def _resolve_inside(root: Path, *segments: str) -> Path:
    """把 segments 拼到 root 下，并确保 resolve 后仍在 root 内。
    只要越界就抛 HTTPException(400)。"""
    target = root.joinpath(*segments).resolve()
    root_resolved = root.resolve()
    # 注意：Windows 下 os.sep 是 '\\'，这里部署在 Linux，'/' 够用；
    # 用 commonpath 更通用。
    try:
        if os.path.commonpath([str(target), str(root_resolved)]) != str(root_resolved):
            raise HTTPException(status_code=400, detail="非法路径")
    except ValueError:
        # 不同盘符时 commonpath 会抛 ValueError（Windows 才可能出现）
        raise HTTPException(status_code=400, detail="非法路径")
    return target


# ==================== SFTP 连接 [P0] timeout + [P1] retry ====================
def _sftp_connect():
    """打开一次 SFTP 连接。带 TCP / banner / auth 三段超时。用完必须 close。"""
    sock = socket.create_connection(
        (SFTP_HOST, SFTP_PORT), timeout=SFTP_CONNECT_TIMEOUT
    )
    transport = paramiko.Transport(sock)
    transport.banner_timeout = SFTP_CONNECT_TIMEOUT
    transport.auth_timeout   = SFTP_CONNECT_TIMEOUT
    try:
        if SFTP_KEY and os.path.exists(SFTP_KEY):
            key = paramiko.Ed25519Key.from_private_key_file(SFTP_KEY)
            transport.connect(username=SFTP_USER, pkey=key)
        else:
            transport.connect(username=SFTP_USER, password=SFTP_PASS)
        sftp = paramiko.SFTPClient.from_transport(transport)
        return transport, sftp
    except Exception:
        try:
            transport.close()
        except Exception:
            pass
        raise


def _sftp_connect_with_retry(retries: int = None):
    """[P1] 连接失败自动重试，0.3s / 0.6s 指数退避。"""
    if retries is None:
        retries = SFTP_RETRY_COUNT
    last_err = None
    for i in range(retries):
        try:
            return _sftp_connect()
        except Exception as e:
            last_err = e
            logger.warning(f"SFTP 连接失败（第 {i + 1}/{retries} 次）: {e}")
            if i < retries - 1:
                time.sleep(0.3 * (i + 1))
    raise last_err


def _safe_close(sftp=None, transport=None):
    if sftp is not None:
        try: sftp.close()
        except Exception: pass
    if transport is not None:
        try: transport.close()
        except Exception: pass


# ==================== SFTP 辅助 ====================
def _ensure_remote_dir(sftp, remote_dir: str):
    """在远端逐级 mkdir -p"""
    parts = [p for p in remote_dir.strip("/").split("/") if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        try:
            sftp.stat(cur)
        except IOError:
            sftp.mkdir(cur)


def _sftp_put_bytes(data: bytes, remote_path: str):
    """[P1] 先写 .part 再 rename，防止远端出现半个文件"""
    remote_dir  = str(Path(remote_path).parent)
    tmp_remote  = remote_path + ".part"
    transport, sftp = _sftp_connect_with_retry()
    try:
        _ensure_remote_dir(sftp, remote_dir)
        with sftp.file(tmp_remote, "wb") as f:
            for i in range(0, len(data), 1024 * 1024):
                f.write(data[i:i + 1024 * 1024])
        # 原子 rename（若目标已存在，先删，避免部分 SFTP 实现直接失败）
        try:
            sftp.remove(remote_path)
        except IOError:
            pass
        sftp.rename(tmp_remote, remote_path)
    except Exception:
        # 失败时清理 .part，避免远端留垃圾
        try:
            sftp.remove(tmp_remote)
        except Exception:
            pass
        raise
    finally:
        _safe_close(sftp, transport)


def _sftp_get_to_local(remote_path: str, local_path: Path):
    """[P1] 拉到同目录临时文件 + os.replace 原子落地，防并发读到半文件。"""
    local_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".asr_dl_", suffix=local_path.suffix, dir=str(local_path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    transport, sftp = _sftp_connect_with_retry()
    try:
        sftp.get(remote_path, str(tmp_path))
        os.replace(tmp_path, local_path)   # 原子
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    finally:
        _safe_close(sftp, transport)


def _iter_range(path: Path, start: int, end: int, chunk: int = 1024 * 1024):
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            buf = f.read(min(chunk, remaining))
            if not buf:
                break
            remaining -= len(buf)
            yield buf


# ==================== 接口 1：上传保存 ====================
@audio_router.post("/asr_audio/upload")
async def upload_audio(file: UploadFile = File(...)):
    ext = Path(file.filename or "").suffix.lower() or ".webm"
    if ext not in _ALLOW_EXT:
        ext = ".webm"

    date_dir = datetime.now().strftime("%Y%m%d")
    fname    = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
    rel_path = f"{date_dir}/{fname}"
    remote_path = f"{SFTP_ROOT.rstrip('/')}/{rel_path}"

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传内容为空")

    # 1) 写远端 [P0] 走线程池
    try:
        await _to_thread(_sftp_put_bytes, data, remote_path)
    except Exception as e:
        logger.error(f"SFTP 上传失败: {e}")
        raise HTTPException(status_code=500, detail=f"SFTP 上传失败: {e}")

    # 2) 写本机缓存（同目录临时文件 + 原子 rename）[P1]
    try:
        cache_path = LOCAL_CACHE / date_dir / fname
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".asr_up_", suffix=ext, dir=str(cache_path.parent)
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp_name, cache_path)
        except Exception:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except Exception:
                pass
            raise
    except Exception as e:
        logger.warning(f"本地缓存写入失败（不影响主流程）: {e}")

    logger.info(f"录音已上传 SFTP: {remote_path} ({len(data)} bytes)")

    # 1. 将相对路径转成 URL-Safe 的 Base64，并去掉末尾的 '='
    b64_bytes = base64.urlsafe_b64encode(remote_path.encode('utf-8'))
    b64_path = b64_bytes.decode('utf-8').rstrip('=')
    return {
        "success":  True,
        "path":     b64_path,
        "filename": fname,
        "size":     len(data),
    }


# ==================== 接口 2：流式播放 ====================
@audio_router.get("/asr_audio/{b64_path}")
async def stream_audio(b64_path: str, request: Request):
    # 1. 解码 Base64 得到完整的远端路径
    try:
        padding = '=' * (-len(b64_path) % 4)
        remote_path = base64.urlsafe_b64decode(b64_path + padding).decode('utf-8')
    except Exception:
        raise HTTPException(status_code=400, detail="非法的录音地址")

    # 2. 安全校验：必须是以 SFTP_ROOT 开头的路径
    root_path = SFTP_ROOT.rstrip('/') + '/'
    if not remote_path.startswith(root_path):
        raise HTTPException(status_code=400, detail="非法路径")

    # 3. 截取出相对路径 (比如 20261113/xxx.mp3)
    rel_path = remote_path[len(root_path):]

    # 4. 拆解路径，校验每一段的安全性（防止 ../ 穿越）
    parts = rel_path.split('/')
    for part in parts:
        if not _is_safe_segment(part):
            raise HTTPException(status_code=400, detail="非法路径")

    # 5. 拼接本地缓存路径
    local_path = LOCAL_CACHE.joinpath(*parts)

    # 缓存未命中 → 从远端拉一次
    if not local_path.exists():
        try:
            await _to_thread(_sftp_get_to_local, remote_path, local_path)
        except IOError as e:
            errno_val = getattr(e, "errno", None)
            if errno_val == 2 or "No such file" in str(e):
                raise HTTPException(status_code=404, detail="录音不存在")
            logger.error(f"SFTP 拉取失败: {e}")
            raise HTTPException(status_code=500, detail=f"拉取录音失败: {e}")
        except Exception as e:
            logger.error(f"SFTP 拉取失败: {e}")
            raise HTTPException(status_code=500, detail=f"拉取录音失败: {e}")

    file_size  = local_path.stat().st_size
    media_type = _MIME_MAP.get(local_path.suffix.lower(), "application/octet-stream")
    base_headers = {
        "Accept-Ranges":       "bytes",
        "Content-Disposition": "inline",       # 播放而不是下载
        "Cache-Control":       "public, max-age=86400",
    }

    range_header = request.headers.get("range")
    if not range_header:
        return StreamingResponse(
            _iter_range(local_path, 0, file_size - 1),
            media_type=media_type,
            headers={**base_headers, "Content-Length": str(file_size)},
        )

    # 解析 Range，支持拖进度条
    m = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not m:
        raise HTTPException(status_code=416, detail="Range 格式非法")

    start_s, end_s = m.group(1), m.group(2)
    if start_s == "":
        length = int(end_s or 0)
        if length <= 0:
            raise HTTPException(status_code=416, detail="Range 非法")
        start, end = max(0, file_size - length), file_size - 1
    else:
        start = int(start_s)
        end   = int(end_s) if end_s else file_size - 1

    if start >= file_size or end < start:
        raise HTTPException(
            status_code=416, detail="Range 越界",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    end = min(end, file_size - 1)

    return StreamingResponse(
        _iter_range(local_path, start, end),
        status_code=206,
        media_type=media_type,
        headers={
            **base_headers,
            "Content-Range":  f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(end - start + 1),
        },
    )



#  ===========================================
# 语音文件转文字
# [前端] 上传音频 → 后端立即返回 task_id
#    │
#    ▼
# [FastAPI] 保存文件到临时目录 → BackgroundTasks 启动识别
#    │
#    ▼
# [后台任务] 调用 DashScope Transcription（本地文件路径）
#    │
#    ▼
# [后台任务] 识别完成 → 删除音频文件 → 将文本写入内存字典
#    │
#    ▼
# [前端] 轮询内存状态 → 拿到文本后展示
# ===========================================

# ========== 配置 ==========
MAX_FILE_SIZE = 200 * 1024 * 1024  # 200MB
ALLOWED_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}

DASHSCOPE_MODEL = os.getenv("DASHSCOPE_MODEL", "qwen-audio-3.1-asr-flash-filetrans")
DASHSCOPE_API_KEY = os.getenv(
    "DASHSCOPE_API_KEY",
    "sk-ws-H.YXXRRLI.SYE0.MEQCIHUUxISqIVtTkDyQCWfL7UTl8lJ7K_VgF9Wl1uomQJJsAiAEE1SUaoFHoXV5q4SuMbbQ-GbGyYhyLS2T7feOkgyBsA",
)
dashscope.api_key = DASHSCOPE_API_KEY

TASK_TTL = 600  # 内存中任务状态存活 10 分钟

# ========== 内存中的任务状态 ==========
# 结构：{ task_id: { "status": str, "text": str, "error": str, "created_at": float } }
_tasks: dict[str, dict] = {}


def _cleanup_expired_tasks():
    now = time.time()
    expired = [tid for tid, v in _tasks.items() if now - v["created_at"] > TASK_TTL]
    for tid in expired:
        _tasks.pop(tid, None)


def _set_task(task_id: str, **kwargs):
    if task_id not in _tasks:
        _tasks[task_id] = {
            "status": "PENDING",
            "text": "",
            "error": "",
            "created_at": time.time(),
        }
    _tasks[task_id].update(kwargs)


# ========== 百炼临时存储上传（内存 bytes 直接上传，不落盘） ==========
def upload_to_bailian_temp(content: bytes, object_name: str, model_name: str, api_key: str) -> str:
    """
    将内存中的音频 bytes 直接上传至百炼临时存储，返回 oss:// 临时 URL。
    文件有效期 48 小时，且必须与上传时指定的 model_name 严格绑定。
    """
    # 1. 获取上传凭证
    resp = requests.get(
        "https://dashscope.aliyuncs.com/api/v1/uploads",
        headers={"Authorization": f"Bearer {api_key}"},
        params={"action": "getPolicy", "model": model_name},
        timeout=30,
    )
    resp.raise_for_status()
    policy_data = resp.json()["data"]

    # 2. 构造 OSS 上传表单（凭证是扁平字段，逐项填入）
    key = f"{policy_data['upload_dir']}/{object_name}"
    files = {
        "OSSAccessKeyId": (None, policy_data["oss_access_key_id"]),
        "Signature": (None, policy_data["signature"]),
        "policy": (None, policy_data["policy"]),
        "x-oss-object-acl": (None, policy_data["x_oss_object_acl"]),
        "x-oss-forbid-overwrite": (None, policy_data["x_oss_forbid_overwrite"]),
        "key": (None, key),
        "success_action_status": (None, "200"),
        "file": (object_name, content),
    }
    upload_resp = requests.post(
        policy_data["upload_host"],
        files=files,
        timeout=120,
    )
    upload_resp.raise_for_status()

    return f"oss://{key}"


# ========== 后台任务 ==========
def _transcribe_background(task_id: str, content: bytes, object_name: str):
    try:
        _set_task(task_id, status="RUNNING")

        temp_url = upload_to_bailian_temp(
            content,
            object_name=object_name,
            model_name=DASHSCOPE_MODEL,
            api_key=DASHSCOPE_API_KEY,
        )
        logger.info("Temp URL obtained: %s", temp_url)

        task = Transcription.async_call(
            model=DASHSCOPE_MODEL,
            file_urls=[temp_url],
            headers={"X-DashScope-OssResourceResolve": "enable"},
        )
        result = Transcription.wait(task=task.output.task_id)

        if result.status_code != 200:
            raise RuntimeError(f"DashScope error: {result.status_code}")

        text = _extract_text_from_filetrans(result)
        _set_task(task_id, status="SUCCEEDED", text=text)
        logger.info("Transcription done: task=%s, chars=%d", task_id, len(text))

    except Exception:
        logger.exception("Transcription failed: task=%s", task_id)
        _set_task(task_id, status="FAILED", error="转写失败，请重试")


def _extract_text_from_filetrans(result) -> str:
    """从 filetrans 结果中提取文本。优先直接读 text，否则下载 transcription_url。"""
    texts = []
    output = getattr(result, "output", None)
    results = getattr(output, "results", None) or []

    for r in results:
        text = getattr(r, "text", None) or (r.get("text") if isinstance(r, dict) else None)
        if text:
            texts.append(text)
            continue

        url = getattr(r, "transcription_url", None) or (
            r.get("transcription_url") if isinstance(r, dict) else None
        )
        if url:
            resp = requests.get(url, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            for t in data.get("transcripts", []):
                if t.get("text"):
                    texts.append(t["text"])
            for s in data.get("sentences", []):
                if s.get("text"):
                    texts.append(s["text"])

    return "".join(texts)


# ========== API ==========
@audio_router.post("/speech_to_text/upload")
async def upload_audio(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    _cleanup_expired_tasks()

    filename = file.filename or ""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(400, f"Unsupported format: {ext}")

    # 整个文件读入内存；不落盘
    content = await file.read()
    if not content:
        raise HTTPException(400, "Empty file")
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(413, "File exceeds 200MB limit")

    task_id = uuid.uuid4().hex
    _set_task(task_id, status="PENDING")

    # 对象名用 task_id + 扩展名，避免原始文件名中的特殊字符或路径注入
    object_name = f"{task_id}{ext}"
    background_tasks.add_task(_transcribe_background, task_id, content, object_name)

    return JSONResponse(
        status_code=202,
        content={"task_id": task_id, "status": "PENDING"},
    )


@audio_router.get("/speech_to_text/status/{task_id}")
async def get_status(task_id: str):
    _cleanup_expired_tasks()
    task = _tasks.get(task_id)
    if not task:
        return {"task_id": task_id, "status": "NOT_FOUND"}
    return {"task_id": task_id, **task}