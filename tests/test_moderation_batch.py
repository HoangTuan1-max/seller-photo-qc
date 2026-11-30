"""R10 (ánh xạ nhãn kiểm duyệt) và kiểm tra cả lô (R08 lô, R11)."""

import checks
import moderation
from batch_rules import batch_findings

RULES = checks.load_rules()


def label(name, parent, confidence):
    return {"Name": name, "ParentName": parent, "Confidence": confidence}


def test_r10_muc_theo_nhan_cap_1():
    labels = [
        label("Explicit", "", 95.0),
        label("Explicit Nudity", "Explicit", 94.0),
        label("Swimwear or Underwear", "", 88.0),
        label("Female Swimwear or Underwear", "Swimwear or Underwear", 88.0),
        label("Alcohol", "", 65.0),                       # dưới 70%: bỏ
        label("Drinking", "Alcohol", 60.0),
    ]
    got = moderation.classify(labels, RULES["rules"]["R10"])
    assert [(x["category"], x["level"]) for x in got] == [("Explicit", "FAIL"),
                                                          ("Swimwear or Underwear", "INFO")]


def test_r10_nhan_cap_2_khi_thieu_cap_1_va_nhan_la():
    got = moderation.classify([label("Smoking", "Drugs & Tobacco", 80.0),
                               label("Something New", "", 90.0)], RULES["rules"]["R10"])
    assert {(x["category"], x["level"]) for x in got} == {("Drugs & Tobacco", "WARN"),
                                                          ("Something New", "WARN")}


def img(image_id, fill, dhash="0" * 64):
    return {"imageId": image_id, "fileName": image_id + ".jpg",
            "metrics": None if fill == "error" else {"fill": fill}, "dhash": dhash}


def test_r08_lo():
    level = lambda imgs: [f["level"] for f in batch_findings(imgs, RULES) if f["rule"] == "R08"]
    assert level([img("a", 0.30, "1" * 64), img("b", 0.55, "f" * 64)]) == []
    assert level([img("a", 0.30, "1" * 64), img("b", 0.20, "f" * 64)]) == ["FAIL"]
    assert level([img("a", 0.30, "1" * 64), img("b", None, "f" * 64)]) == ["WARN"]   # nền rối
    assert level([img("a", 0.30, "1" * 64), img("b", "error", None)]) == ["WARN"]    # ảnh ERROR


def test_r11_anh_trung():
    base = "ab" * 32
    near = "ab" * 31 + "aa"               # lệch 1 bit
    far = "54" * 32                       # lệch 256 bit
    got = [f for f in batch_findings([img("a", 0.5, base), img("b", 0.5, near), img("c", 0.5, far)], RULES)
           if f["rule"] == "R11"]
    assert [f["images"] for f in got] == [["a", "b"]]
    assert got[0]["level"] == "WARN"
    assert got[0]["message"] and got[0]["advice"]                     # lỗi và lời khuyên tách riêng


def test_moi_cau_loi_co_loi_khuyen():
    """Mỗi khóa messages có advice cùng khóa; lời khuyên chỉ dùng tham số mà câu lỗi cũng có."""
    import string
    names = lambda text: {f for _, f, _, _ in string.Formatter().parse(text) if f}
    for code, rule in RULES["rules"].items():
        messages = rule.get("messages", {})
        assert set(rule.get("advice", {})) == set(messages), code
        for key, text in messages.items():
            assert names(rule["advice"][key]) <= names(text), (code, key)
