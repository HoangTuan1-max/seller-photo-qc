"""Đo ảnh (checks.run_checks) trên các ca tổng hợp của ra-soat/.

Số mong đợi lấy từ ra-soat/ket-qua-test_v17.txt, ket-qua-test_v18.txt, ket-qua-test_v19.txt.
"""

import io

import numpy as np
import pytest
from PIL import Image, ImageDraw

import batch_rules
import checks
from synth import (BROWN, P, blank, blur, box_product, font, levels, lit_bg, motion, needs_font,
                   noisy, run, text)

pytestmark = needs_font


# ---------------------------------------------------------------- 12 ca của test_v13 (đo lại ở test_v17)
def _two_items(im, flat=False):
    box_product(im, (150, 250, 650, 950))
    if flat:
        box_product(im, (760, 600, 1050, 950), fill=BROWN, line=BROWN)
    else:
        box_product(im, (760, 600, 1050, 950))


def _two_items_photo():
    im = blank()
    box_product(im, (150, 250, 650, 950))
    arr = np.asarray(im).astype(np.float32)
    yy, xx = np.mgrid[600:951, 760:1051]
    shade = (xx - 760) / 290 * 35 + (yy - 600) / 350 * 15          # chuyển sáng như ảnh chụp
    arr[600:951, 760:1051] = np.clip(np.array(BROWN) + shade[..., None]
                                     + np.random.default_rng(1).normal(0, 3, (351, 291, 3)), 0, 255)
    return Image.fromarray(arr.astype(np.uint8))


def case(name):
    im = blank()
    if name == "clean":
        box_product(im, P)
        return im, []
    if name == "corner":
        box_product(im, P)
        return im, [text(im, (40, 1110), "Zalo 0987654321", 48, (20, 20, 20))]
    if name == "banner":
        box_product(im, P)
        ImageDraw.Draw(im).rectangle((0, 1056, 1200, 1200), fill=(200, 30, 40))
        return im, [text(im, (300, 1090), "Hotline 0912 345 678", 48, "white")]
    if name == "badge":
        box_product(im, P)
        ImageDraw.Draw(im).rounded_rectangle((40, 1050, 640, 1150), radius=18, fill=(200, 30, 40))
        return im, [text(im, (62, 1072), "Hotline 0912 345 678", 46, "white")]
    if name == "badge_big":
        box_product(im, P)
        ImageDraw.Draw(im).rounded_rectangle((40, 930, 1000, 1170), radius=24, fill=(240, 120, 20))
        return im, [text(im, (90, 1030), "Hotline 0912 345 678", 34, "white")]
    if name == "wide_touch":
        box_product(im, (40, 520, 1160, 1199))
        return im, [text(im, (420, 1080), "1800 1234", 52, (240, 240, 240))]
    if name == "wide70_touch":
        box_product(im, (180, 520, 1020, 1199))
        return im, [text(im, (430, 1080), "1800 1234", 52, (240, 240, 240))]
    if name == "on_product":
        box_product(im, P)
        return im, [text(im, (420, 820), "1800 1234", 40, (240, 240, 240))]
    if name == "two_items":
        _two_items(im)
        return im, [text(im, (790, 880), "1800 1234", 30, (240, 240, 240))]
    if name == "two_items_flat":
        _two_items(im, flat=True)
        return im, [text(im, (790, 880), "1800 1234", 30, (240, 240, 240))]
    if name == "two_items_photo":
        im = _two_items_photo()
        return im, [text(im, (790, 880), "1800 1234", 30, (240, 240, 240))]
    if name == "banner_25pct":
        box_product(im, P)
        ImageDraw.Draw(im).rectangle((0, 900, 1200, 1200), fill=(200, 30, 40))
        return im, [text(im, (300, 1020), "Hotline 0912 345 678", 48, "white")]
    raise ValueError(name)


# (tên ca, R08 mong đợi, mức R09 mong đợi). Hai ca cuối là hạn chế đã ghi ở mục 4.6:
# giữ nguyên kết quả hiện tại để biết khi thuật toán đổi.
TWELVE = [
    ("clean", 0.24, None), ("corner", 0.24, "FAIL"), ("banner", 0.24, "FAIL"),
    ("badge", 0.24, "FAIL"), ("badge_big", 0.24, "FAIL"), ("wide_touch", 0.53, "WARN"),
    ("wide70_touch", 0.40, "WARN"), ("on_product", 0.24, "WARN"), ("two_items", 0.44, "WARN"),
    ("two_items_photo", 0.44, "WARN"),
    ("two_items_flat", 0.24, "FAIL"),   # hạn chế: vật phụ màu phẳng tuyệt đối bị coi là ô chèn
    ("banner_25pct", None, "WARN"),     # hạn chế: dải dày hơn 20% làm ảnh thành nền rối
]


@pytest.mark.parametrize("name,fill,r09", TWELVE, ids=[c[0] for c in TWELVE])
def test_khung_san_pham_va_r09_theo_vi_tri(name, fill, r09):
    im, lines = case(name)
    result = run(im, lines)
    got = result["metrics"]["fill"]
    if fill is None:
        assert got is None
    else:
        assert got == pytest.approx(fill, abs=0.01)
    assert levels(result, "R09") == ([] if r09 is None else [r09])


@pytest.mark.parametrize("kind", ["phang", "lech_250_200", "lech_240_185", "toi_goc"])
def test_mat_nen_bac_2_khi_nen_sang_lech(kind):
    im = lit_bg(kind)
    box_product(im, P)
    result = run(noisy(im, np.random.default_rng(5)))
    assert result["metrics"]["fill"] == pytest.approx(0.24, abs=0.01)


# ---------------------------------------------------------------- ca của test_v19 (bộ sinh lỗi, ô chữ)
BG = 240
PB = (96, 96, 1103, 1103)            # ảnh sạch: sản phẩm 84% cạnh, lề 8%


def _clean_v19():
    im = blank((BG, BG, BG))
    box_product(im, PB)
    return im


def _on_canvas(frac):
    side = round(1008 / frac ** 0.5)
    canvas = blank((BG, BG, BG), (side, side))
    off = (side - 1200) // 2
    canvas.paste(_clean_v19(), (off, off))
    return canvas, off + 96


def _badge(im, bottom, bw, bh, ts, x=40):
    d = ImageDraw.Draw(im)
    tw = d.textbbox((0, 0), "Hotline 0912 345 678", font=font(ts))
    if bw is None:
        bw, bh = tw[2] + 40, tw[3] + 30
    d.rounded_rectangle((x, bottom - bh, x + bw, bottom), radius=16, fill=(200, 30, 40))
    return text(im, (x + (bw - tw[2]) // 2, bottom - bh + (bh - tw[3]) // 2),
                "Hotline 0912 345 678", ts, "white")


@pytest.mark.parametrize("frac", [0.03, 0.08])
def test_sdt_tren_nen_cua_ban_san_pham_nho(frac):
    base, top = _on_canvas(0.30)
    side = base.width
    gap = round(0.03 * side)
    size = round(frac * side)
    h = ImageDraw.Draw(base).textbbox((0, 0), "0912 345 678", font=font(size))[3]
    det = text(base, (60, top - gap - h), "0912 345 678", size, (20, 20, 20))
    result = run(noisy(base, np.random.default_rng(7)), [det])
    assert result["metrics"]["fill"] == pytest.approx(0.30, abs=0.01)
    assert levels(result, "R09") == ["FAIL"]


@pytest.mark.parametrize("which", ["vua_khit", "lon_chu_nho"])
def test_o_chu_chen_khong_tinh_vao_san_pham(which):
    base, top = _on_canvas(0.30)
    side = base.width
    k = side / 1200
    if which == "vua_khit":
        det = _badge(base, top - round(0.03 * side), None, None, round(46 * k))
    else:
        det = _badge(base, top - round(0.03 * side), round(960 * k), round(200 * k), round(34 * k))
    result = run(noisy(base, np.random.default_rng(7)), [det])
    assert result["metrics"]["fill"] == pytest.approx(0.30, abs=0.01)
    assert result["metrics"]["overlays"] == 1
    assert levels(result, "R09") == ["FAIL"]


def test_mau_phang_tinh_ngoai_hop_chu():
    # Ô đỏ cao 9% ảnh, chữ 2,5%: tính cả viền chữ thì ô bị coi là sản phẩm (R08 73%, R09 chỉ WARN).
    base, top = _on_canvas(0.55)
    side = base.width
    det = _badge(base, top - round(0.03 * side), 720, round(0.09 * side), round(0.025 * side))
    result = run(noisy(base, np.random.default_rng(7)), [det])
    assert result["metrics"]["fill"] == pytest.approx(0.55, abs=0.01)
    assert levels(result, "R09") == ["FAIL"]


# ---------------------------------------------------------------- R05 độ nét (test_v17, test_v18)
def _obj(kind, size=1200):
    im = blank((250, 250, 250), (size, size))
    d = ImageDraw.Draw(im)
    s = size / 1200
    box = tuple(round(v * s) for v in P)
    if kind == "hop_co_van":
        d.rectangle(box, fill=BROWN)
        for y in range(box[1] + 20, box[3], round(40 * s)):
            d.line((box[0] + 10, y, box[2] - 10, y), fill=(130, 90, 60), width=max(1, round(3 * s)))
    else:
        d.ellipse(box, fill=BROWN)
    return im


@pytest.mark.parametrize("kind,variant,expected", [
    ("hop_co_van", "net", []),
    ("hop_co_van", "mo_3px", ["FAIL"]),
    ("hop_co_van", "rung_tay_20px", ["FAIL"]),
    ("tron_dam", "net", []),
    ("tron_dam", "mo_3px", ["FAIL"]),
])
def test_r05_do_net(kind, variant, expected):
    im = _obj(kind)
    if variant == "mo_3px":
        im = blur(im, 3)
    elif variant == "rung_tay_20px":
        im = motion(im, 20)
    result = run(noisy(im, np.random.default_rng(5)))
    assert levels(result, "R05") == expected


def test_r05_bo_hop_chu_net_chen_len_anh_mo():
    im = blur(_obj("hop_co_van"), 4)
    det = text(im, (420, 520), "SHOP ABC", 60, (255, 255, 255))
    im = noisy(im, np.random.default_rng(5))
    assert levels(run(im, [det]), "R05") == ["FAIL"]


def _ao_trang(blur_all=False):
    """Áo trắng trên nền trắng: viền và nếp vải mềm tự nhiên, chi tiết sắc duy nhất là chữ in trên áo."""
    im = blank((252, 252, 252))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((300, 240, 900, 980), 60, fill=(240, 240, 238), outline=(200, 200, 200), width=8)
    d.line((340, 660, 860, 700), fill=(210, 210, 210), width=10)     # nếp vải
    im = blur(im, 3)                                                  # viền bóng mềm, không phải mờ
    det = text(im, (430, 420), "TOT QUA HOA LOP", 44, (25, 45, 80))
    if blur_all:
        im = blur(im, 5)                                              # ảnh mờ thật: chữ in cũng mờ
    return noisy(im, np.random.default_rng(7), sd=0.6), det           # ảnh studio ít nhiễu


def test_r05_ao_trang_chu_in_net_khong_bao_mo():
    im, det = _ao_trang()
    assert levels(run(im, [det]), "R05") == []


def test_r05_ao_trang_mo_ca_chu_in_van_bao_mo():
    im, det = _ao_trang(blur_all=True)
    assert levels(run(im, [det]), "R05") == ["FAIL"]


def test_r05_khong_phong_to_anh_nho():
    small = noisy(_obj("hop_co_van"), np.random.default_rng(11)).resize((400, 400), Image.LANCZOS)
    result = run(small)
    assert levels(result, "R05") == []
    assert levels(result, "R03") == ["WARN"]         # 400 px < 500 px


# ---------------------------------------------------------------- R06 tối (test_v17)
def _r06_scene(kind):
    im = blank((252, 252, 252))
    d = ImageDraw.Draw(im)
    if kind == "dien_thoai_den":
        d.rounded_rectangle((420, 200, 780, 1000), 40, fill=(22, 22, 26))
        d.rectangle((450, 260, 750, 900), fill=(35, 38, 45))
    elif kind == "ly_trang":
        d.ellipse((330, 300, 870, 900), fill=(222, 222, 218))
        d.ellipse((380, 340, 820, 520), fill=(240, 240, 238))
    else:
        box_product(im, P)
    return noisy(im, np.random.default_rng(5))


@pytest.mark.parametrize("kind", ["hop_nau", "dien_thoai_den", "ly_trang"])
def test_r06_toi(kind):
    im = _r06_scene(kind)
    assert levels(run(im), "R06") == []                       # chụp đúng sáng, kể cả điện thoại đen
    dark = Image.fromarray((np.asarray(im, np.float32) * 0.45).astype(np.uint8))
    assert levels(run(dark), "R06") == ["WARN"]


# ---------------------------------------------------------------- R11 dHash 256 bit (test_v17)
def _shot(draw):
    im = lit_bg("lech_250_200")
    draw(ImageDraw.Draw(im))
    return noisy(im, np.random.default_rng(5))


def test_r11_dhash_256_bit():
    front = _shot(lambda d: (d.rectangle((420, 300, 780, 900), fill=BROWN),
                             d.rectangle((470, 380, 730, 520), fill=(230, 200, 60))))
    back = _shot(lambda d: (d.rectangle((420, 300, 780, 900), fill=BROWN),
                            d.rectangle((460, 700, 740, 860), fill=(240, 240, 240))))
    other = _shot(lambda d: d.ellipse((420, 300, 780, 900), fill=(60, 90, 160)))
    buf = io.BytesIO()
    front.save(buf, "JPEG", quality=60)
    jpeg60 = Image.open(io.BytesIO(buf.getvalue())).convert("RGB")
    h = {name: checks.dhash256(im) for name, im in (
        ("front", front), ("copy90", front.resize((1080, 1080), Image.BICUBIC)),
        ("jpeg60", jpeg60), ("back", back), ("other", other))}
    assert len(h["front"]) == 64                               # 256 bit
    assert batch_rules.hamming(h["front"], h["copy90"]) <= 5
    assert batch_rules.hamming(h["front"], h["jpeg60"]) <= 5
    assert batch_rules.hamming(h["front"], h["back"]) > 5
    assert batch_rules.hamming(h["front"], h["other"]) > 5


# ---------------------------------------------------------------- R03, R04, R07, R08 ảnh bìa
def test_r04_ti_le_theo_vai_tro_anh():
    wide = blank(size=(1200, 900))
    box_product(wide, (420, 200, 780, 700))
    assert levels(run(wide), "R04") == ["WARN"]                     # ảnh bìa 4:3
    tall = blank(size=(900, 1200))
    box_product(tall, (200, 300, 700, 900))
    assert levels(run(tall, cover=False, ratio="3:4"), "R04") == []
    square = blank()
    box_product(square, P)
    assert levels(run(square, cover=False, ratio="3:4"), "R04") == ["WARN"]
    assert levels(run(square, cover=False, ratio="1:1"), "R04") == []


@pytest.mark.parametrize("size,cover,target,expected", [
    ((490, 500), True, "1:1", []),
    ((510, 500), True, "1:1", []),
    ((511, 500), True, "1:1", ["WARN"]),
    ((735, 1000), False, "3:4", []),
    ((765, 1000), False, "3:4", []),
    ((734, 1000), False, "3:4", ["WARN"]),
])
def test_r04_nguong_hai_phan_tram(size, cover, target, expected):
    result = checks.run_checks(blank(size=(128, 128)), original_size=size,
                               is_cover=cover, target_ratio=target)
    assert levels(result, "R04") == expected


def test_r08_ca_lo_giu_so_do_goc_sat_nguong():
    im = Image.new("RGB", (1024, 1024), "white")
    ImageDraw.Draw(im).rectangle((100, 100, 639, 875), fill="brown")
    result = run(im, cover=False)
    assert result["metrics"]["fill"] == 540 * 776 / 1024**2
    assert levels({"findings": batch_rules.batch_findings([result], checks.load_rules())}, "R08") == ["FAIL"]


def test_r07_nen_anh_bia():
    white = blank()
    box_product(white, (84, 84, 1115, 1115))
    assert levels(run(white), "R07") == []
    solid = blank((200, 220, 240))
    box_product(solid, (84, 84, 1115, 1115))
    assert levels(run(solid), "R07") == ["INFO"]
    assert levels(run(solid, cover=False), "R07") == []              # chỉ xét ảnh bìa


def test_r07_nen_roi_khong_xet_r08_anh_bia():
    rng = np.random.default_rng(3)
    noise = rng.normal(0, 1, (40, 40, 3))
    tex = Image.fromarray(((noise - noise.min()) / np.ptp(noise) * 255).astype(np.uint8)).resize((1200, 1200), Image.BICUBIC)
    box_product(tex, (450, 250, 750, 650))
    result = run(tex)
    assert levels(result, "R07") == ["WARN"]
    assert levels(result, "R08") == []
    assert result["metrics"]["fill"] is None and result["metrics"]["background"] == "BUSY"


def test_r08_anh_bia_dien_tich_hoac_canh_dai():
    small = blank()
    box_product(small, P)                                            # 24%
    assert levels(run(small), "R08") == ["WARN"]
    assert levels(run(small, cover=False), "R08") == []              # ảnh khác: chỉ đo, không báo
    long_item = blank()
    box_product(long_item, (84, 231, 1115, 968))                     # 1,4:1, cạnh dài 86%, diện tích 53%
    result = run(long_item)
    assert result["metrics"]["longSide"] == pytest.approx(0.86, abs=0.01)
    assert levels(result, "R08") == []


# ---------------------------------------------------------------- R12, R13, trạng thái
def test_r12_gps_va_r13_dpi_doc_tu_anh_goc():
    im = blank()
    box_product(im, (84, 84, 1115, 1115))
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (10.0, 45.0, 0.0), 3: "E", 4: (106.0, 40.0, 0.0)}
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif, dpi=(50, 50))
    meta = checks.exif_meta(Image.open(io.BytesIO(buf.getvalue())))
    assert meta == {"gps": True, "dpi": 50.0}
    result = run(im, exif=meta)
    assert levels(result, "R12") == ["INFO"]
    assert levels(result, "R13") == ["INFO"]
    assert result["status"] == "PASS"                                # chỉ có Thông tin


def test_trang_thai_anh_va_ket_qua_day_du():
    im, lines = case("corner")
    result = run(im, lines)
    assert result["status"] == "FAIL"                                # R09 FAIL, R08 WARN
    assert {f["rule"] for f in result["findings"]} == {"R08", "R09"}
    assert result["ocr"][0]["where"] == "OVERLAY"
    for f in result["findings"]:
        assert f["message"] and f["source"] and f["advice"]
