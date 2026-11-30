"""Kiểm tra cả lô: R08 lô và R11 ảnh trùng (kế hoạch mục 5.2).

Chạy ở get_session mỗi lần đọc kết quả (và trong tools/eval.py), luôn dùng số đo của ảnh gốc.
File này chỉ dùng thư viện chuẩn của Python để get_session không cần layer numpy.
"""


def hamming(hex_a, hex_b):
    return bin(int(hex_a, 16) ^ int(hex_b, 16)).count("1")


def _finding(rules, code, level, key, **values):
    # Giống checks.finding; viết lại ở đây để get_session không phải nạp numpy.
    rule = rules["rules"][code]
    item = {"rule": code, "level": level,
            "message": rule["messages"][key].format(**values), "source": rule["source"]}
    advice = rule.get("advice", {}).get(key)
    if advice:
        item["advice"] = advice.format(**values)
    return item


def batch_findings(images, rules):
    """images: danh sách {imageId, fileName, metrics{fill}, dhash} của mọi ảnh trong phiên,
    kể cả ảnh ERROR (không có metrics) để biết có ảnh chưa đo được."""
    findings = []
    r08 = rules["rules"]["R08"]
    fills = [(img.get("metrics") or {}).get("fill") for img in images]
    if images and not any(f is not None and f >= r08["batchMin"] for f in fills):
        minimum = round(r08["batchMin"] * 100)
        if all(f is not None for f in fills):
            findings.append(_finding(rules, "R08", "FAIL", "batchFail", min=minimum))
        else:
            findings.append(_finding(rules, "R08", "WARN", "batchWarn", min=minimum))
        fixed_fills = [((img.get("fix") or {}).get("metrics") or {}).get("fill") for img in images]
        if any(f is not None and f >= r08["batchMin"] for f in fixed_fills):
            note = f" Bản sửa của ít nhất một ảnh đạt ngưỡng diện tích {minimum}% khi kiểm lại."
            findings[-1]["advice"] = findings[-1].get("advice", "") + note

    max_distance = rules["rules"]["R11"]["maxDistance"]
    hashed = [img for img in images if img.get("dhash")]
    for i, first in enumerate(hashed):
        for second in hashed[i + 1:]:
            distance = hamming(first["dhash"], second["dhash"])
            if distance <= max_distance:
                f = _finding(rules, "R11", "WARN", "duplicate",
                             first=first.get("fileName") or first["imageId"],
                             second=second.get("fileName") or second["imageId"],
                             distance=distance)
                f["images"] = [first["imageId"], second["imageId"]]
                findings.append(f)
    return findings
