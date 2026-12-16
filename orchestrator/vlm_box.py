"""VLM 送帧的人脸框绘制（只改送 VLM 的帧副本）。

输入是服务端实际收到的那份 JPEG 字节和 face 服务返回的框（`src_w×src_h`
坐标系），输出是画了框的**新 JPEG 字节**。任何异常/缺依赖/坐标未知都
返回原始字节 —— 画不了框不能影响 VLM 送帧本身。
"""
from __future__ import annotations

import io
import logging
from typing import Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


def draw_face_box(jpeg: bytes, box: Optional[Sequence[float]],
                  src_wh: Optional[Tuple[float, float]]) -> bytes:
    """在 `jpeg` 副本上按 `box=[l,t,r,b]` 画红色矩形框，返回新字节。"""
    if not jpeg or not box or len(box) != 4 or not src_wh:
        return jpeg
    try:
        sw, sh = float(src_wh[0]), float(src_wh[1])
    except (TypeError, ValueError, IndexError):
        return jpeg
    if sw <= 0 or sh <= 0:
        return jpeg
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        logger.debug("缺 Pillow，跳过 VLM 人脸框绘制")
        return jpeg
    try:
        with Image.open(io.BytesIO(jpeg)) as im:
            img = im.convert("RGB")
        w, h = img.size
        sx, sy = w / sw, h / sh
        l, t, r, b = (int(round(float(box[0]) * sx)),
                      int(round(float(box[1]) * sy)),
                      int(round(float(box[2]) * sx)),
                      int(round(float(box[3]) * sy)))
        if r < l:
            l, r = r, l
        if b < t:
            t, b = b, t
        l = max(0, min(w - 1, l))
        r = max(0, min(w - 1, r))
        t = max(0, min(h - 1, t))
        b = max(0, min(h - 1, b))
        ImageDraw.Draw(img).rectangle([l, t, r, b], outline=(255, 0, 0),
                                      width=3)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue()
    except Exception:  # noqa: BLE001 —— 画不了就发原图
        logger.debug("VLM 人脸框绘制失败，返回原始帧", exc_info=True)
        return jpeg
