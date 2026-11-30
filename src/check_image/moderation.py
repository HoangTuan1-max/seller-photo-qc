"""R10: ánh xạ nhãn DetectModerationLabels sang mức Lỗi / Cảnh báo / Thông tin (kế hoạch mục 5.6).

Rekognition được gọi với MinConfidence 50 và kết quả thô được cache; ngưỡng 70% lọc ở đây
để đổi ngưỡng không phải gọi lại. Mức xét theo nhãn cấp 1 (gốc của cây phân loại).
File này chỉ dùng thư viện chuẩn của Python.
"""

_ORDER = {"FAIL": 0, "WARN": 1, "INFO": 2}


def root_category(name, parents):
    """Đi ngược ParentName tới nhãn cấp 1. Dừng nếu gặp vòng lặp."""
    seen = set()
    while parents.get(name) and name not in seen:
        seen.add(name)
        name = parents[name]
    return name


def classify(labels, rule):
    """Trả danh sách {category, label, confidence, level}, mỗi nhóm cấp 1 một dòng."""
    parents = {item.get("Name"): item.get("ParentName") or "" for item in labels or ()}
    best = {}
    for item in labels or ():
        confidence = float(item.get("Confidence", 0.0))
        if confidence < rule["minConfidence"]:
            continue
        name = item.get("Name", "")
        category = root_category(name, parents)
        level = rule["levels"].get(category, rule["defaultLevel"])
        current = best.get(category)
        if current is None or confidence > current["confidence"]:
            best[category] = {"category": category, "label": name,
                              "confidence": round(confidence, 1), "level": level}
    return sorted(best.values(), key=lambda x: (_ORDER[x["level"]], -x["confidence"]))
