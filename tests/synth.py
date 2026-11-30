"""Ảnh tổng hợp cho pytest, dựng giống các ca trong ra-soat/test_v13.py, test_v17.py, test_v19.py."""

import os

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import checks

FONT = "C:/Windows/Fonts/arialbd.ttf"
needs_font = pytest.mark.skipif(not os.path.exists(FONT), reason="cần font Arial Bold để vẽ chữ")

W = H = 1200
BROWN, LINE = (150, 105, 70), (130, 90, 60)
P = (330, 260, 870, 900)             # hộp nâu 24% ảnh


def blank(color="white", size=(W, H)):
    return Image.new("RGB", size, color)


def box_product(im, rect, fill=BROWN, line=LINE):
    d = ImageDraw.Draw(im)
    d.rectangle(rect, fill=fill)
    for y in range(rect[1] + 20, rect[3], 40):
        d.line((rect[0] + 10, y, rect[2] - 10, y), fill=line, width=3)


def font(size):
    return ImageFont.truetype(FONT, size)


def text(im, xy, s, size, fill):
    """Vẽ chữ, trả dòng chữ dạng TextDetections của Rekognition (hộp theo tỉ lệ 0..1)."""
    d = ImageDraw.Draw(im)
    d.text(xy, s, font=font(size), fill=fill)
    x1, y1, x2, y2 = d.textbbox(xy, s, font=font(size))
    return line(s, (x1, y1, x2, y2), im.size)


def line(s, px_box, size, confidence=99.0):
    w, h = size
    x1, y1, x2, y2 = px_box
    return {"Type": "LINE", "DetectedText": s, "Confidence": confidence,
            "Geometry": {"BoundingBox": {"Left": x1 / w, "Top": y1 / h,
                                         "Width": (x2 - x1) / w, "Height": (y2 - y1) / h}}}


def noisy(im, rng, sd=2.0):
    a = np.asarray(im, np.float32) + rng.normal(0, sd, (im.height, im.width, 3))
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def lit_bg(kind, w=W, h=H):
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    if kind == "phang":
        v = np.full((h, w), 248.0)
    elif kind == "lech_250_200":
        v = 250 - 50 * (x / w + y / h) / 2
    elif kind == "lech_240_185":
        v = 240 - 55 * (x / w + y / h) / 2
    else:                                            # tối góc
        r = np.hypot(x - w / 2, y - h / 2) / np.hypot(w / 2, h / 2)
        v = 245 - 45 * r ** 2
    return Image.fromarray(np.repeat(np.clip(v, 0, 255)[..., None], 3, 2).astype(np.uint8))


def motion(im, length):
    a = np.asarray(im, np.float32)
    k = np.ones(length) / length
    out = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 1, a)
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


def blur(im, radius):
    return im.filter(ImageFilter.GaussianBlur(radius))


def run(im, lines=(), cover=True, ratio="1:1", **kw):
    """Chạy checks.run_checks như check_image: ảnh đã xoay đúng chiều, kích thước gốc = ảnh."""
    return checks.run_checks(im, original_size=im.size, is_cover=cover, target_ratio=ratio,
                             text_detections=list(lines), **kw)


def levels(result, rule):
    return [f["level"] for f in result["findings"] if f["rule"] == rule]
