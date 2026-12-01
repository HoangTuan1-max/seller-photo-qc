"""Tạo bản JPEG riêng và kiểm lại theo kế hoạch 3.3, không gọi Rekognition."""

import math
from io import BytesIO

import numpy as np
from PIL import Image

import checks
from ocr_rules import to_pixels

RESAMPLE = Image.Resampling.LANCZOS
GEOMETRY_CODES = {"R01", "R03", "R04", "R08", "R12", "R13"}
LEVEL = {"INFO": 0, "WARN": 1, "FAIL": 2}


def requested_rules(original):
    return {f["rule"] for f in original["findings"]} & {"R04", "R08", "R12"}


def crop_box(size, product, units, minimum):
    """Khung đúng tỉ lệ, đủ pixel gốc và giữ sản phẩm cùng lề 8% mỗi bên."""
    if product is None:
        return None
    w, h = size
    x1, y1, x2, y2 = product
    margin_x = (x2 - x1) * 0.08
    margin_y = (y2 - y1) * 0.08
    left, top = math.floor((x1 - margin_x) * w), math.floor((y1 - margin_y) * h)
    right, bottom = math.ceil((x2 + margin_x) * w), math.ceil((y2 + margin_y) * h)
    if left < 0 or top < 0 or right > w or bottom > h:
        return None
    u, v = units
    scale = math.ceil(max((right - left) / u, (bottom - top) / v, minimum / min(units)))
    cw, ch = scale * u, scale * v
    if cw > w or ch > h or (cw, ch) == size:
        return None
    x = min(max((left + right - cw) // 2, 0), w - cw)
    y = min(max((top + bottom - ch) // 2, 0), h - ch)
    return x, y, x + cw, y + ch


def map_text(detections, source_size, box):
    """Đổi và cắt hộp OCR theo crop, giữ những hộp chỉ bị cắt một phần."""
    left, top, right, bottom = box
    w, h = right - left, bottom - top
    mapped = []
    for entry in detections:
        rect = (entry.get("Geometry") or {}).get("BoundingBox")
        if not rect or entry.get("Type") != "LINE":
            continue
        x1, y1, x2, y2 = to_pixels(rect, *source_size)
        x1, y1, x2, y2 = max(x1, left), max(y1, top), min(x2, right), min(y2, bottom)
        if x2 > x1 and y2 > y1:
            mapped.append({**entry, "Geometry": {"BoundingBox": {
                "Left": (x1 - left) / w, "Top": (y1 - top) / h,
                "Width": (x2 - x1) / w, "Height": (y2 - y1) / h,
            }}})
    return mapped


def crop_edges_clear(image, box, settings):
    """Chỉ cắt qua nền. Mặt hộp sáng có thể lọt khỏi khung sản phẩm do R08 đo."""
    small = checks.analysis_image(image, settings["cropCheckEdge"])
    pixels = np.asarray(small, dtype=np.float32)
    model = checks.background_model(pixels, settings)
    different = np.linalg.norm(pixels - model, axis=-1) >= settings["cropColorDistance"]
    w, h = small.size
    left, top, right, bottom = box
    x1 = min(w - 1, left * w // image.width)
    y1 = min(h - 1, top * h // image.height)
    x2 = max(x1 + 1, math.ceil(right * w / image.width))
    y2 = max(y1 + 1, math.ceil(bottom * h / image.height))
    cuts = []
    if left > 0:
        cuts.append(different[y1:y2, x1])
    if right < image.width:
        cuts.append(different[y1:y2, x2 - 1])
    if top > 0:
        cuts.append(different[y1, x1:x2])
    if bottom < image.height:
        cuts.append(different[y2 - 1, x1:x2])
    return all(edge.mean() < settings["cropOccupiedShare"] for edge in cuts)


def pad_image(image, units, limit, color):
    w, h = image.size
    u, v = units
    scale = math.ceil(max(w / u, h / v))
    out_scale = min(scale, limit // max(units))
    size = out_scale * u, out_scale * v
    resize = out_scale / scale
    content = (max(1, round(w * resize)), max(1, round(h * resize)))
    offset = ((size[0] - content[0]) // 2, (size[1] - content[1]) // 2)
    result = Image.new("RGB", size, color)
    result.paste(image if image.size == content else image.resize(content, RESAMPLE), offset)
    return result, content


def encode_jpeg(image):
    image.info.clear()
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def check_without_crop(original, size, content, is_cover, target_ratio, rules):
    metrics = original["metrics"]
    w, h = size
    findings = [f for f in original["findings"] if f["rule"] not in GEOMETRY_CODES]
    findings.extend(checks.dimension_findings(size, is_cover, target_ratio, rules))
    # Đệm thêm pixel nền không làm ảnh gốc có độ phân giải cao hơn.
    if not any(f["rule"] == "R03" for f in findings):
        findings.extend(f for f in original["findings"] if f["rule"] == "R03")
    fill, long_side = metrics["fill"], metrics["longSide"]
    if content == size:
        findings.extend(f for f in original["findings"] if f["rule"] == "R08")
    elif metrics["productBox"] is not None:
        x1, y1, x2, y2 = metrics["productBox"]
        pw, ph = (x2 - x1) * content[0], (y2 - y1) * content[1]
        fill, long_side = pw * ph / (w * h), max(pw, ph) / max(w, h)
    if content != size:
        findings.extend(checks.fill_findings(fill, long_side, is_cover, metrics["background"], rules))
    return {"findings": findings, "metrics": {"width": w, "height": h, "fill": fill}}


def severity(findings):
    levels = {}
    for finding in findings:
        code = finding["rule"]
        levels[code] = max(levels.get(code, -1), LEVEL[finding["level"]])
    return levels


def make_fix(image, original, *, is_cover, target_ratio, text, labels, max_edge):
    rules = checks.load_rules()
    requested = requested_rules(original)
    original_levels = severity(original["findings"])
    units = (1, 1) if is_cover or target_ratio == "1:1" else (3, 4)
    metrics = original["metrics"]
    candidates = []
    minimum = rules["rules"]["R03"]["minShortSide"]

    if requested & {"R04", "R08"}:
        box = crop_box(image.size, metrics["productBox"], units, minimum)
        if box and crop_edges_clear(image, box, rules["analysis"]):
            crop = image.crop(box)
            scale = min(crop.width // units[0], max_edge // max(units))
            output_size = (scale * units[0], scale * units[1])
            if min(output_size) >= minimum:
                if crop.size != output_size:
                    crop = crop.resize(output_size, RESAMPLE)
                jpeg = encode_jpeg(crop)
                with Image.open(BytesIO(jpeg)) as decoded:
                    result = checks.run_checks(
                        decoded, original_size=output_size, is_cover=is_cover, target_ratio=target_ratio,
                        text_detections=map_text(text, image.size, box), moderation_labels=labels, rules=rules,
                    )
                candidates.append(("CROP", jpeg, result))

    if "R04" in requested:
        padded, content = pad_image(image, units, max_edge, tuple(metrics["backgroundColor"] or (255, 255, 255)))
        result = check_without_crop(original, padded.size, content, is_cover, target_ratio, rules)
        candidates.append(("PAD", encode_jpeg(padded), result))
    elif "R12" in requested:
        clean = image.copy()
        clean.thumbnail((max_edge, max_edge), RESAMPLE)
        result = check_without_crop(original, clean.size, clean.size, is_cover, target_ratio, rules)
        candidates.append(("CLEAN", encode_jpeg(clean), result))

    best = None
    for method, jpeg, result in candidates:
        levels = severity(result["findings"])
        measured = result["metrics"]
        solved = {rule for rule in requested if rule not in levels}
        if measured["fill"] is None:
            solved.discard("R08")
        if not solved:
            continue
        regressions = sum(level > original_levels.get(code, -1) for code, level in levels.items())
        score = (regressions, sum(level > 0 for level in levels.values()), -len(solved), method != "CROP")
        state = "PARTIAL" if score[0] or score[1] or solved != requested else "FIXED"
        summary = {"state": state, "method": method, "findings": result["findings"],
                   "metrics": {key: measured[key] for key in ("width", "height", "fill")}}
        if method == "CROP":
            summary["cropFrame"] = list(box)
        if best is None or score < best[0]:
            best = score, jpeg, summary
    return None if best is None else (best[1], best[2])
