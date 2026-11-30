"""Đo một ảnh theo bộ quy tắc Shopee v1 (kế hoạch bản 1.10, mục 3.2 và 5.5).

Thuật toán chép từ các bản thử đã rà soát, không tự nghĩ lại:
- nền từng cạnh (R07), dải màu chèn, khung sản phẩm theo vùng liền nhau, ô chữ chèn:
  ra-soat/test_v13.py; "màu phẳng" chỉ tính ngoài hộp chữ: ra-soat/test_v19.py
- mặt nền bậc 2, vòng quanh hộp chữ, độ nét theo hướng (R05), dHash 256 bit (R11):
  ra-soat/test_v17.py
- R06 chỉ kiểm tối, không phóng to ảnh nhỏ: ra-soat/test_v18.py
R09 nằm ở ocr_rules.py, R10 ở moderation.py, kiểm tra cả lô (R08 lô, R11) ở batch_rules.py.

Hàm chính: run_checks().
"""

import json
import math
import os
import time
from collections import deque

import numpy as np
from PIL import Image

import moderation
import ocr_rules

RULES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules_shopee.json")
RATIOS = {"1:1": 1.0, "3:4": 0.75}
_RULES_CACHE = {}


def load_rules(path=RULES_PATH):
    if path not in _RULES_CACHE:
        with open(path, encoding="utf-8") as f:
            _RULES_CACHE[path] = json.load(f)
    return _RULES_CACHE[path]


def finding(rules, code, level, key, **values):
    """message: lỗi là gì; advice: cách sửa (cùng khóa, cùng tham số trong rules_shopee.json)."""
    rule = rules["rules"][code]
    item = {"rule": code, "level": level,
            "message": rule["messages"][key].format(**values),
            "source": rule["source"]}
    advice = rule.get("advice", {}).get(key)
    if advice:
        item["advice"] = advice.format(**values)
    return item


# ---------------------------------------------------------------- bản phân tích
def analysis_image(image, max_edge):
    """Thu về cạnh dài max_edge; ảnh nhỏ hơn giữ nguyên (phóng to làm R05 báo mờ nhầm)."""
    image = image.convert("RGB")
    scale = max_edge / max(image.size)
    if scale < 1:
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.Resampling.BILINEAR)
    return image


def _dist(a, color):
    return np.linalg.norm(a - color, axis=-1)


def _area(box):
    return (box[2] - box[0] + 1) * (box[3] - box[1] + 1)


def _inter(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0]) + 1
    h = min(a[3], b[3]) - max(a[1], b[1]) + 1
    return max(0, w) * max(0, h)


# ---------------------------------------------------------------- R07: nền xét từng cạnh
def background(a, p):
    """Trả (màu nền, các cạnh đồng đều nhưng khác màu nền). Nền rối: (None, [])."""
    h, w, _ = a.shape
    k = max(1, round(min(h, w) * p["edgeFrac"]))
    strips = {"top": a[:k], "bottom": a[h - k:], "left": a[:, :k], "right": a[:, w - k:]}
    uniform = {}
    for side, px in strips.items():
        px = px.reshape(-1, 3)
        med = np.median(px, axis=0)
        if (_dist(px, med) < p["near"]).mean() >= p["edgeShare"]:
            uniform[side] = med
    best = []
    for med in uniform.values():
        group = [s for s, m2 in uniform.items() if np.linalg.norm(med - m2) < p["near"]]
        if len(group) > len(best):
            best = group
    if len(best) < 2:
        return None, []
    color = np.median(np.stack([uniform[s] for s in best]), axis=0)
    return color, [s for s in uniform if s not in best]


def band(a, side, p):
    """Dải màu chèn ở một cạnh: quét từ cạnh vào trong. Dày quá bandMax là sản phẩm chạm mép."""
    h, w, _ = a.shape
    vertical = side in ("top", "bottom")
    n = h if vertical else w
    order = range(n - 1, -1, -1) if side in ("bottom", "right") else range(n)
    edge = {"top": a[:3], "bottom": a[h - 3:], "left": a[:, :3], "right": a[:, w - 3:]}[side]
    color = np.median(edge.reshape(-1, 3), axis=0)
    t = 0
    for i in order:
        line = a[i] if vertical else a[:, i]
        if (_dist(line, color) < p["near"]).mean() >= p["bandRow"]:
            t += 1
        else:
            break
    if t > p["bandMax"] * n:
        return None
    t += 3  # nới 3 px cho viền nhòe khi thu nhỏ
    return {"top": (0, 0, w - 1, t - 1), "bottom": (0, h - t, w - 1, h - 1),
            "left": (0, 0, t - 1, h - 1), "right": (w - t, 0, w - 1, h - 1)}[side]


# ---------------------------------------------------------------- R08: khung sản phẩm
def background_model(a, p):
    """Mặt nền bậc 2 theo x, y cho từng kênh, khớp từ điểm ở dải viền gần màu chủ đạo.

    Ảnh tự chụp gần như luôn sáng lệch hoặc tối góc; một màu nền cho R08 70–82% thay vì 24%.
    """
    h, w, _ = a.shape
    k = max(1, round(min(h, w) * p["edgeFrac"]))
    ring = np.zeros((h, w), bool)
    ring[:k] = ring[-k:] = True
    ring[:, :k] = ring[:, -k:] = True
    yy, xx = np.nonzero(ring)
    px = a[yy, xx]
    keep = _dist(px, np.median(px, axis=0)) < p["modelOutlier"]  # bỏ sản phẩm chạm viền, dải màu
    if keep.sum() < 6:
        return np.broadcast_to(np.median(px, axis=0), a.shape)
    x, y = xx[keep] / w, yy[keep] / h
    terms = np.stack([np.ones_like(x), x, y, x * x, y * y, x * y], 1)
    coef, *_ = np.linalg.lstsq(terms, px[keep], rcond=None)
    gx = (np.arange(w) / w)[None, :]
    gy = (np.arange(h) / h)[:, None]
    model = np.empty((h, w, 3), np.float32)
    for c in range(3):
        c0, c1, c2, c3, c4, c5 = coef[:, c]
        model[..., c] = c0 + c1 * gx + c2 * gy + c3 * gx * gx + c4 * gy * gy + c5 * gx * gy
    return model


def label_grid(grid):
    """Gán nhãn vùng liền nhau theo 8 hướng bằng BFS thuần Python (không cần scipy)."""
    gh, gw = grid.shape
    cells = grid.tolist()
    lab = [[0] * gw for _ in range(gh)]
    count = 0
    for y0 in range(gh):
        for x0 in range(gw):
            if not cells[y0][x0] or lab[y0][x0]:
                continue
            count += 1
            lab[y0][x0] = count
            queue = deque([(y0, x0)])
            while queue:
                y, x = queue.popleft()
                for ny in (y - 1, y, y + 1):
                    if ny < 0 or ny >= gh:
                        continue
                    crow, lrow = cells[ny], lab[ny]
                    for nx in (x - 1, x, x + 1):
                        if 0 <= nx < gw and crow[nx] and not lrow[nx]:
                            lrow[nx] = count
                            queue.append((ny, nx))
    return np.array(lab, np.int32), count


def product_box(a, model, bands, text_boxes, p):
    """Khung bao các vùng khác mặt nền, sau khi bỏ dải màu chèn và ô chữ chèn tách rời.

    Một vùng phụ có tâm hộp chữ là ô chữ chèn khi hộp chữ phủ >= textCover khung bao của vùng,
    hoặc vùng có màu phẳng như hình vẽ (tính trên phần ngoài hộp chữ, bản 1.9).
    Trả (khung sản phẩm hoặc None, danh sách khung ô chữ chèn).
    """
    fg = _dist(a, model) > p["near"]
    for x1, y1, x2, y2 in bands:
        fg[y1:y2 + 1, x1:x2 + 1] = False
    h, w = fg.shape
    pad_px = p["textPad"]
    text_mask = np.zeros((h, w), bool)
    for x1, y1, x2, y2 in text_boxes:
        text_mask[max(0, int(y1) - pad_px):int(y2) + pad_px + 1,
                  max(0, int(x1) - pad_px):int(x2) + pad_px + 1] = True

    cell = p["cell"]
    gh, gw = -(-h // cell), -(-w // cell)
    padded = np.zeros((gh * cell, gw * cell), bool)
    padded[:h, :w] = fg
    lab, _ = label_grid(padded.reshape(gh, cell, gw, cell).any(axis=(1, 3)))
    full = np.repeat(np.repeat(lab, cell, axis=0), cell, axis=1)[:h, :w]
    full = np.where(fg, full, 0)
    areas = np.bincount(full.ravel())

    comps = []
    for i in np.nonzero(areas >= p["noise"] * h * w)[0]:
        if i == 0:
            continue
        mask = full == i
        yy, xx = np.nonzero(mask)
        comps.append({"area": int(areas[i]), "mask": mask,
                      "box": (int(xx.min()), int(yy.min()), int(xx.max()), int(yy.max()))})
    if not comps:
        return None, []

    largest = max(comps, key=lambda c: c["area"])
    overlays, keep = [], []
    for comp in comps:
        is_overlay = False
        if comp is not largest and any(ocr_rules.center_in(comp["box"], t) for t in text_boxes):
            cover = sum(_inter(comp["box"], t) for t in text_boxes) / _area(comp["box"])
            if cover >= p["textCover"]:
                is_overlay = True
            else:
                # Viền chữ khử răng cưa làm ô bớt phẳng, nên bỏ phần trong hộp chữ khi xét.
                outside = comp["mask"] & ~text_mask
                px = a[outside] if outside.sum() >= 50 else a[comp["mask"]]
                flat = float((_dist(px, np.median(px, axis=0)) < p["flatDist"]).mean())
                is_overlay = flat >= p["flatShare"]
        (overlays if is_overlay else keep).append(comp["box"])
    xs0, ys0, xs1, ys1 = zip(*keep)
    return (min(xs0), min(ys0), max(xs1), max(ys1)), overlays


def ring_background(a, model, text_box, p):
    """Tỉ lệ điểm gần mặt nền trong vòng ringRadius px quanh hộp chữ."""
    h, w, _ = a.shape
    r = p["ringRadius"]
    x1, y1, x2, y2 = [int(v) for v in text_box]
    x1, x2 = min(max(x1, 0), w - 1), min(max(x2, 0), w - 1)
    y1, y2 = min(max(y1, 0), h - 1), min(max(y2, 0), h - 1)
    X1, Y1, X2, Y2 = max(0, x1 - r), max(0, y1 - r), min(w - 1, x2 + r), min(h - 1, y2 + r)
    ring = np.ones((Y2 - Y1 + 1, X2 - X1 + 1), bool)
    ring[y1 - Y1:y2 - Y1 + 1, x1 - X1:x2 - X1 + 1] = False
    near = _dist(a[Y1:Y2 + 1, X1:X2 + 1], model[Y1:Y2 + 1, X1:X2 + 1]) < p["near"]
    values = near[ring]
    return float(values.mean()) if values.size else 0.0


# ---------------------------------------------------------------- R05, R06, R11
def sharpness(gray, box, text_boxes, p):
    """|Laplacian| / độ dốc tại 2% điểm có độ dốc lớn nhất, tách hướng ngang và dọc,
    lấy hướng kém nét hơn. Đo trong khung sản phẩm (cả ảnh nếu không có), bỏ hộp chữ
    vì chữ chèn bằng phần mềm luôn nét dù ảnh mờ.

    Nếu ngoài hộp chữ chỉ còn cạnh yếu (độ dốc trung bình dưới sharpMinEdge, ví dụ áo trắng
    trên nền trắng chỉ có nếp vải và bóng mềm) thì cạnh đó không cho biết ảnh có mờ hay không;
    khi đó đo cả hộp chữ, vì chữ in trên sản phẩm cũng mờ theo khi ảnh mờ thật."""
    x0 = y0 = 0
    if box is not None:
        x0, y0, x1, y1 = box
        gray = gray[y0:y1 + 1, x0:x1 + 1]
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return None
    mask = np.ones(gray.shape, bool)
    pad_px = p["textPad"]
    for tx1, ty1, tx2, ty2 in text_boxes:
        mask[max(0, int(ty1) - y0 - pad_px):max(0, int(ty2) - y0 + pad_px + 1),
             max(0, int(tx1) - x0 - pad_px):max(0, int(tx2) - x0 + pad_px + 1)] = False
    g = gray
    lapx = g[1:-1, :-2] + g[1:-1, 2:] - 2 * g[1:-1, 1:-1]
    lapy = g[:-2, 1:-1] + g[2:, 1:-1] - 2 * g[1:-1, 1:-1]
    gx = np.abs(g[1:-1, 2:] - g[1:-1, :-2]) / 2
    gy = np.abs(g[2:, 1:-1] - g[:-2, 1:-1]) / 2
    def ratio(lap, grad, m):
        """(độ nét, độ dốc trung bình) tại các điểm dốc nhất trong vùng m."""
        lv, gv = lap[m], grad[m]
        if gv.size == 0:
            return None
        k = min(gv.size, max(p["sharpMinPoints"], int(gv.size * p["sharpTopShare"])))
        idx = np.argpartition(gv, -k)[-k:]
        edge = float(gv[idx].mean())
        return float(np.abs(lv[idx]).mean() / (edge + 1e-6)), edge

    def measure(m):
        rx, ry = ratio(lapx, gx, m), ratio(lapy, gy, m)
        if rx is None or ry is None:
            return None
        return min(rx[0], ry[0]), min(rx[1], ry[1])

    inner = mask[1:-1, 1:-1]
    got = measure(inner)
    if text_boxes and (got is None or got[1] < p["sharpMinEdge"]):
        whole = measure(np.ones_like(inner))
        if whole is not None:
            got = whole
    return None if got is None else got[0]


def dark_p95(a):
    lum = a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114
    return float(np.percentile(lum, 95))


def dhash256(image):
    """dHash 256 bit (ảnh xám 17×16), dạng chuỗi hex 64 ký tự."""
    g = np.asarray(image.convert("L").resize((17, 16), Image.Resampling.BILINEAR), np.float32)
    return np.packbits((g[:, 1:] > g[:, :-1]).ravel()).tobytes().hex()


# ---------------------------------------------------------------- R12, R13: metadata ảnh gốc
def exif_meta(image):
    """Đọc trên ảnh gốc, trước khi bỏ metadata: có GPS không (R12), dpi nếu có (R13)."""
    try:
        gps = bool(image.getexif().get_ifd(0x8825))
    except Exception:  # EXIF hỏng thì coi như không có GPS
        gps = False
    dpi = image.info.get("dpi")
    try:
        dpi = float(min(dpi)) if dpi else None
    except (TypeError, ValueError):
        dpi = None
    return {"gps": gps, "dpi": dpi if dpi and dpi > 0 else None}


# ---------------------------------------------------------------- tổng hợp
def _ratio_text(r):
    for name, value in (("1:1", 1.0), ("3:4", 0.75), ("4:3", 4 / 3), ("9:16", 9 / 16), ("16:9", 16 / 9)):
        if abs(r / value - 1) <= 0.01:
            return name
    return f"{r:.2f}".replace(".", ",")


def image_status(findings):
    levels = {f["level"] for f in findings}
    return "FAIL" if "FAIL" in levels else ("WARN" if "WARN" in levels else "PASS")


def dimension_findings(size, is_cover, target_ratio, rules):
    findings = []
    minimum = rules["rules"]["R03"]["minShortSide"]
    if min(size) < minimum:
        findings.append(finding(rules, "R03", "WARN", "low", short=min(size), min=minimum))
    ratio = size[0] / size[1]
    target = 1.0 if is_cover else RATIOS[target_ratio]
    deviation = abs(ratio / target - 1)
    tolerance = rules["rules"]["R04"]["tolerance"]
    if deviation > tolerance and not math.isclose(deviation, tolerance, rel_tol=0, abs_tol=1e-12):
        key = "cover" if is_cover else "other"
        findings.append(finding(rules, "R04", "WARN", key, actual=_ratio_text(ratio), target=target_ratio))
    return findings


def fill_findings(fill, long_side, is_cover, bg_kind, rules):
    if not is_cover or bg_kind == "BUSY":
        return []
    if fill is None:
        return [finding(rules, "R08", "WARN", "none")]
    rule = rules["rules"]["R08"]
    if fill < rule["coverFill"] and long_side < rule["coverLongSide"]:
        return [finding(rules, "R08", "WARN", "cover", fill=round(fill * 100),
                        long=round(long_side * 100), minFill=round(rule["coverFill"] * 100),
                        minLong=round(rule["coverLongSide"] * 100))]
    return []


def run_checks(image, *, original_size, is_cover, target_ratio="1:1", exif=None,
               text_detections=(), moderation_labels=(), had_transparency=False, rules=None):
    """Đo một ảnh đã xoay đúng chiều và bỏ EXIF (bản gửi Rekognition).

    original_size: (rộng, cao) của ảnh gốc sau khi xoay, dùng cho R03, R04.
    exif: kết quả exif_meta() đọc trên ảnh gốc.
    text_detections, moderation_labels: kết quả thô của Rekognition (TextDetections,
    ModerationLabels) trên đúng ảnh này, để hộp chữ cùng hệ tọa độ.
    """
    rules = rules or load_rules()
    p = rules["analysis"]
    started = time.perf_counter()
    findings = []

    small = analysis_image(image, p["maxEdge"])
    a = np.asarray(small, np.float32)
    h, w = a.shape[:2]

    r09 = rules["rules"]["R09"]
    lines = ocr_rules.select_lines(text_detections, r09)
    boxes = [ocr_rules.to_pixels(line["box"], w, h) for line in lines]

    # Nền, dải chèn, khung sản phẩm (mục 5.5 bước 5–7)
    color, odd_sides = background(a, p)
    bands, model, pbox, overlays = [], None, None, []
    if color is not None:
        bands = [r for r in (band(a, side, p) for side in odd_sides) if r]
        model = background_model(a, p)
        pbox, overlays = product_box(a, model, bands, boxes, p)

    # R01: PNG nền trong suốt
    if had_transparency:
        findings.append(finding(rules, "R01", "INFO", "transparent"))

    # R03/R04: đo độ phân giải và tỉ lệ trên ảnh gốc đã xoay.
    orig_w, orig_h = original_size
    ratio = orig_w / orig_h
    findings.extend(dimension_findings(original_size, is_cover, target_ratio, rules))

    # R05: độ nét
    gray = np.asarray(small.convert("L"), np.float32)
    sharp = sharpness(gray, pbox, boxes, p)
    rule = rules["rules"]["R05"]
    if sharp is not None and sharp < rule["warn"]:
        level, key = ("FAIL", "fail") if sharp < rule["fail"] else ("WARN", "warn")
        findings.append(finding(rules, "R05", level, key, value=f"{sharp:.2f}".replace(".", ","),
                                fail=str(rule["fail"]).replace(".", ","),
                                warn=str(rule["warn"]).replace(".", ",")))

    # R06: chỉ kiểm tối, xét cả ảnh
    p95 = dark_p95(a)
    rule = rules["rules"]["R06"]
    if p95 < rule["darkP95"]:
        findings.append(finding(rules, "R06", "WARN", "dark", limit=rule["darkP95"], p95=round(p95)))

    # R07: nền (chỉ ảnh bìa)
    if color is None:
        bg_kind = "BUSY"
    elif float(color.min()) > rules["rules"]["R07"]["whiteMin"]:
        bg_kind = "WHITE"
    else:
        bg_kind = "SOLID"
    if is_cover and bg_kind == "BUSY":
        findings.append(finding(rules, "R07", "WARN", "busy"))
    elif is_cover and bg_kind == "SOLID":
        findings.append(finding(rules, "R07", "INFO", "solid"))

    # R08: diện tích sản phẩm. Mọi ảnh đều đo để kiểm cả lô; mức ảnh bìa chỉ xét ảnh bìa.
    fill = long_side = None
    if pbox is not None:
        fill = _area(pbox) / (h * w)
        long_side = max(pbox[2] - pbox[0] + 1, pbox[3] - pbox[1] + 1) / max(h, w)
    findings.extend(fill_findings(fill, long_side, is_cover, bg_kind, rules))

    # R09: SĐT, link, tên sàn khác, phân mức theo vị trí chữ
    ocr = []
    for line, box in zip(lines, boxes):
        if line["kind"] is None:
            continue
        ring = ring_background(a, model, box, p) if model is not None else 0.0
        level, where = ocr_rules.r09_level(line["kind"], box, bands, overlays, pbox,
                                           ring, r09["ringBackground"])
        what = r09["labels"].get(line["kind"], "")
        findings.append({**finding(rules, "R09", level, where, what=what, text=line["text"]),
                         "where": where.upper()})
        ocr.append({"text": line["text"], "confidence": line["confidence"],
                    "kind": line["kind"], "level": level, "where": where.upper()})

    # R10: nội dung bị cấm
    for item in moderation.classify(moderation_labels, rules["rules"]["R10"]):
        findings.append(finding(rules, "R10", item["level"], "label", category=item["category"],
                                label=item["label"], confidence=round(item["confidence"])))

    # R12, R13: metadata của ảnh gốc
    exif = exif or {}
    if exif.get("gps"):
        findings.append(finding(rules, "R12", "INFO", "gps"))
    rule = rules["rules"]["R13"]
    if exif.get("dpi") is not None and exif["dpi"] < rule["minDpi"]:
        findings.append(finding(rules, "R13", "INFO", "low", dpi=round(exif["dpi"]), min=rule["minDpi"]))

    def norm_box(b):
        return None if b is None else [round(b[0] / w, 4), round(b[1] / h, 4),
                                       round((b[2] + 1) / w, 4), round((b[3] + 1) / h, 4)]

    metrics = {
        "width": orig_w, "height": orig_h, "ratio": round(ratio, 3),
        "sharpness": None if sharp is None else round(sharp, 2),
        "p95": round(p95), "background": bg_kind,
        "backgroundColor": None if color is None else [round(float(channel)) for channel in color],
        # R08 cả lô lấy số đo này để so ngưỡng, nên giữ nguyên độ chính xác.
        "fill": fill,
        "longSide": None if long_side is None else round(long_side, 3),
        "bands": len(bands), "overlays": len(overlays),
        "productBox": norm_box(pbox),
        "analysisMs": round((time.perf_counter() - started) * 1000),
    }
    return {"status": image_status(findings), "findings": findings, "metrics": metrics,
            "dhash": dhash256(small), "ocr": ocr}
