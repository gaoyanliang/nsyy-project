"""患者签名占位实现：手写体 PNG（非 CA 法律效力，仅作留痕，后续替换）。

移植自 gylmodules/temp/signature.py，改良点：
- 字体路径外置 GYL_REHAB_SIGN_FONT（环境变量/配置），不硬编码到项目路径；
- Pillow 可选依赖延迟导入，未安装时抛明确错误；
- 返回 base64 data URL（可直接入 sign_img，避免签名图片文件膨胀）；
- 无模块级可变状态，多 worker 安全。
"""

from __future__ import annotations

import base64
import io
import os
import random
from typing import Any


def _font_candidates() -> list[str]:
    candidates = [os.getenv("GYL_REHAB_SIGN_FONT", "").strip()]
    # 常见中文字体兜底（macOS / Linux），按环境选择
    candidates.extend([
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ])
    return [c for c in candidates if c]


def generate_patient_signature(name: str) -> str:
    """根据姓名生成手写体签名 PNG，返回 ``data:image/png;base64,...``。

    失败抛 RuntimeError（含原因），不静默返回空图——Caller 由路由层转 code=50000。
    """
    name = str(name or "").strip()
    if not name:
        raise RuntimeError("患者姓名为空，无法生成签名图片")
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
    except ImportError as exc:
        raise RuntimeError("患者签名依赖 Pillow 未安装") from exc

    font_path = next((p for p in _font_candidates() if os.path.exists(p)), "")
    if not font_path:
        raise RuntimeError("未找到可用中文字体，请配置 GYL_REHAB_SIGN_FONT")

    canvas_w, canvas_h = 600, 300
    max_w, max_h = canvas_w * 0.75, canvas_h * 0.75
    font_size = 250
    font: Any = None
    while font_size > 10:
        try:
            font = ImageFont.truetype(font_path, font_size)
        except OSError as exc:
            raise RuntimeError("签名字体加载失败") from exc
        bbox = font.getbbox(name)
        if (bbox[2] - bbox[0]) <= max_w and (bbox[3] - bbox[1]) <= max_h:
            break
        font_size -= 5

    bbox = font.getbbox(name)
    pad = 60
    layer = Image.new("RGBA", ((bbox[2] - bbox[0]) + pad * 2, (bbox[3] - bbox[1]) + pad * 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.text((pad - bbox[0], pad - bbox[1]), name, font=font, fill=(0, 0, 0, 255))
    angle = random.uniform(-8, -3)
    layer = layer.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=(0, 0, 0, 0))
    blurred = layer.filter(ImageFilter.GaussianBlur(radius=1))
    layer = Image.blend(layer, blurred, alpha=0.3)
    real = layer.getbbox()
    if real:
        layer = layer.crop(real)

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    canvas.paste(layer, ((canvas_w - layer.width) // 2, (canvas_h - layer.height) // 2), layer)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
