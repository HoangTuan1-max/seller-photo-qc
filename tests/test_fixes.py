import io

import numpy as np
from PIL import Image, ImageFilter

import checks
import fixes


def qc(image, *, cover=True, ratio="1:1", gps=False):
    return checks.run_checks(image, original_size=image.size, is_cover=cover, target_ratio=ratio,
                             exif={"gps": gps})


def repair(image, original, *, cover=True, ratio="1:1"):
    return fixes.make_fix(image, original, is_cover=cover, target_ratio=ratio, text=[], labels=[], max_edge=2048)


def test_cover_crop_preserves_product_and_checks_the_new_frame():
    image = Image.new("RGB", (1200, 900), "white")
    image.paste((50, 100, 150), (350, 225, 850, 675))
    original = qc(image)
    assert {"R04", "R08"} <= {f["rule"] for f in original["findings"]}
    data, fix = repair(image, original)
    assert fix["state"] == "FIXED" and fix["method"] == "CROP"
    x1, y1, x2, y2 = fix["cropFrame"]
    assert x1 <= 350 and y1 <= 225 and x2 >= 850 and y2 >= 675
    assert fix["metrics"]["fill"] > original["metrics"]["fill"]
    with Image.open(io.BytesIO(data)) as jpeg:
        assert jpeg.width == jpeg.height >= 500
        assert sum(np.asarray(jpeg)[:, :, 0].ravel() < 100) >= 500 * 450 * .98


def test_crop_keeps_light_box_around_dark_label():
    image = Image.new("RGB", (1500, 1000), (252,) * 3)
    image.paste((240,) * 3, (130, 150, 1370, 850))
    image.paste((54, 97, 158), (510, 285, 990, 715))
    data, fix = repair(image, qc(image))
    assert fix["method"] == "PAD" and fix["state"] == "PARTIAL"
    assert "cropFrame" not in fix
    with Image.open(io.BytesIO(data)) as jpeg:
        assert jpeg.size == (1500, 1500)
        # Hai đầu hộp còn trong ảnh sau khi đệm 250 px phía trên.
        for x in (135, 1365):
            assert abs(jpeg.getpixel((x, 700))[0] - 240) <= 2


def test_padding_keeps_busy_background_and_does_not_fake_resolution_or_brightness():
    grid = np.indices((360, 900)).sum(axis=0) // 18 % 2
    image = Image.fromarray(np.where(grid, 125, 35).astype(np.uint8)).convert("RGB")
    original = qc(image)
    assert original["metrics"]["background"] == "BUSY"
    data, fix = repair(image, original)
    assert fix["state"] == "PARTIAL" and fix["method"] == "PAD"
    assert {"R03", "R06", "R07"} <= {f["rule"] for f in fix["findings"]}
    assert "R04" not in {f["rule"] for f in fix["findings"]}
    assert fix["metrics"]["fill"] is None
    with Image.open(io.BytesIO(data)) as jpeg:
        assert jpeg.size == (900, 900) and jpeg.getpixel((0, 0)) == (255, 255, 255)


def test_padding_3_by_4_caps_edge_without_distorting_or_upscaling():
    image = Image.new("RGB", (2500, 1500), (212, 201, 198))
    _, fix = repair(image, qc(image, cover=False, ratio="3:4"), cover=False, ratio="3:4")
    assert fix["method"] == "PAD"
    assert (fix["metrics"]["width"], fix["metrics"]["height"]) == (1536, 2048)


def test_gps_only_produces_jpeg_without_exif_and_retains_unfixed_blur():
    image = Image.new("RGB", (600, 600), "white")
    image.paste("black", (45, 45, 555, 555))
    image = image.filter(ImageFilter.GaussianBlur(5))
    image.info["exif"] = b"old metadata"
    original = qc(image, gps=True)
    assert "R05" in {finding["rule"] for finding in original["findings"]}
    data, fix = repair(image, original)
    assert fix["method"] == "CLEAN" and fix["state"] == "PARTIAL"
    assert [f for f in fix["findings"] if f["rule"] == "R05"] == [
        f for f in original["findings"] if f["rule"] == "R05"]
    with Image.open(io.BytesIO(data)) as jpeg:
        assert jpeg.getexif() == {} and "exif" not in jpeg.info


def test_crop_refuses_missing_margin_and_maps_partial_ocr_boxes():
    assert fixes.crop_box((1000, 1000), [0, .15, .6, .8], (1, 1), 500) is None

    def ocr(left):
        return {"Type": "LINE", "Geometry": {"BoundingBox": {
            "Left": left, "Top": .4, "Width": .2, "Height": .1}}}

    mapped = fixes.map_text([ocr(0), ocr(.2)], (1000, 1000), (300, 300, 800, 800))
    assert len(mapped) == 1
    assert mapped[0]["Geometry"]["BoundingBox"] == {"Left": 0.0, "Top": .2, "Width": .2, "Height": .2}
