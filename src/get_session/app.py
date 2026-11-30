"""GET /sessions/{id}: tiến độ, kết quả ảnh và phát hiện cả lô."""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from check_image.batch_rules import batch_findings
from get_session.mutations import IMAGE_ID, mutate_image, rename_batch
from session_api import response, session_owner

SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
FINAL_STATUSES = ("PASS", "WARN", "FAIL", "ERROR")
MISSING_AFTER_SECONDS = 120
MEDIA_DIGEST = re.compile(r"[a-f0-9]{64}")
ORIGINAL_FILE = re.compile(r"(i[1-9])\.(?:jpg|png)")
DOWNLOAD_TTL = 300
ORIGINAL_TTL = 86400

with (Path(__file__).resolve().parents[1] / "check_image" / "rules_shopee.json").open(
    encoding="utf-8",
) as file:
    RULES = json.load(file)

region = os.environ.get("AWS_REGION", "ap-southeast-2")
dynamodb = boto3.resource("dynamodb", region_name=region)
s3 = boto3.client("s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))


def load_session(session_id, owner, now):
    table = dynamodb.Table(os.environ["TABLE_NAME"])
    query = {
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": f"SESSION#{session_id}"},
        # META đứng trước IMG# khi đọc ngược SK. Xác minh chủ phiên ngay ở trang đầu.
        "ScanIndexForward": False,
        "ConsistentRead": True,
    }
    page = table.query(**query)
    records = page.get("Items", [])
    meta = next((item for item in records if item["SK"] == "META"), None)
    if meta is None or meta.get("owner") != owner or not active(meta, now):
        return None, {}

    while page.get("LastEvaluatedKey"):
        page = table.query(**query, ExclusiveStartKey=page["LastEvaluatedKey"])
        records.extend(page.get("Items", []))
    return meta, {
        item["SK"][4:]: item for item in records
        if item["SK"].startswith("IMG#") and active(item, now)
    }


def active(item, now):
    ttl = item.get("ttl")
    return ttl is None or ttl > now.timestamp()


def older_than_poll_limit(meta, now):
    try:
        created_at = datetime.fromisoformat(meta.get("createdAt", ""))
        return (now - created_at).total_seconds() >= MISSING_AFTER_SECONDS
    except (TypeError, ValueError):
        return False


def image_result(image, meta, record):
    image_id = image["imageId"]
    info = {"imageId": image_id, "fileName": image["fileName"],
            "role": "COVER" if image_id == meta.get("coverImageId") else "OTHER"}
    if record is None or record.get("status") not in FINAL_STATUSES:
        return {**info, "status": "PENDING", "findings": [], "metrics": None}
    try:
        result = json.loads(record["result"])
        if not isinstance(result, dict) or result.get("status") != record["status"]:
            raise ValueError("IMG# and result disagree")
    except (KeyError, TypeError, ValueError):
        return {**info, "status": "ERROR", "reason": "result_unreadable",
                "message": "Không đọc được kết quả ảnh. Hãy tạo phiên mới để thử lại.",
                "findings": [], "metrics": None}
    return {**result, **info}


def signed_media(key, now, *deadlines, **options):
    timestamp = now.timestamp()
    latest = timestamp + DOWNLOAD_TTL
    expiry = min([latest, *(float(value or latest) for value in deadlines)])
    return s3.generate_presigned_url(
        "get_object", Params={"Bucket": os.environ["IMAGES_BUCKET"], "Key": key, **options},
        ExpiresIn=max(1, int(expiry - timestamp)),
    )


def add_download(image, owner, session_id, meta, record, now):
    digest = image.pop("fixedDigest", None)
    image_id = image["imageId"]
    if not (isinstance(digest, str) and MEDIA_DIGEST.fullmatch(digest) and IMAGE_ID.fullmatch(image_id)
            and (image.get("fix") or {}).get("state") in ("FIXED", "PARTIAL")):
        return
    image["downloadUrl"] = signed_media(
        f"fixed/{owner}/{session_id}/{image_id}/{digest}.jpg", now, meta.get("ttl"), record.get("ttl"),
        ResponseContentDisposition=f'attachment; filename="seller-photo-qc-{image_id}-da-sua.jpg"',
    )


def legacy_previews(prefix, meta, now):
    try:
        created = datetime.fromisoformat(meta["createdAt"])
        # Upload bằng link 5 phút. Hết khoảng giữ ảnh gốc thì không cần hỏi S3.
        if (now - created).total_seconds() >= ORIGINAL_TTL + DOWNLOAD_TTL:
            return {}
    except (KeyError, TypeError, ValueError):
        return {}
    try:
        page = s3.list_objects_v2(Bucket=os.environ["IMAGES_BUCKET"], Prefix=prefix, MaxKeys=18)
    except (BotoCoreError, ClientError):
        return {}  # Thất bại khi xem trước không chặn kết quả QC.
    available = {}
    for item in page.get("Contents", []):
        key = item["Key"]
        match = ORIGINAL_FILE.fullmatch(key.removeprefix(prefix)) if key.startswith(prefix) else None
        if match is None:
            continue
        image_id = match[1]
        expiry = item["LastModified"].timestamp() + ORIGINAL_TTL
        if expiry > now.timestamp() and (image_id not in available or expiry > available[image_id][1]):
            available[image_id] = (key, expiry)
    return available


def lambda_handler(event, context):
    owner = session_owner(event)
    if owner is None:
        return response(401, {"message": "Cần đăng nhập để xem kết quả."})
    not_found = {"message": "Không tìm thấy phiên."}
    session_id = (event.get("pathParameters") or {}).get("id")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return response(404, not_found)

    now = datetime.now(timezone.utc)
    meta, records = load_session(session_id, owner, now)
    if meta is None:
        return response(404, not_found)

    method = ((event.get("requestContext") or {}).get("http") or {}).get("method", "GET")
    if method in ("PATCH", "DELETE"):
        table = dynamodb.Table(os.environ["TABLE_NAME"])
        if method == "PATCH" and "imageId" not in event["pathParameters"]:
            return rename_batch(event, meta, now, table)
        return mutate_image(event, method, meta, records, now, table, s3, os.environ["IMAGES_BUCKET"])

    params = event.get("queryStringParameters") or {}
    wants_previews = params.get("previews") == "1"
    wants_original = params.get("original")
    missing_previews = []
    summary = dict.fromkeys((*FINAL_STATUSES, "PENDING"), 0)
    images, for_batch = [], []
    for image in meta["images"]:
        record = records.get(image["imageId"])
        result = image_result(image, meta, record)
        add_download(result, owner, session_id, meta, record, now)
        digest = result.pop("thumbnailDigest", None)
        image_id = result["imageId"]
        if wants_previews and result["status"] in ("PASS", "WARN", "FAIL") and IMAGE_ID.fullmatch(image_id):
            if isinstance(digest, str) and MEDIA_DIGEST.fullmatch(digest):
                result["previewUrl"] = signed_media(f"thumbs/{owner}/{session_id}/{image_id}/{digest}.jpg",
                                                    now, meta.get("ttl"), record.get("ttl"))
            else:
                missing_previews.append(result)
        summary[result["status"]] += 1
        images.append(result)
        # dHash chỉ cần trong lúc so ảnh. Bỏ hash của ảnh lỗi hoặc chưa hoàn tất.
        for_batch.append({**result, "dhash": record.get("dhash")
                          if result["status"] in ("PASS", "WARN", "FAIL") else None})

    done = len(images) - summary["PENDING"]
    complete = done == len(images)
    original = next((image for image in images if image["imageId"] == wants_original
                     and image["status"] in ("PASS", "WARN", "FAIL")), None)
    if (complete and missing_previews) or original is not None:
        legacy = legacy_previews(f"uploads/{owner}/{session_id}/", meta, now)
        for result in missing_previews if complete else []:
            image_id = result["imageId"]
            if image_id in legacy:
                key, expiry = legacy[image_id]
                result["previewUrl"] = signed_media(key, now, meta.get("ttl"), records[image_id].get("ttl"), expiry)
        if original is not None and wants_original in legacy:
            key, expiry = legacy[wants_original]
            original["originalUrl"] = signed_media(key, now, meta.get("ttl"), records[wants_original].get("ttl"), expiry)
    missing = []
    if summary["PENDING"] and older_than_poll_limit(meta, now):
        missing = [{"imageId": i["imageId"], "fileName": i["fileName"]}
                   for i in images if i["status"] == "PENDING"]
    return response(200, {
        "sessionId": session_id, "batchName": meta.get("batchName"), "status": "DONE" if complete else "PROCESSING",
        "done": done, "imageCount": len(images), "summary": summary,
        "batchFindings": batch_findings(for_batch, RULES) if complete else [],
        "images": images, "missingImages": missing,
        "coverRemoved": bool(meta.get("coverImageId")) and not any(img["role"] == "COVER" for img in images),
        "pendingDeletes": sorted(meta.get("pendingDeletes") or []),
    })
