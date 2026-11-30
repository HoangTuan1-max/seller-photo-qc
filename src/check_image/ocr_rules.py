"""R09: chuẩn hóa chữ Rekognition, bắt SĐT / hotline / link, phân mức theo vị trí chữ.

Biểu thức và cách phân mức chép từ kế hoạch bản 1.10, phụ lục B (bản chạy được:
ra-soat/test_v15.py cho biểu thức, ra-soat/test_v13.py cho r09_level).
File này chỉ dùng thư viện chuẩn của Python.
"""

import re
import unicodedata

# ---------------------------------------------------------------- biểu thức (phụ lục B)
S = r"[ .\-]?"  # một dấu ngăn tùy chọn giữa hai chữ số


def _digits(n):
    return "(?:" + S + r"\d)" + n  # n chữ số, mỗi số có thể có dấu ngăn trước


# Chặn hai đầu dãy số để dãy số dưới mã vạch không bị cắt ra một đoạn giống SĐT.
START, END = r"(?<!\d)", "(?!" + S + r"\d)"
PHONE_MOBILE = re.compile(START + r"(?:\+?84|0)" + S + "[35789]" + _digits("{8}") + END)
PHONE_LANDLINE = re.compile(START + r"(?:\+?84|0)" + S + "2" + _digits("{9}") + END)
HOTLINE = re.compile(START + "1[89]00" + _digits("{4,6}") + END)
URL = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|[a-z0-9-]+\.(?:com\.vn|com|vn|net|org|shop|store|me|link|ly|io)\b"
)
PLATFORMS = ("lazada", "tiki", "sendo", "tiktok", "facebook", "fb.com", "zalo", "instagram", "messenger")
CONTACT_WORDS = ("hotline", "sdt", "lien he", "dien thoai", "inbox")
# Ranh giới theo chữ cái (không dùng \b): "zalo0987654321" vẫn bắt được "zalo".
_WORDS = {w: re.compile(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])") for w in PLATFORMS + CONTACT_WORDS}

POSITIONAL = ("phone", "hotline", "url")  # các loại được phân mức theo vị trí
STRONG_LOW_CONF = ("phone", "hotline")    # dòng 50–80% chỉ tính khi khớp hai loại này


# ---------------------------------------------------------------- chuẩn hóa
def _fix_digit_letters(s):
    """Sửa lỗi OCR hay gặp trong dãy số: o -> 0, l và i -> 1.

    Chỉ sửa chữ cái nằm trong dãy số, không sửa chữ thuộc một từ: sửa máy móc thì
    "zalo0987654321" thành "za100987654321" và SĐT bị sót vì dính vào dãy số phía trước.
    """
    out = list(s)
    n = len(s)
    for i, ch in enumerate(s):
        if ch not in "oli":
            continue
        prev = s[i - 1] if i > 0 else ""
        nxt = s[i + 1] if i + 1 < n else ""
        nxt2 = s[i + 2] if i + 2 < n else ""
        after_digit = prev.isdigit() or (prev in " .-" and i >= 2 and s[i - 2].isdigit())
        before_digit = nxt.isdigit() or (nxt in " .-" and nxt2.isdigit())
        if after_digit and (before_digit or not nxt.isalpha()):
            out[i] = "0" if ch == "o" else "1"        # giữa hoặc cuối dãy số: 091l, 67o
        elif not prev.isalpha() and nxt.isdigit() and nxt2.isdigit():
            out[i] = "0" if ch == "o" else "1"        # đầu dãy số: O912345678
    return "".join(out)


def normalize(text):
    """Chữ thường, bỏ dấu tiếng Việt, bỏ ngoặc; GIỮ dấu cách, chấm, gạch giữa chữ số."""
    s = text.lower().replace("đ", "d")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("(", "").replace(")", "")
    return _fix_digit_letters(s)


def classify(text):
    """Trả (loại, đoạn khớp). Loại: phone, hotline, url, platform, word hoặc None."""
    s = normalize(text)
    for kind, pattern in (("phone", PHONE_MOBILE), ("phone", PHONE_LANDLINE),
                          ("hotline", HOTLINE), ("url", URL)):
        found = pattern.search(s)
        if found:
            return kind, found.group(0)
    for word in PLATFORMS:
        if _WORDS[word].search(s):
            return "platform", word
    for word in CONTACT_WORDS:
        if _WORDS[word].search(s):
            return "word", word
    return None, None


# ---------------------------------------------------------------- dòng chữ dùng chung
def select_lines(text_detections, rule):
    """Bộ hộp chữ dùng chung cho khung sản phẩm, R05 và R09 (mục 5.5 bước 4).

    Lấy dòng (LINE) có độ tin cậy >= 80%; dòng 50–80% chỉ lấy khi khớp SĐT hoặc hotline,
    vì hai biểu thức này đủ chặt, còn link, tên sàn, từ khóa dễ khớp nhầm khi OCR đọc sai.
    """
    lines = []
    for item in text_detections or ():
        if item.get("Type") != "LINE":
            continue
        box = (item.get("Geometry") or {}).get("BoundingBox")
        if not box:
            continue
        confidence = float(item.get("Confidence", 0.0))
        text = item.get("DetectedText", "")
        kind, match = classify(text)
        strong = confidence >= rule["minConfidence"]
        weak_ok = confidence >= rule["lowConfidence"] and kind in STRONG_LOW_CONF
        if strong or weak_ok:
            lines.append({"text": text, "confidence": round(confidence, 1),
                          "kind": kind, "match": match, "box": box})
    return lines


def to_pixels(box, width, height):
    """BoundingBox của Rekognition (tỉ lệ 0..1) -> (x1, y1, x2, y2) theo điểm ảnh, kẹp trong ảnh."""
    x1 = min(max(box["Left"], 0.0), 1.0) * width
    y1 = min(max(box["Top"], 0.0), 1.0) * height
    x2 = min(max(box["Left"] + box["Width"], 0.0), 1.0) * width
    y2 = min(max(box["Top"] + box["Height"], 0.0), 1.0) * height
    return (x1, y1, x2, y2)


# ---------------------------------------------------------------- phân mức theo vị trí
def center_in(box, text_box):
    if box is None:
        return False
    cx, cy = (text_box[0] + text_box[2]) / 2, (text_box[1] + text_box[3]) / 2
    return box[0] <= cx <= box[2] and box[1] <= cy <= box[3]


def r09_level(kind, text_box, bands, overlays, product_box, ring_bg, ring_min):
    """Trả (mức, nơi). Mọi tọa độ trên cùng bản phân tích đã xoay đúng chiều."""
    if kind not in POSITIONAL:
        return "WARN", "keyword"        # chỉ có tên sàn khác hoặc từ khóa
    if any(center_in(b, text_box) for b in bands):
        return "FAIL", "band"           # chữ trong dải màu chèn ở mép ảnh
    if any(center_in(o, text_box) for o in overlays):
        return "FAIL", "overlay"        # chữ trong ô chèn tách rời sản phẩm
    if product_box is None:
        return "WARN", "busy"           # nền rối, không đo được khung
    if not center_in(product_box, text_box) and ring_bg >= ring_min:
        return "FAIL", "background"     # chữ chèn trên nền: Shopee Uni 25191, C.1.a
    return "WARN", "product"            # trên sản phẩm, có thể in trên bao bì: 21995 câu 7
