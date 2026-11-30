"""check_image (lát 2): ảnh mới trong S3 -> SQS -> đo theo bộ quy tắc -> ghi kết quả DynamoDB.

Luồng theo kế hoạch mục 5.5:
1. Khóa ảnh uploads/{userSub}/{sessionId}/{imageId}.jpg|png; đọc META của phiên (đọc nhất quán).
2. Ảnh đã có kết quả (khác ERROR) thì bỏ qua: SQS giao "ít nhất một lần".
3. Đọc ảnh, xoay đúng chiều, bỏ EXIF, ghép nền trắng, thu về 2048 px, JPEG 90 (giữ nguyên lát 1).
4. Rekognition qua cache: khóa là SHA-256 của đúng bytes gửi đi, lưu kết quả thô 7 ngày.
5. checks.run_checks() đo R01, R03–R13; ghi IMG# một lần bằng PutItem (không có bộ đếm).
Ảnh hỏng hoặc đã mất thì ghi ERROR kèm lý do và không ném lỗi. Lỗi không lường trước thì ném để
SQS thử lại; ở lần nhận cuối (MAX_RECEIVES) ghi ERROR trước khi ném, để phiên không chờ mãi.
Ghi có điều kiện để các lượt xử lý trùng giữ nguyên kết quả PASS/WARN/FAIL đã lưu.
Khi không xác minh được META hoặc Lambda bị dừng ở lần nhận cuối, tin vẫn sang DLQ.
get_session báo các ảnh chưa có kết quả sau 2 phút (kế hoạch mục 5.2).
"""

import hashlib
import json
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import unquote_plus

import boto3
import numpy as np
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageOps, UnidentifiedImageError, __version__ as pillow_version

import checks
import fixes

s3 = boto3.client("s3")
rekognition = boto3.client("rekognition")
dynamodb = boto3.client("dynamodb")

TABLE_NAME = os.environ.get("TABLE_NAME", "spqc-table")
MAX_RECEIVES = int(os.environ.get("MAX_RECEIVES", "3"))
TTL_SECONDS = 7 * 24 * 3600
CACHE_SK = "REKOG#v1"  # đổi hậu tố khi đổi tham số gọi Rekognition
MODERATION_MIN_CONFIDENCE = 50  # gọi ngưỡng thấp, lọc 70% ở moderation.py

INVALID_IMAGE_CODES = {"InvalidImageFormatException", "ImageTooLargeException"}
REKOGNITION_MIN_DIMENSION = 80
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
REKOGNITION_MAX_EDGE = 2048
THUMBNAIL_MAX_EDGE = 160

# Câu báo cho người bán khi ảnh không xử lý được (trạng thái ERROR)
ERROR_MESSAGES = {
    "invalid_file_size": "File rỗng hoặc lớn hơn 5 MB.",
    "unsupported_format": "Chỉ nhận ảnh JPEG hoặc PNG.",
    "image_over_50_megapixels": "Ảnh quá lớn (trên 50 triệu điểm ảnh).",
    "below_rekognition_minimum_dimensions": "Ảnh quá nhỏ: cạnh ngắn dưới 80 px.",
    "aspect_ratio_too_extreme": "Ảnh quá dài hoặc quá dẹt nên không đọc được chữ.",
    "invalid_image": "Không đọc được ảnh: file hỏng hoặc không phải ảnh.",
    "InvalidImageFormatException": "Dịch vụ đọc chữ không nhận định dạng ảnh này.",
    "ImageTooLargeException": "Ảnh quá lớn để dịch vụ đọc chữ xử lý.",
    "processing_failed": "Xử lý ảnh bị lỗi sau nhiều lần thử. Hãy tải lại ảnh.",
    "object_missing": "Không còn tìm thấy ảnh trên hệ thống (có thể đã bị xóa). Hãy tải lại ảnh.",
}
_deserializer = TypeDeserializer()


class ImageRejected(Exception):
    """Lỗi do chính ảnh: thử lại cũng vô ích, nên ghi ERROR rồi xác nhận tin."""

    def __init__(self, reason, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def log_json(event_name, **fields):
    print(json.dumps({"event": event_name, **fields}, ensure_ascii=False))


def log_metrics(**values):
    """Ghi metric bằng Embedded Metric Format (namespace SellerPhotoQC, không dimension).

    Không đưa sessionId, imageId vào dimension: mỗi giá trị sẽ thành một metric riêng.
    """
    units = {"ProcessingMs": "Milliseconds"}
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "SellerPhotoQC",
                "Dimensions": [[]],
                "Metrics": [{"Name": k, "Unit": units.get(k, "Count")} for k in values],
            }],
        },
        **values,
    }))


# ---------------------------------------------------------------- DynamoDB
def get_item(pk, sk, consistent=False):
    response = dynamodb.get_item(TableName=TABLE_NAME, ConsistentRead=consistent,
                                 Key={"PK": {"S": pk}, "SK": {"S": sk}})
    item = response.get("Item")
    if item is None:
        return None
    item = {k: _deserializer.deserialize(v) for k, v in item.items()}
    # TTL của DynamoDB xóa trễ (có khi vài ngày): bản ghi đã quá hạn coi như không còn.
    if item.get("ttl") is not None and int(item["ttl"]) <= time.time():
        return None
    return item


def put_image_result(ctx, status, result, reason=None):
    """Ghi kết quả nếu ảnh còn thiếu, đang ERROR hoặc kết quả cũ đã hết hạn."""
    now = int(time.time())
    item = {
        "PK": {"S": f"SESSION#{ctx['session_id']}"},
        "SK": {"S": f"IMG#{ctx['image_id']}"},
        "imageId": {"S": ctx["image_id"]},
        "fileName": {"S": ctx["file_name"]},
        "role": {"S": ctx["role"]},
        "status": {"S": status},
        "result": {"S": json.dumps(result, ensure_ascii=False)},
        "processedAt": {"S": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "ttl": {"N": str(now + TTL_SECONDS)},
    }
    if result.get("dhash"):
        item["dhash"] = {"S": result["dhash"]}
    if reason:
        item["reason"] = {"S": reason}
    try:
        dynamodb.put_item(
            TableName=TABLE_NAME,
            Item=item,
            ConditionExpression="attribute_not_exists(PK) OR #status = :error OR #ttl <= :now",
            ExpressionAttributeNames={"#status": "status", "#ttl": "ttl"},
            ExpressionAttributeValues={":error": {"S": "ERROR"}, ":now": {"N": str(now)}},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def put_image_error(ctx, reason):
    """Trả False nếu ảnh có kết quả hoàn tất còn hạn."""
    message = ERROR_MESSAGES.get(reason, ERROR_MESSAGES["invalid_image"])
    return put_image_result(ctx, "ERROR", {"status": "ERROR", "reason": reason, "message": message,
                                           "findings": [], "metrics": None},
                            reason=reason)


# ---------------------------------------------------------------- đọc và làm sạch ảnh (giữ từ lát 1)
def flatten_rgb16_png_transparency(image, image_bytes):
    """Ghép điểm RGB 16 bit khớp chính xác màu trong suốt lên nền trắng."""
    transparent = image.info.get("transparency")
    if transparent is None or not any(tile.args == "RGB;16B" for tile in image.tile):
        return

    # Pillow 13 giữ byte cao của PNG RGB 16 bit. Đọc thêm byte thấp bằng tile
    # RGB;16L để phân biệt các màu chỉ khác nhau ở phần Pillow đã bỏ.
    high_color = np.array([sample >> 8 for sample in transparent], dtype=np.uint8)
    matches = np.all(np.asarray(image) == high_color, axis=2)
    if matches.any():
        low_color = np.array([sample & 255 for sample in transparent], dtype=np.uint8)
        with Image.open(BytesIO(image_bytes)) as low_bytes:
            low_bytes.tile = [
                tile._replace(args="RGB;16L") for tile in low_bytes.tile
            ]
            matches &= np.all(np.asarray(low_bytes) == low_color, axis=2)
        image.paste((255, 255, 255), mask=Image.fromarray(matches))
    image.info.pop("transparency")


def rgb_on_white(image):
    """Giữ mức sáng của PNG xám 16 bit và ghép vùng trong suốt lên nền trắng."""
    if image.mode.startswith("I;16"):
        # Tra bảng theo mẫu 16 bit gốc để cả màu trong suốt cũng khớp chính xác.
        levels = ((np.arange(65536, dtype=np.uint32) + 128) // 257).astype(np.uint8)
        transparent = image.info.get("transparency")
        if transparent is not None:
            levels[transparent] = 255
        return Image.fromarray(levels[np.asarray(image)]).convert("RGB")

    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", image.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def has_transparency(image):
    """PNG có điểm trong suốt thật (kênh alpha < 255) hoặc có màu trong suốt (tRNS)."""
    if "transparency" in image.info:
        return True
    if "A" in image.getbands():
        return image.getchannel("A").getextrema()[0] < 255
    return False


def read_object(bucket, key):
    """Trả bytes của ảnh, hoặc None nếu object đã mất."""
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        missing = code in {"NoSuchKey", "404", "NotFound"}
        if code in {"AccessDenied", "Forbidden", "403"}:
            # Với GetObject, 403 cũng có thể do key đã mất. Bucket thường liệt kê
            # theo thứ tự từ điển nên key khớp hoàn toàn luôn đứng đầu tiền tố.
            page = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
            missing = all(item["Key"] != key for item in page.get("Contents", []))
        if missing:
            return None
        raise

    with closing(response["Body"]) as body:
        if not 1 <= response["ContentLength"] <= MAX_IMAGE_BYTES:
            raise ImageRejected("invalid_file_size", size_bytes=response["ContentLength"])
        return body.read()


def oriented_rgb(source_image, image_bytes):
    if source_image.format == "PNG":
        flatten_rgb16_png_transparency(source_image, image_bytes)
    ImageOps.exif_transpose(source_image, in_place=True)
    return rgb_on_white(source_image)


def prepare_image(image_bytes):
    """Kiểm ảnh và tạo bản JPEG sạch (xoay đúng chiều, bỏ metadata, <=2048 px) gửi Rekognition.

    Bản này dùng cho cả Rekognition lẫn mọi phép đo để hộp chữ và khung sản phẩm cùng hệ tọa độ.
    """
    try:
        # Đọc định dạng và số pixel từ header trước khi giải mã toàn bộ ảnh.
        with Image.open(BytesIO(image_bytes)) as source_image:
            width, height = source_image.size
            image_format = source_image.format
            # Pillow mở MPO (JPEG chụp từ điện thoại) ở khung chính. Chỉ lấy khung này.
            if image_format not in {"JPEG", "MPO", "PNG"}:
                raise ImageRejected("unsupported_format", image_format=image_format)
            if width * height > MAX_IMAGE_PIXELS:
                raise ImageRejected("image_over_50_megapixels", width=width, height=height)
            if min(width, height) < REKOGNITION_MIN_DIMENSION:
                raise ImageRejected("below_rekognition_minimum_dimensions", width=width, height=height)

            # R12, R13 và R01 (nền trong suốt) phải đọc trước khi bỏ metadata, ghép nền.
            exif = checks.exif_meta(source_image)
            transparent = image_format == "PNG" and has_transparency(source_image)

            clean_image = oriented_rgb(source_image, image_bytes)
            original_size = clean_image.size  # kích thước gốc sau khi xoay (R03, R04)
            clean_image.info.clear()
            clean_image.thumbnail((REKOGNITION_MAX_EDGE, REKOGNITION_MAX_EDGE), Image.Resampling.LANCZOS)
            # Rekognition yêu cầu cạnh nhỏ nhất của ảnh gửi đi đạt 80 px.
            if min(clean_image.size) < REKOGNITION_MIN_DIMENSION:
                raise ImageRejected("aspect_ratio_too_extreme", width=clean_image.width,
                                    height=clean_image.height)
            buffer = BytesIO()
            clean_image.save(buffer, format="JPEG", quality=90)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageRejected("invalid_image", error_type=type(exc).__name__) from exc

    return {"jpeg": buffer.getvalue(), "format": image_format, "original_size": original_size,
            "exif": exif, "transparent": transparent}


# ---------------------------------------------------------------- Rekognition qua cache
def rekognition_results(jpeg_bytes):
    """Trả (kết quả thô, trúng cache?, số lần gọi Rekognition)."""
    digest = hashlib.sha256(jpeg_bytes).hexdigest()
    # Đọc nhất quán: đọc mặc định có thể chưa thấy bản ghi cache vừa lưu và gọi lại Rekognition.
    cached = get_item(f"CACHE#{digest}", CACHE_SK, consistent=True)
    if cached is not None:
        return json.loads(cached["data"]), True, 0

    try:
        text = rekognition.detect_text(Image={"Bytes": jpeg_bytes})
        moderation = rekognition.detect_moderation_labels(
            Image={"Bytes": jpeg_bytes}, MinConfidence=MODERATION_MIN_CONFIDENCE)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        if code in INVALID_IMAGE_CODES:
            raise ImageRejected(code) from exc
        raise

    # Lưu kết quả thô (không lưu kết luận) để đổi ngưỡng, biểu thức vẫn áp dụng ngay.
    data = {
        "lines": [{"Type": "LINE", "DetectedText": d.get("DetectedText", ""),
                   "Confidence": d.get("Confidence", 0.0),
                   "Geometry": {"BoundingBox": (d.get("Geometry") or {}).get("BoundingBox", {})}}
                  for d in text.get("TextDetections", []) if d.get("Type") == "LINE"],
        "labels": [{"Name": m.get("Name", ""), "ParentName": m.get("ParentName", ""),
                    "Confidence": m.get("Confidence", 0.0)}
                   for m in moderation.get("ModerationLabels", [])],
    }
    try:
        dynamodb.put_item(TableName=TABLE_NAME, Item={
            "PK": {"S": f"CACHE#{digest}"},
            "SK": {"S": CACHE_SK},
            "data": {"S": json.dumps(data, ensure_ascii=False)},
            "createdAt": {"S": datetime.now(timezone.utc).isoformat(timespec="seconds")},
            "ttl": {"N": str(int(time.time()) + TTL_SECONDS)},
        })
    except ClientError as exc:
        # Cache chỉ để tiết kiệm lượt gọi: ghi lỗi thì vẫn trả kết quả ảnh, lần sau gọi lại Rekognition.
        log_json("cache_write_failed", aws_error=exc.response.get("Error", {}).get("Code", "Unknown"))
    return data, False, 2


# ---------------------------------------------------------------- xử lý một ảnh
def parse_key(key):
    """uploads/{userSub}/{sessionId}/{imageId}.jpg|png -> (userSub, sessionId, imageId) hoặc None."""
    parts = key.split("/")
    if len(parts) != 4 or parts[0] != "uploads":
        return None
    _, user, session_id, file_name = parts
    image_id, dot, _ext = file_name.rpartition(".")
    if not (user and session_id and image_id and dot):
        return None
    return user, session_id, image_id


def process_s3_record(s3_record, receive_count=1):
    bucket = s3_record["s3"]["bucket"]["name"]
    key = unquote_plus(s3_record["s3"]["object"]["key"])

    if not key.startswith("uploads/"):
        log_json("image_skipped", reason="outside_uploads_prefix", bucket=bucket, key=key)
        return
    ids = parse_key(key)
    if ids is None:
        log_json("image_skipped", reason="unexpected_key", bucket=bucket, key=key)
        return
    user, session_id, image_id = ids

    # Chỉ ghi kết quả sau khi xác minh chủ phiên và ảnh thuộc META.
    meta = get_item(f"SESSION#{session_id}", "META", consistent=True)
    if meta is None:
        log_json("image_skipped", reason="session_missing", bucket=bucket, key=key)
        return
    if meta.get("owner") != user:
        log_json("image_skipped", reason="owner_mismatch", bucket=bucket, key=key)
        return
    file_names = {img.get("imageId"): img.get("fileName", "") for img in meta.get("images", [])}
    if image_id not in file_names:
        log_json("image_skipped", reason="image_not_in_session", bucket=bucket, key=key)
        return
    ctx = {"bucket": bucket, "key": key, "owner": user, "session_id": session_id, "image_id": image_id,
           "file_name": file_names[image_id],
           "role": "COVER" if image_id == meta.get("coverImageId") else "OTHER"}
    ratio = meta.get("ratio") if meta.get("ratio") in checks.RATIOS else "1:1"

    try:
        process_image(ctx, ratio, receive_count)
    except Exception as exc:
        if receive_count < MAX_RECEIVES:
            raise  # SQS sẽ giao lại tin
        # META đã xác minh. Ghi ERROR ở lần nhận cuối, kể cả khi đọc IMG# thất bại.
        try:
            written = put_image_error(ctx, "processing_failed")
        except Exception as write_exc:  # không che lỗi gốc
            log_json("error_write_failed", key=key, error_type=type(write_exc).__name__)
            raise exc
        if not written:
            # Một lượt khác đã lưu kết quả cho ảnh này: ảnh đã xong, xác nhận tin thay vì báo lỗi.
            log_json("image_skipped", reason="already_completed", bucket=bucket, key=key,
                     error_type=type(exc).__name__)
            return
        raise exc


def store_fix(ctx, image_bytes, result, data, ratio, receive_count):
    unavailable = {"state": "UNAVAILABLE"}
    if not fixes.requested_rules(result):
        return {"state": "NOT_NEEDED"} if result["status"] == "PASS" else unavailable
    with Image.open(BytesIO(image_bytes)) as source:
        image = oriented_rgb(source, image_bytes)
    candidate = fixes.make_fix(image, result, is_cover=ctx["role"] == "COVER", target_ratio=ratio,
                               text=data["lines"], labels=data["labels"], max_edge=REKOGNITION_MAX_EDGE)
    if candidate is None:
        return unavailable
    jpeg, summary = candidate
    # Hai lượt xử lý song song không được ghi đè bản sửa khác nội dung của nhau.
    digest = hashlib.sha256(jpeg).hexdigest()
    fixed_key = f"fixed/{ctx['owner']}/{ctx['session_id']}/{ctx['image_id']}/{digest}.jpg"
    try:
        s3.put_object(Bucket=ctx["bucket"], Key=fixed_key, Body=jpeg, ContentType="image/jpeg",
                      CacheControl="private, no-store")
    except (BotoCoreError, ClientError) as exc:
        if receive_count < MAX_RECEIVES:
            raise
        log_json("fixed_upload_failed", key=ctx["key"], error_type=type(exc).__name__,
                 aws_error=exc.response["Error"]["Code"] if isinstance(exc, ClientError) else None)
        return {**unavailable, "reason": "storage_failed"}
    result["fixedDigest"] = digest  # nội bộ, GET phiên dùng để ký link sau khi kiểm chủ phiên
    return summary


def store_thumbnail(ctx, jpeg_bytes):
    with Image.open(BytesIO(jpeg_bytes)) as image:
        image.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE), Image.Resampling.LANCZOS)
        image.info.clear()
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=78, optimize=True)
    thumbnail = buffer.getvalue()
    digest = hashlib.sha256(thumbnail).hexdigest()
    key = f"thumbs/{ctx['owner']}/{ctx['session_id']}/{ctx['image_id']}/{digest}.jpg"
    try:
        s3.put_object(Bucket=ctx["bucket"], Key=key, Body=thumbnail, ContentType="image/jpeg",
                      CacheControl="private, max-age=300")
    except (BotoCoreError, ClientError) as exc:
        # Kết quả QC vẫn trả được nếu ảnh thu nhỏ chưa lưu thành công.
        log_json("thumbnail_upload_failed", key=ctx["key"], error_type=type(exc).__name__)
        return None
    return digest


def process_image(ctx, ratio, receive_count):
    bucket, key = ctx["bucket"], ctx["key"]
    done = get_item(f"SESSION#{ctx['session_id']}", f"IMG#{ctx['image_id']}", consistent=True)
    if done is not None and done.get("status") != "ERROR":
        log_json("image_skipped", reason="already_processed", bucket=bucket, key=key)
        return

    started = time.perf_counter()
    try:
        image_bytes = read_object(bucket, key)
        if image_bytes is None:
            # Ảnh có trong phiên nhưng object đã mất: ghi ERROR để phiên không chờ mãi.
            raise ImageRejected("object_missing")
        prepared = prepare_image(image_bytes)
        data, cache_hit, calls = rekognition_results(prepared["jpeg"])
        with Image.open(BytesIO(prepared["jpeg"])) as analysed:
            result = checks.run_checks(
                analysed, original_size=prepared["original_size"], is_cover=ctx["role"] == "COVER",
                target_ratio=ratio, exif=prepared["exif"], text_detections=data["lines"],
                moderation_labels=data["labels"], had_transparency=prepared["transparent"])
    except ImageRejected as exc:
        if put_image_error(ctx, exc.reason):
            log_json("image_rejected", reason=exc.reason, bucket=bucket, key=key, **exc.details)
            log_metrics(ResultError=1)
        else:
            log_json("image_skipped", reason="already_completed", bucket=bucket, key=key,
                     rejected=exc.reason)
        return

    result["role"] = ctx["role"]
    result["rekognition"] = {"cacheHit": cache_hit, "calls": calls,
                             "lines": len(data["lines"]), "labels": len(data["labels"])}
    result["fix"] = store_fix(ctx, image_bytes, result, data, ratio, receive_count)
    thumbnail = store_thumbnail(ctx, prepared["jpeg"])
    if thumbnail:
        result["thumbnailDigest"] = thumbnail
    if not put_image_result(ctx, result["status"], result):
        log_json("image_skipped", reason="already_completed", bucket=bucket, key=key)
        log_metrics(RekognitionCalls=calls, CacheHits=int(cache_hit))
        return

    elapsed_ms = round((time.perf_counter() - started) * 1000)
    log_json("image_processed", bucket=bucket, key=key, status=result["status"],
             rules=sorted({f["rule"] for f in result["findings"]}),
             width=prepared["original_size"][0], height=prepared["original_size"][1],
             image_format=prepared["format"], text_line_count=len(data["lines"]),
             cache_hit=cache_hit, processing_ms=elapsed_ms,
             numpy_version=np.__version__, pillow_version=pillow_version)
    log_metrics(ImagesProcessed=1, ProcessingMs=elapsed_ms, RekognitionCalls=calls,
                CacheHits=1 if cache_hit else 0,
                FixApplied=int(result["fix"]["state"] in {"FIXED", "PARTIAL"}),
                FixSucceeded=int(result["fix"]["state"] == "FIXED"),
                ResultPass=int(result["status"] == "PASS"), ResultWarn=int(result["status"] == "WARN"),
                ResultFail=int(result["status"] == "FAIL"))


def lambda_handler(event, context):
    """Trả các ID cần thử lại khi lô chỉ lỗi một phần."""
    failures = []
    records = event["Records"]
    for record in records:
        message_id = record.get("messageId")
        receive_count = int((record.get("attributes") or {}).get("ApproximateReceiveCount", "1"))
        try:
            body = json.loads(record.get("body", "{}"))

            # S3 gửi tin thử riêng khi bật thông báo cho bucket.
            if body.get("Event") == "s3:TestEvent":
                log_json("s3_test_event_ignored", message_id=message_id)
                continue

            s3_records = body.get("Records")
            if not isinstance(s3_records, list) or not s3_records:
                raise ValueError("SQS message khong co S3 Records hop le")

            for s3_record in s3_records:
                process_s3_record(s3_record, receive_count)
        except Exception as exc:
            log_json(
                "sqs_record_failed",
                message_id=message_id,
                receive_count=receive_count,
                error_type=type(exc).__name__,
                **({"aws_error": exc.response["Error"]["Code"]} if isinstance(exc, ClientError) else {}),
            )
            if not message_id:
                raise
            failures.append({"itemIdentifier": message_id})

    # BatchSize=1: báo lỗi invocation để metric AWS/Lambda Errors cũng tăng.
    # Nếu sau này tăng batch size, tin thành công vẫn được xác nhận ở lô lỗi một phần.
    if failures and len(failures) == len(records):
        raise RuntimeError("Không xử lý được tin nào trong lô SQS")
    return {"batchItemFailures": failures}
