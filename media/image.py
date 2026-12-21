"""Pixel operations on BGR numpy arrays: blur, cover old watermark, draw ours."""
import io
import os

from media.errors import MediaError

PAD = 0.15


def _pil():
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
        return Image, ImageDraw, ImageFont, ImageOps
    except ImportError as e:
        raise MediaError("Install 'pillow' to process images or watermarks.") from e


def _np():
    try:
        import numpy as np
        return np
    except ImportError as e:
        raise MediaError("Install 'numpy' to process image pixels.") from e


def _cv2():
    try:
        import cv2
        return cv2
    except ImportError as e:
        raise MediaError("Install 'opencv-python-headless' to blur or cover image regions.") from e


def load_bgr(path: str, max_side: int = 2560):
    Image, _, _, ImageOps = _pil()
    np = _np()
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((max_side, max_side))
        return np.array(im)[:, :, ::-1].copy()


def save(img, path: str) -> None:
    Image, *_ = _pil()
    Image.fromarray(img[:, :, ::-1]).save(path, quality=92)


def blur_boxes(img, boxes) -> None:
    """Pixelate then smooth (in place), so the content cannot be recovered."""
    cv2 = _cv2()
    H, W = img.shape[:2]
    for x, y, w, h in boxes:
        x0, y0 = max(0, int(x - w * PAD)), max(0, int(y - h * PAD))
        x1, y1 = min(W, int(x + w * (1 + PAD))), min(H, int(y + h * (1 + PAD)))
        if x1 <= x0 or y1 <= y0:
            continue
        roi = img[y0:y1, x0:x1]
        tiny = cv2.resize(roi, (min(8, x1 - x0), min(8, y1 - y0)), interpolation=cv2.INTER_AREA)
        big = cv2.resize(tiny, (x1 - x0, y1 - y0), interpolation=cv2.INTER_LINEAR)
        img[y0:y1, x0:x1] = cv2.GaussianBlur(big, (0, 0), max(2, min(x1 - x0, y1 - y0) / 20))


def region_px(region, W, H):
    """Percent region -> pixels, kept 1px inside the frame ."""
    x, y, w, h = region
    x0 = min(max(1, W * x // 100), W - 4)
    y0 = min(max(1, H * y // 100), H - 4)
    return x0, y0, max(2, min(W * w // 100, W - x0 - 1)), max(2, min(H * h // 100, H - y0 - 1))


def crop_rect(region, W, H):
    """(x, y, w, h) that remains after cutting off the strip holding the region."""
    x, y, w, h = region
    if y + h >= 100:
        rect = (0, 0, W, H * y // 100)
    elif y == 0:
        rect = (0, H * h // 100, W, H - H * h // 100)
    elif x + w >= 100:
        rect = (0, 0, W * x // 100, H)
    elif x == 0:
        rect = (W * w // 100, 0, W - W * w // 100, H)
    else:
        raise MediaError("Crop mode needs a region touching an edge.")
    rx, ry, rw, rh = rect
    if rw < W * 0.5 or rh < H * 0.5:
        raise MediaError("Crop would remove more than half of the media.")
    return rx, ry, rw - rw % 2, rh - rh % 2


def cover(img, fx):
    mode, H, W = fx["cover_mode"], *img.shape[:2]
    if mode == "off":
        return img
    if mode == "crop":
        x, y, w, h = crop_rect(fx["cover_region"], W, H)
        return img[y:y + h, x:x + w].copy()
    cv2 = _cv2()
    x, y, w, h = region_px(fx["cover_region"], W, H)
    if mode == "inpaint":
        np = _np()
        mask = np.zeros((H, W), np.uint8)
        mask[y:y + h, x:x + w] = 255
        return cv2.inpaint(img, mask, 5, cv2.INPAINT_TELEA)
    img[y:y + h, x:x + w] = cv2.GaussianBlur(img[y:y + h, x:x + w], (0, 0), max(3, h / 4))
    return img


def _font(size: int):
    _, _, ImageFont, _ = _pil()
    for name in (os.getenv("WM_FONT"), "DejaVuSans-Bold.ttf"):
        if name:
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                pass
    return ImageFont.load_default(size)


def watermark_layer(W: int, H: int, fx: dict, logo: bytes = None):
    """(RGBA image, x, y) for the bottom-right corner, always fully inside the frame; None if off."""
    if not (fx["wm_on"] and ((logo and fx["wm_image"]) or fx["wm_text"])):
        return None
    Image, ImageDraw, _, _ = _pil()
    parts = []
    if logo and fx["wm_image"]:
        parts.append(Image.open(io.BytesIO(logo)).convert("RGBA"))
    if fx["wm_text"]:
        font = _font(160)
        draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        # thin contrasting edge keeps solid text readable on a same-coloured background
        rgb = tuple(int(fx["wm_color"][i:i + 2], 16) for i in (1, 3, 5))
        edge = "#000000" if sum(rgb) > 380 else "#FFFFFF"
        l, t, r, b = draw.multiline_textbbox((0, 0), fx["wm_text"], font=font, align="right", stroke_width=6)
        text = Image.new("RGBA", (int(r - l) + 4, int(b - t) + 4))
        ImageDraw.Draw(text).multiline_text((2 - l, 2 - t), fx["wm_text"], font=font, fill=fx["wm_color"], align="right",
                                  stroke_width=6, stroke_fill=edge)
        if parts:  # logo sits above the text, half as wide
            logo_im = parts[0]
            lw = max(1, text.width // 2)
            parts[0] = logo_im.resize((lw, max(1, logo_im.height * lw // logo_im.width)))
        parts.append(text)
    if not parts:
        return None
    cw, ch = max(p.width for p in parts), sum(p.height for p in parts)
    layer = Image.new("RGBA", (cw, ch))
    top = 0
    for p in parts:
        layer.paste(p, (cw - p.width, top))
        top += p.height
    margin = max(2, round(min(W, H) * 0.02))
    scale = min(W * fx["wm_size"] / 100 / cw, (W - 2 * margin) / cw, (H - 2 * margin) * 0.35 / ch)
    layer = layer.resize((max(1, int(cw * scale)), max(1, int(ch * scale))), Image.LANCZOS)
    alpha = layer.getchannel("A").point(lambda a: a * fx["wm_opacity"] // 100)
    layer.putalpha(alpha)
    return layer, max(0, W - margin - layer.width), max(0, H - margin - layer.height)


def stamp(img, mark) -> None:
    if not mark:
        return
    np = _np()
    layer, x, y = mark
    rgba = np.asarray(layer)
    alpha = rgba[:, :, 3:] / 255.0
    roi = img[y:y + layer.height, x:x + layer.width]
    roi[:] = (rgba[:, :, 2::-1] * alpha + roi * (1 - alpha)).astype(np.uint8)
