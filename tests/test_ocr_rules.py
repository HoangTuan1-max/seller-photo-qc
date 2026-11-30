"""R09: biểu thức và phân mức (ca lấy từ ra-soat/test_v15.py, test_v13.py)."""

import random

import pytest

import checks
import ocr_rules
from ocr_rules import classify

# ra-soat/test_v15.py: danh sách phải bắt / không được bắt
MUST = ["0912345678", "0912 345 678", "0912.345.678", "0912-345-678", "091 234 5678",
        "+84 912 345 678", "+84912345678", "(+84) 912 345 678", "028 3812 3456",
        "hotline 1900 1234", "1800.6789", "1900 123 456",
        "size 39 0912 345 678", "gia 199.000 0912345678", "zalo:0987654321",
        "lh 0912 345 678 - 0987 654 321"]
NEVER = ["199.000", "30x40 cm", "ma sp 2023091234", "12/09/2026", "0912345678901",
         "0912 345 6789", "036000291452", "0 36000 29145 2", "8 930830 166138",
         "1900 1234 5678", "sku 5 0912 3456 7890"]


@pytest.mark.parametrize("s", MUST)
def test_bat_duoc_so(s):
    assert classify(s)[0] in ("phone", "hotline")


@pytest.mark.parametrize("s", NEVER)
def test_khong_bat_nham_so(s):
    assert classify(s)[0] not in ("phone", "hotline")


def _ean13(rnd):
    body = "893" + "".join(rnd.choice("0123456789") for _ in range(9))
    c = sum(int(ch) * (3 if i % 2 else 1) for i, ch in enumerate(body))
    return body + str((10 - c % 10) % 10)


def test_ma_vach_ean13_khong_khop_sdt():
    # ra-soat/test_v15.py thử 200.000 mã; ở đây 20.000 mã cho nhanh, cả in liền và in cách.
    rnd = random.Random(7)
    codes = [_ean13(rnd) for _ in range(20_000)]
    spaced = [f"{c[0]} {c[1:7]} {c[7:]}" for c in codes]
    assert not [c for c in codes + spaced if classify(c)[0] in ("phone", "hotline")]


def test_chuan_hoa_bo_dau_va_sua_loi_ocr_trong_day_so():
    assert ocr_rules.normalize("Liên hệ: Đặt hàng") == "lien he: dat hang"
    assert classify("O912 345 678")[0] == "phone"          # O đọc nhầm ở đầu dãy số
    assert classify("091l 345 678")[0] == "phone"          # l đọc nhầm giữa dãy số
    assert classify("Zalo0987654321") == ("phone", "0987654321")  # không biến "zalo" thành "za10"
    assert classify("Liên hệ 0912.345.678")[0] == "phone"


def test_link_ten_san_tu_khoa():
    assert classify("www.shopabc.vn")[0] == "url"
    assert classify("shopabc.com.vn")[0] == "url"
    assert classify("Mua tại Lazada")[0] == "platform"
    assert classify("Inbox shop nhé")[0] == "word"
    assert classify("SELLER PHOTO QC") == (None, None)
    assert classify("Cotton 100%") == (None, None)


def test_select_lines_nguong_do_tin_cay():
    rule = checks.load_rules()["rules"]["R09"]
    box = {"Left": 0.1, "Top": 0.1, "Width": 0.2, "Height": 0.05}

    def det(text, conf, kind="LINE"):
        return {"Type": kind, "DetectedText": text, "Confidence": conf, "Geometry": {"BoundingBox": box}}

    got = ocr_rules.select_lines([
        det("Zala 037 5412 789", 70.8),   # 50–80% nhưng khớp SĐT: lấy
        det("www.shop.vn", 70.0),         # 50–80%, link: bỏ
        det("BRAND", 95.0),               # >=80%, không khớp gì: vẫn lấy làm hộp chữ
        det("0912345678", 45.0),          # dưới 50%: bỏ
        det("0912345678", 99.0, "WORD"),  # chỉ xét dòng
    ], rule)
    assert [(x["text"], x["kind"]) for x in got] == [("Zala 037 5412 789", "phone"), ("BRAND", None)]


def test_r09_level_theo_vi_tri():
    lv = ocr_rules.r09_level
    text_box = (10, 10, 50, 20)
    assert lv("platform", text_box, [], [], (0, 0, 100, 100), 1.0, 0.8) == ("WARN", "keyword")
    assert lv("phone", text_box, [(0, 0, 99, 30)], [], None, 0.0, 0.8) == ("FAIL", "band")
    assert lv("phone", text_box, [], [(5, 5, 60, 25)], None, 0.0, 0.8) == ("FAIL", "overlay")
    assert lv("phone", text_box, [], [], None, 1.0, 0.8) == ("WARN", "busy")
    assert lv("phone", text_box, [], [], (200, 200, 400, 400), 0.9, 0.8) == ("FAIL", "background")
    assert lv("phone", text_box, [], [], (200, 200, 400, 400), 0.5, 0.8) == ("WARN", "product")
    assert lv("hotline", text_box, [], [], (0, 0, 100, 100), 1.0, 0.8) == ("WARN", "product")
