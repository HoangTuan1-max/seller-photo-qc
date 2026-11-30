"""Đổi tên lô, đổi tên hoặc xóa ảnh sau khi Lambda xác minh chủ phiên."""

import base64
import json
import re

from botocore.exceptions import BotoCoreError, ClientError

from session_api import response

IMAGE_ID = re.compile(r"i[1-9]")
CHECKED = {"PASS", "WARN", "FAIL", "ERROR"}


def read_name(event, field):
    body = event.get("body")
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body, validate=True)
    data = json.loads(body)
    name = data.get(field) if isinstance(data, dict) else None
    if not isinstance(name, str):
        raise ValueError("Missing name")
    name = name.strip()
    if not name or len(name.encode("utf-8")) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Invalid name")
    return name


def rename_batch(event, meta, now, table):
    try:
        name = read_name(event, "batchName")
    except (TypeError, ValueError, UnicodeError):
        return response(400, {"message": "Tên lô cần từ 1 đến 255 byte và không chứa ký tự điều khiển."})
    try:
        table.update_item(
            Key={"PK": meta["PK"], "SK": "META"},
            UpdateExpression="SET #name = :name",
            ConditionExpression="#owner = :owner AND (attribute_not_exists(#ttl) OR #ttl > :now)",
            ExpressionAttributeNames={"#name": "batchName", "#owner": "owner", "#ttl": "ttl"},
            ExpressionAttributeValues={":name": name, ":owner": meta["owner"], ":now": int(now.timestamp())},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return response(404, {"message": "Không tìm thấy phiên."})
        raise
    return response(200, {"batchName": name})


def save_list(table, meta, images, now, pending=None):
    names = {"#images": "images", "#count": "imageCount", "#owner": "owner", "#ttl": "ttl"}
    values = {":images": images, ":count": len(images), ":old": meta["images"], ":owner": meta["owner"],
              ":now": int(now.timestamp())}
    update = "SET #images = :images, #count = :count"
    if pending:
        names["#pending"] = "pendingDeletes"
        values[":pending"] = {pending}
        update += " ADD #pending :pending"
    try:
        table.update_item(Key={"PK": meta["PK"], "SK": "META"}, UpdateExpression=update,
                          ConditionExpression="#owner = :owner AND #images = :old AND "
                                              "(attribute_not_exists(#ttl) OR #ttl > :now)",
                          ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def remove_media(s3, table, bucket, meta, image_id):
    session_id = meta["PK"].removeprefix("SESSION#")
    stem = f"{meta['owner']}/{session_id}/{image_id}"
    keys = [f"uploads/{stem}.jpg", f"uploads/{stem}.png"]
    paginator = s3.get_paginator("list_objects_v2")
    for folder in ("fixed", "thumbs"):
        prefix = f"{folder}/{stem}/"
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            keys.extend(item["Key"] for item in page.get("Contents", []) if item["Key"].startswith(prefix))
    for offset in range(0, len(keys), 1000):
        deleted = s3.delete_objects(Bucket=bucket,
                                    Delete={"Objects": [{"Key": key} for key in keys[offset:offset + 1000]],
                                            "Quiet": True})
        if deleted.get("Errors"):
            return False
    table.delete_item(Key={"PK": meta["PK"], "SK": f"IMG#{image_id}"})
    try:
        table.update_item(Key={"PK": meta["PK"], "SK": "META"},
                          UpdateExpression="DELETE #pending :image", ConditionExpression="#owner = :owner",
                          ExpressionAttributeNames={"#pending": "pendingDeletes", "#owner": "owner"},
                          ExpressionAttributeValues={":image": {image_id}, ":owner": meta["owner"]})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    return True


def mutate_image(event, method, meta, records, now, table, s3, bucket):
    image_id = (event.get("pathParameters") or {}).get("imageId", "")
    if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
        return response(404, {"message": "Không tìm thấy ảnh trong lô."})
    current = next((image for image in meta["images"] if image["imageId"] == image_id), None)
    retry_delete = method == "DELETE" and image_id in (meta.get("pendingDeletes") or set())
    if current is None and not retry_delete:
        if method == "DELETE":
            return response(200, {"imageId": image_id, "cleanupPending": False})
        return response(404, {"message": "Không tìm thấy ảnh trong lô."})
    if current is not None and records.get(image_id, {}).get("status") not in CHECKED:
        return response(409, {"message": "Chờ kiểm ảnh xong rồi thử lại."})
    conflict = {"message": "Lô ảnh vừa được cập nhật. Tải lại kết quả rồi thử lại."}
    if method == "PATCH":
        try:
            name = read_name(event, "fileName")
        except (TypeError, ValueError, UnicodeError):
            return response(400, {"message": "Tên ảnh cần từ 1 đến 255 byte và không chứa ký tự điều khiển."})
        images = [{**image, "fileName": name} if image["imageId"] == image_id else image for image in meta["images"]]
        if not save_list(table, meta, images, now):
            return response(409, conflict)
        return response(200, {"imageId": image_id, "fileName": name})

    images = [image for image in meta["images"] if image["imageId"] != image_id]
    if current is not None and not save_list(table, meta, images, now, pending=image_id):
        return response(409, conflict)
    try:
        cleaned = remove_media(s3, table, bucket, meta, image_id)
    except (ClientError, BotoCoreError):
        cleaned = False  # Đã bỏ khỏi lô; trạng thái dọn được giữ để có thể thử lại.
    return response(200 if cleaned else 202, {"imageId": image_id, "cleanupPending": not cleaned})
