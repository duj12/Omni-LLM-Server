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
        img = _draw_box(img, box, src_wh)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue()
    except Exception:  # noqa: BLE001 —— 画不了就发原图
        logger.debug("VLM 人脸框绘制失败，返回原始帧", exc_info=True)
        return jpeg


def draw_state_frame(jpeg: bytes, box: Optional[Sequence[float]],
                     src_wh: Optional[Tuple[float, float]]) -> bytes:
    """state 分支送帧：先画 3×3 九宫格参考线（必画），再叠人脸框（可选）。

    网格不受 ``ORCH_VLM_BOX_DRAW`` 门控 —— POSITION 题面依赖它。框画在
    网格之上。任何失败兜底返回原始字节，不影响送帧。
    """
    if not jpeg:
        return jpeg
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        logger.debug("缺 Pillow，跳过 VLM 九宫格绘制")
        return jpeg
    try:
        with Image.open(io.BytesIO(jpeg)) as im:
            img = im.convert("RGBA")
        w, h = img.size
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        for fx in (1 / 3, 2 / 3):
            x = int(round(w * fx))
            od.line([(x, 0), (x, h)], fill=(0, 0, 0, 100), width=2)
        for fy in (1 / 3, 2 / 3):
            y = int(round(h * fy))
            od.line([(0, y), (w, y)], fill=(0, 0, 0, 100), width=2)
        img = Image.alpha_composite(img, overlay).convert("RGB")
        if box and len(box) == 4 and src_wh:
            try:
                sw, sh = float(src_wh[0]), float(src_wh[1])
                if sw > 0 and sh > 0:
                    img = _draw_box(img, box, (sw, sh))
            except (TypeError, ValueError, IndexError):
                pass
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue()
    except Exception:  # noqa: BLE001 —— 画不了就发原图
        logger.debug("VLM 九宫格绘制失败，返回原始帧", exc_info=True)
        return jpeg


def _draw_box(img, box: Sequence[float], src_wh: Tuple[float, float]):
    """在 PIL 图像上按 `box=[l,t,r,b]`（`src_wh` 坐标系）画红色矩形框。"""
    from PIL import ImageDraw
    w, h = img.size
    sw, sh = float(src_wh[0]), float(src_wh[1])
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
    return img
