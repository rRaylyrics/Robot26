#!/usr/bin/env python3
'''判定画面标注：把 CURRENT/INITIAL 角色与采集时刻直接印在像素上。

从 watcher.py（2026-09 拆分）平移，行为零变化：标注保持在画面内，不改宽高比；PIL/字体缺失时原样回退未标注像素（判定绝不为装饰失败）。本模块是
_labeled_img 的单源；watcher/core.py 在模块尾再导出它，保住 core._labeled_img（及包门 watcher._labeled_img）这条历史公开名——同一份函数对象。
'''

import base64
import io

from .core import img, log  # noqa: F401  img/log 仍是本模块的公开名

def _labeled_img(b64, label, *, current, time_label="", tone=None):
    """Overlay temporal role/time on the source pixels; preserve image dimensions.

    Keeping the tag inside the camera image binds it visually to that view. The
    previous implementation added a colored strip outside the frame, which left
    the role farther from the evidence and changed the image aspect ratio.

    标签颜色分档：绿 = CURRENT（现在）；琥珀 = PREVIOUS（上一判定帧，近史——
    颜色与红档「纯历史参考」、绿档「当下」都分开）；红 = INITIAL/HISTORY
    （首帧参考）。tone 覆盖 current 布尔给出的红/绿选择；目前唯一的非默认
    值就是 "previous"。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415

        source = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
        draw = ImageDraw.Draw(source, "RGBA")
        font_size = max(18, min(source.width, source.height) // 25)
        small_size = max(15, min(source.width, source.height) // 32)
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                                      font_size)
            small_font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", small_size)
        except OSError:
            font = ImageFont.load_default()
            small_font = font
        lines = [(label, font)]
        if time_label:
            lines.append((time_label, small_font))
        pad = max(7, source.width // 100)
        gap = max(3, source.height // 180)
        bounds = [draw.textbbox((0, 0), text, font=line_font)
                  for text, line_font in lines]
        box_w = max(bound[2] - bound[0] for bound in bounds) + 2 * pad
        heights = [bound[3] - bound[1] for bound in bounds]
        box_h = sum(heights) + gap * (len(lines) - 1) + 2 * pad
        if tone == "previous":
            color = (178, 118, 22, 220)  # 琥珀：上一判定帧（近史）
        else:
            color = (15, 110, 45, 220) if current else (170, 35, 35, 220)
        draw.rounded_rectangle((4, 4, 4 + box_w, 4 + box_h), radius=7,
                               fill=color, outline=(255, 255, 255, 235), width=2)
        y = 4 + pad
        for (text, line_font), line_h in zip(lines, heights):
            draw.text((4 + pad, y), text, fill=(255, 255, 255, 255), font=line_font,
                      stroke_width=1, stroke_fill=(0, 0, 0, 220))
            y += line_h + gap
        output = io.BytesIO()
        source.save(output, format="JPEG", quality=90)
        return img(base64.b64encode(output.getvalue()).decode())
    except Exception:
        return img(b64)
