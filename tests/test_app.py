"""check_image lát 2 (app.py) với S3, DynamoDB, Rekognition giả: không gọi AWS thật."""

import hashlib
import io
import json
import time
from urllib.parse import quote_plus

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from PIL import Image

import app
from synth import P, blank, box_product, needs_font, text

pytestmark = needs_font
SESSION, USER = "s1", "user-a"


def client_error(code, op):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, op)


# ---------------------------------------------------------------- dịch vụ giả
class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise client_error("AccessDenied", "GetObject")
        data = self.objects[Key]
        return {"Body": io.BytesIO(data), "ContentLength": len(data)}

    def list_objects_v2(self, Bucket, Prefix, MaxKeys):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
        return {"Contents": [{"Key": k} for k in keys]} if keys else {}

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl):
        assert ContentType == "image/jpeg"
        assert ((Key.startswith("fixed/") and CacheControl == "private, no-store")
                or (Key.startswith("thumbs/") and CacheControl == "private, max-age=300"))
        self.objects[Key] = Body


class FakeRekognition:
    def __init__(self):
        self.lines, self.labels, self.error, self.calls = [], [], None, []
        self.before_error = None      # chạy ngay trước khi ném lỗi (giả lập lượt khác ghi xong)

    def _call(self, name):
        self.calls.append(name)
        if self.error:
            if self.before_error:
                self.before_error()
            raise client_error(self.error, name)

    def detect_text(self, Image):
        self._call("DetectText")
        return {"TextDetections": self.lines}

    def detect_moderation_labels(self, Image, MinConfidence):
        assert MinConfidence == 50
        self._call("DetectModerationLabels")
        return {"ModerationLabels": self.labels}


class FakeDynamo:
    """Bảng giả. lag=True: đọc không nhất quán chưa thấy bản ghi ghi sau lúc bật lag."""

    def __init__(self):
        self.items, self.puts, self.stale = {}, [], None
        self.fail_get_sk, self.fail_put_pk_prefix = set(), None

    def start_lag(self):
        self.stale = dict(self.items)

    def get_item(self, TableName, Key, ConsistentRead=False):
        pk, sk = Key["PK"]["S"], Key["SK"]["S"]
        if sk in self.fail_get_sk:
            raise client_error("ProvisionedThroughputExceededException", "GetItem")
        store = self.items if (ConsistentRead or self.stale is None) else self.stale
        item = store.get((pk, sk))
        return {"Item": item} if item else {}

    def put_item(self, TableName, Item, ConditionExpression=None,
                 ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        k = (Item["PK"]["S"], Item["SK"]["S"])
        if self.fail_put_pk_prefix and k[0].startswith(self.fail_put_pk_prefix):
            raise client_error("ProvisionedThroughputExceededException", "PutItem")
        if ConditionExpression is not None:
            assert ConditionExpression == "attribute_not_exists(PK) OR #status = :error OR #ttl <= :now"
            assert ExpressionAttributeNames == {"#status": "status", "#ttl": "ttl"}
            existing = self.items.get(k)
            if existing is not None:
                ttl = (existing.get("ttl") or {}).get("N")
                expired = ttl is not None and int(ttl) <= int(ExpressionAttributeValues[":now"]["N"])
                if existing["status"]["S"] != ExpressionAttributeValues[":error"]["S"] and not expired:
                    raise client_error("ConditionalCheckFailedException", "PutItem")
        self.puts.append(Item)
        self.items[k] = Item

    def image(self, image_id):
        item = self.items.get((f"SESSION#{SESSION}", f"IMG#{image_id}"))
        if item is None:
            return None
        return {"status": item["status"]["S"], "role": item["role"]["S"],
                "fileName": item["fileName"]["S"], "result": json.loads(item["result"]["S"]),
                "reason": item.get("reason", {}).get("S")}


@pytest.fixture
def aws(monkeypatch):
    env = type("Env", (), {})()
    env.s3, env.db, env.rek = FakeS3(), FakeDynamo(), FakeRekognition()
    monkeypatch.setattr(app, "s3", env.s3)
    monkeypatch.setattr(app, "dynamodb", env.db)
    monkeypatch.setattr(app, "rekognition", env.rek)
    return env


def add_meta(db, owner=USER, images=("i1", "i2"), cover="i1", ratio="1:1", ttl=None):
    serialize = TypeSerializer().serialize
    meta = {"PK": f"SESSION#{SESSION}", "SK": "META", "owner": owner, "coverImageId": cover,
            "ratio": ratio, "imageCount": len(images),
            "images": [{"imageId": i, "fileName": f"{i}.jpg"} for i in images],
            "ttl": int(time.time()) + 86400 if ttl is None else ttl}
    db.items[(meta["PK"], "META")] = {k: serialize(v) for k, v in meta.items()}


def done_item(image_id, status="WARN"):
    """Bản ghi IMG# đã xử lý xong, như một lượt khác vừa ghi."""
    return {"PK": {"S": f"SESSION#{SESSION}"}, "SK": {"S": f"IMG#{image_id}"},
            "imageId": {"S": image_id}, "fileName": {"S": f"{image_id}.jpg"}, "role": {"S": "COVER"},
            "status": {"S": status}, "result": {"S": json.dumps({"status": status, "findings": []})},
            "ttl": {"N": str(int(time.time()) + 3600)}}


def event(key, receive_count=1, raw_body=None):
    body = raw_body or json.dumps({"Records": [{"s3": {"bucket": {"name": "b"},
                                                       "object": {"key": quote_plus(key)}}}]})
    return {"Records": [{"messageId": "m1", "body": body,
                         "attributes": {"ApproximateReceiveCount": str(receive_count)}}]}


def key(image_id, ext="jpg", user=USER):
    return f"uploads/{user}/{SESSION}/{image_id}.{ext}"


def jpeg(im, **kw):
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95, **kw)
    return buf.getvalue()


def product_with_phone():
    """Hộp nâu 24% ảnh, SĐT chèn ở góc nền trắng (ca 'corner' của ra-soat/test_v13.py)."""
    im = blank()
    box_product(im, P)
    line = text(im, (40, 1110), "Zalo 0987654321", 48, (20, 20, 20))
    return im, line


def rules_of(image):
    return {(f["rule"], f["level"]) for f in image["result"]["findings"]}


# ---------------------------------------------------------------- luồng chính và cache
def test_ghi_ket_qua_va_trung_cache_lan_hai(aws):
    im, line = product_with_phone()
    aws.rek.lines = [line]
    add_meta(aws.db)
    data = jpeg(im)
    aws.s3.objects[key("i1")] = data
    aws.s3.objects[key("i2")] = data

    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    first = aws.db.image("i1")
    assert first["status"] == "FAIL" and first["role"] == "COVER" and first["fileName"] == "i1.jpg"
    assert ("R09", "FAIL") in rules_of(first) and ("R08", "WARN") in rules_of(first)
    assert first["result"]["rekognition"] == {"cacheHit": False, "calls": 2, "lines": 1, "labels": 0}
    assert first["result"]["metrics"]["fill"] == pytest.approx(0.24, abs=0.01)
    assert len(first["result"]["dhash"]) == 64
    assert aws.rek.calls == ["DetectText", "DetectModerationLabels"]
    cache = [item for (pk, _), item in aws.db.items.items() if pk.startswith("CACHE#")]
    assert len(cache) == 1 and "ttl" in cache[0]

    app.lambda_handler(event(key("i2")), None)
    second = aws.db.image("i2")
    assert second["role"] == "OTHER"
    assert second["result"]["rekognition"] == {"cacheHit": True, "calls": 0, "lines": 1, "labels": 0}
    assert len(aws.rek.calls) == 2                       # không gọi lại Rekognition
    assert ("R08", "WARN") not in rules_of(second)


def test_cache_doc_nhat_quan_khi_bang_cham(aws):
    # Đọc không nhất quán có thể chưa thấy bản ghi cache vừa lưu: lần hai sẽ gọi lại Rekognition.
    im, line = product_with_phone()
    aws.rek.lines = [line]
    add_meta(aws.db)
    aws.db.start_lag()
    aws.s3.objects[key("i1")] = aws.s3.objects[key("i2")] = jpeg(im)
    app.lambda_handler(event(key("i1")), None)
    app.lambda_handler(event(key("i2")), None)
    assert aws.db.image("i2")["result"]["rekognition"]["cacheHit"] is True
    assert len(aws.rek.calls) == 2


def test_cache_qua_han_thi_goi_lai_rekognition(aws):
    # TTL của DynamoDB xóa trễ: bản ghi quá hạn vẫn có thể đọc được, phải coi như không còn.
    im, line = product_with_phone()
    aws.rek.lines = [line]
    add_meta(aws.db)
    data = jpeg(im)
    digest = hashlib.sha256(app.prepare_image(data)["jpeg"]).hexdigest()
    aws.db.items[(f"CACHE#{digest}", app.CACHE_SK)] = {
        "PK": {"S": f"CACHE#{digest}"}, "SK": {"S": app.CACHE_SK},
        "data": {"S": json.dumps({"lines": [], "labels": []})},
        "ttl": {"N": str(int(time.time()) - 60)}}
    aws.s3.objects[key("i1")] = data
    app.lambda_handler(event(key("i1")), None)
    assert aws.rek.calls == ["DetectText", "DetectModerationLabels"]
    assert ("R09", "FAIL") in rules_of(aws.db.image("i1"))   # dùng kết quả mới, không dùng cache cũ rỗng


def test_ghi_cache_loi_khong_lam_hong_ket_qua_anh(aws):
    im, line = product_with_phone()
    aws.rek.lines = [line]
    add_meta(aws.db)
    aws.db.fail_put_pk_prefix = "CACHE#"
    aws.s3.objects[key("i1")] = jpeg(im)
    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    assert aws.db.image("i1")["status"] == "FAIL"


def test_ti_le_3_4_lay_tu_meta(aws):
    add_meta(aws.db, ratio="3:4")
    tall = blank(size=(900, 1200))
    box_product(tall, (150, 250, 750, 950))
    aws.s3.objects[key("i2")] = jpeg(tall)
    aws.s3.objects[key("i1")] = jpeg(tall)
    app.lambda_handler(event(key("i2")), None)          # ảnh thường 3:4: đạt R04
    app.lambda_handler(event(key("i1")), None)          # ảnh bìa vẫn phải 1:1
    assert "R04" not in {r for r, _ in rules_of(aws.db.image("i2"))}
    assert "R04" in {r for r, _ in rules_of(aws.db.image("i1"))}


# ---------------------------------------------------------------- các ca bỏ qua
@pytest.mark.parametrize("case", ["khong_co_phien", "phien_qua_han", "sai_chu_phien",
                                  "anh_ngoai_phien", "sai_khoa"])
def test_bo_qua_khong_ghi_gi(aws, case):
    im, _ = product_with_phone()
    k = key("i1")
    if case == "phien_qua_han":
        add_meta(aws.db, ttl=int(time.time()) - 60)
    elif case == "sai_chu_phien":
        add_meta(aws.db, owner="user-b")
    elif case == "anh_ngoai_phien":
        add_meta(aws.db, images=("i2",))
    elif case == "sai_khoa":
        add_meta(aws.db)
        k = "uploads/i1.jpg"
    aws.s3.objects[k] = jpeg(im)
    assert app.lambda_handler(event(k), None) == {"batchItemFailures": []}
    assert aws.db.puts == [] and aws.rek.calls == []


def test_da_co_ket_qua_thi_bo_qua_con_error_thi_lam_lai(aws):
    im, line = product_with_phone()
    aws.rek.lines = [line]
    add_meta(aws.db)
    aws.s3.objects[key("i1")] = jpeg(im)
    app.lambda_handler(event(key("i1")), None)
    puts = len(aws.db.puts)
    app.lambda_handler(event(key("i1")), None)          # SQS giao lại: bỏ qua
    assert len(aws.db.puts) == puts

    aws.db.items[(f"SESSION#{SESSION}", "IMG#i1")]["status"] = {"S": "ERROR"}
    app.lambda_handler(event(key("i1")), None)          # ERROR từ lần trước: làm lại
    assert aws.db.image("i1")["status"] == "FAIL"


def test_object_da_mat_ghi_error_de_phien_khong_cho_mai(aws):
    add_meta(aws.db)
    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    got = aws.db.image("i1")
    assert got["status"] == "ERROR" and got["reason"] == "object_missing"


# ---------------------------------------------------------------- ảnh hỏng, lỗi tạm thời
@pytest.mark.parametrize("payload,reason", [
    (b"", "invalid_file_size"),
    (b"\xff" * (6 * 1024 * 1024), "invalid_file_size"),
    (b"khong phai anh", "invalid_image"),
    ("webp", "unsupported_format"),
    ("nho", "below_rekognition_minimum_dimensions"),
    ("det", "aspect_ratio_too_extreme"),
])
def test_anh_hong_ghi_error_va_khong_thu_lai(aws, payload, reason):
    add_meta(aws.db)
    if payload == "webp":
        buf = io.BytesIO()
        blank(size=(400, 400)).save(buf, "WEBP")
        payload = buf.getvalue()
    elif payload == "nho":
        payload = jpeg(blank(size=(70, 500)))
    elif payload == "det":
        payload = jpeg(blank(size=(4000, 90)))
    aws.s3.objects[key("i1")] = payload
    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    got = aws.db.image("i1")
    assert got["status"] == "ERROR" and got["reason"] == reason
    assert got["result"]["message"]
    assert aws.rek.calls == []


def test_rekognition_khong_nhan_anh_thi_ghi_error(aws):
    add_meta(aws.db)
    aws.rek.error = "InvalidImageFormatException"
    aws.s3.objects[key("i1")] = jpeg(blank())
    app.lambda_handler(event(key("i1")), None)
    assert aws.db.image("i1")["reason"] == "InvalidImageFormatException"


def test_throttle_thu_lai_va_lan_cuoi_ghi_error(aws):
    add_meta(aws.db)
    aws.rek.error = "ThrottlingException"
    aws.s3.objects[key("i1")] = jpeg(blank())
    with pytest.raises(RuntimeError):                   # lần 1: ném lỗi để SQS thử lại
        app.lambda_handler(event(key("i1"), receive_count=1), None)
    assert aws.db.image("i1") is None
    with pytest.raises(RuntimeError):                   # lần 3 (cuối): ghi ERROR rồi mới ném
        app.lambda_handler(event(key("i1"), receive_count=3), None)
    assert aws.db.image("i1")["reason"] == "processing_failed"


def test_lan_cuoi_khong_ghi_de_ket_qua_da_xong(aws):
    # Hai lượt cùng một ảnh (S3 có thể gửi trùng sự kiện): lượt kia lưu WARN trong lúc
    # lượt này bị throttle ở lần nhận cuối. ERROR không được ghi đè kết quả đã xong.
    add_meta(aws.db)
    aws.s3.objects[key("i1")] = jpeg(blank())
    aws.rek.error = "ThrottlingException"
    aws.rek.before_error = lambda: aws.db.items.__setitem__(
        (f"SESSION#{SESSION}", "IMG#i1"), done_item("i1", "WARN"))
    assert app.lambda_handler(event(key("i1"), receive_count=3), None) == {"batchItemFailures": []}
    assert aws.db.image("i1")["status"] == "WARN"


def test_luot_thanh_cong_thu_hai_khong_ghi_de_ket_qua_da_xong(aws, monkeypatch, capsys):
    add_meta(aws.db)
    aws.s3.objects[key("i1")] = jpeg(blank())
    first = done_item("i1", "FAIL")

    def checks_after_other_worker(*args, **kwargs):
        aws.db.items[(f"SESSION#{SESSION}", "IMG#i1")] = first
        return {"status": "WARN", "findings": []}

    monkeypatch.setattr(app.checks, "run_checks", checks_after_other_worker)
    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    assert aws.db.items[(f"SESSION#{SESSION}", "IMG#i1")] == first
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(log.get("reason") == "already_completed" for log in logs)
    assert not any(log.get("event") == "image_processed" for log in logs)
    assert not any(log.get("ImagesProcessed") for log in logs)


def test_fixed_storage_failure_retries_then_keeps_original(aws, monkeypatch):
    add_meta(aws.db)
    image = Image.new("RGB", (900, 400), "white")
    image.paste((50, 100, 150), (270, 60, 630, 340))
    aws.s3.objects[key("i1")] = jpeg(image)

    def denied(**_):
        raise client_error("AccessDenied", "PutObject")

    monkeypatch.setattr(aws.s3, "put_object", denied)
    with pytest.raises(RuntimeError):
        app.lambda_handler(event(key("i1")), None)
    assert aws.db.image("i1") is None
    assert app.lambda_handler(event(key("i1"), receive_count=3), None) == {"batchItemFailures": []}
    got = aws.db.image("i1")["result"]
    assert got["status"] == "WARN" and "fixedDigest" not in got
    assert "R04" in {finding["rule"] for finding in got["findings"]}
    assert got["fix"] == {"state": "UNAVAILABLE", "reason": "storage_failed"}
    assert aws.rek.calls == ["DetectText", "DetectModerationLabels"]


def test_ghi_duoc_error_khi_img_cu_da_het_han(aws):
    add_meta(aws.db)
    old = done_item("i1")
    old["ttl"] = {"N": str(int(time.time()) - 1)}
    aws.db.items[(f"SESSION#{SESSION}", "IMG#i1")] = old
    assert app.lambda_handler(event(key("i1")), None) == {"batchItemFailures": []}
    assert aws.db.image("i1")["reason"] == "object_missing"


def test_doc_bang_loi_o_lan_cuoi_van_ghi_error(aws):
    # Lỗi xảy ra ngay ở lệnh đọc IMG# (trước khi xử lý ảnh) cũng phải được ghi ERROR ở lần cuối.
    add_meta(aws.db)
    aws.s3.objects[key("i1")] = jpeg(blank())
    aws.db.fail_get_sk = {"IMG#i1"}
    with pytest.raises(RuntimeError):
        app.lambda_handler(event(key("i1"), receive_count=3), None)
    assert aws.db.image("i1")["reason"] == "processing_failed"


def test_doc_meta_loi_o_lan_cuoi_khong_ghi_anh_chua_xac_minh(aws):
    add_meta(aws.db)
    aws.db.fail_get_sk = {"META"}
    with pytest.raises(RuntimeError):
        app.lambda_handler(event(key("i1"), receive_count=3), None)
    assert aws.db.puts == []
    assert aws.rek.calls == []


def test_tin_thu_cua_s3_va_body_hong():
    assert app.lambda_handler(event("", raw_body=json.dumps({"Event": "s3:TestEvent"})), None) == \
        {"batchItemFailures": []}
    with pytest.raises(RuntimeError):
        app.lambda_handler(event("", raw_body="xyz"), None)


def test_tin_thu_giam_sat_nem_loi_moi_luot_va_khong_doc_anh(aws, capsys):
    for count in (1, 2, 3):
        incoming = event("", receive_count=count, raw_body=json.dumps({"spqcMonitoringTest": "marker"}))
        with pytest.raises(RuntimeError, match="Không xử lý được tin nào"):
            app.lambda_handler(incoming, None)
    failures = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["receive_count"] for entry in failures if entry["event"] == "sqs_record_failed"] == [1, 2, 3]
    assert aws.db.puts == [] and aws.rek.calls == []


# ---------------------------------------------------------------- metadata ảnh gốc
def test_exif_xoay_va_gps(aws):
    add_meta(aws.db)
    im = blank(size=(1200, 900))
    box_product(im, (100, 100, 1100, 800))
    exif = Image.Exif()
    exif[0x0112] = 6                                     # chụp dọc
    exif[0x8825] = {1: "N", 2: (10.0, 45.0, 0.0), 3: "E", 4: (106.0, 40.0, 0.0)}
    aws.s3.objects[key("i1")] = jpeg(im, exif=exif)
    app.lambda_handler(event(key("i1")), None)
    result = aws.db.image("i1")["result"]
    assert (result["metrics"]["width"], result["metrics"]["height"]) == (900, 1200)
    assert ("R12", "INFO") in {(f["rule"], f["level"]) for f in result["findings"]}


def test_png_trong_suot_bao_thong_tin(aws):
    add_meta(aws.db, images=("i1",))
    rgba = Image.new("RGBA", (1000, 1000), (0, 0, 0, 0))
    box_product(rgba, (80, 80, 920, 920))
    buf = io.BytesIO()
    rgba.save(buf, "PNG")
    aws.s3.objects[key("i1", "png")] = buf.getvalue()
    app.lambda_handler(event(key("i1", "png")), None)
    result = aws.db.image("i1")["result"]
    assert ("R01", "INFO") in {(f["rule"], f["level"]) for f in result["findings"]}
    assert result["metrics"]["background"] == "WHITE"   # vùng trong suốt ghép lên nền trắng
