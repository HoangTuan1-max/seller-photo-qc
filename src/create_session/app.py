"""POST /sessions: xác thực khai báo ảnh, tạo META và ký POST lên S3."""

import base64
import json
import os
import time
from datetime import datetime, timezone
from uuid import uuid4

import boto3
from botocore.config import Config

from session_api import response, session_owner

MAX_IMAGES = 9
MAX_BYTES = 5 * 1024 * 1024
UPLOAD_TTL = 300
SESSION_TTL = 7 * 86400
EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png"}

region = os.environ.get("AWS_REGION", "ap-southeast-2")
s3 = boto3.client("s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
dynamodb = boto3.resource("dynamodb", region_name=region)


def read_request(event):
    raw = event.get("body")
    if not isinstance(raw, str):
        raise ValueError("Cần gửi nội dung JSON.")
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw, validate=True).decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Nội dung phải là một đối tượng JSON.")
    return data


def validate(data):
    files = data.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_IMAGES:
        raise ValueError("Chọn từ 1 đến 9 ảnh.")
    ratio = data.get("ratio", "1:1")
    if ratio not in ("1:1", "3:4"):
        raise ValueError("Tỉ lệ phải là 1:1 hoặc 3:4.")
    category = data.get("category", "general")
    if category not in ("general", "fashion"):
        raise ValueError("Ngành phải là general hoặc fashion.")
    cover = data.get("coverIndex", 0)
    if type(cover) is not int or not 0 <= cover < len(files):
        raise ValueError("Vị trí ảnh bìa không hợp lệ.")

    for index, file in enumerate(files, 1):
        if not isinstance(file, dict):
            raise ValueError(f"Ảnh {index} thiếu thông tin file.")
        name, content_type, size = file.get("name"), file.get("type"), file.get("size")
        if (not isinstance(name, str) or not name.strip() or len(name.encode("utf-8")) > 255
                or any(ord(ch) < 32 for ch in name)):
            raise ValueError(f"Tên file ảnh {index} không hợp lệ.")
        if content_type not in ("image/jpeg", "image/png"):
            raise ValueError(f"Ảnh {index} phải là JPEG hoặc PNG.")
        if type(size) is not int or not 1 <= size <= MAX_BYTES:
            raise ValueError(f"Ảnh {index} phải có dung lượng từ 1 byte đến 5 MB.")
    return files, ratio, category, cover


def lambda_handler(event, context):
    owner = session_owner(event)
    if owner is None:
        return response(401, {"message": "Cần đăng nhập để tạo phiên."})
    try:
        files, ratio, category, cover = validate(read_request(event))
    except (json.JSONDecodeError, UnicodeError):
        return response(400, {"message": "Nội dung JSON hoặc tên file không hợp lệ."})
    except ValueError as exc:
        return response(400, {"message": str(exc)})

    bucket = os.environ["IMAGES_BUCKET"]
    session_id = uuid4().hex
    images, uploads = [], []
    for index, file in enumerate(files, 1):
        image_id = f"i{index}"
        content_type = file["type"]
        key = f"uploads/{owner}/{session_id}/{image_id}{EXTENSIONS[content_type]}"
        signing = s3.generate_presigned_post(
            Bucket=bucket, Key=key, Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, MAX_BYTES]],
            ExpiresIn=UPLOAD_TTL,
        )
        images.append({"imageId": image_id, "fileName": file["name"]})
        uploads.append({"imageId": image_id, "url": signing["url"], "fields": signing["fields"]})

    now = int(time.time())
    dynamodb.Table(os.environ["TABLE_NAME"]).put_item(
        Item={
            "PK": f"SESSION#{session_id}", "SK": "META", "owner": owner,
            "createdAt": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
            "imageCount": len(images), "images": images, "coverImageId": images[cover]["imageId"],
            "category": category, "ratio": ratio, "ttl": now + SESSION_TTL,
        },
        ConditionExpression="attribute_not_exists(PK)",
    )
    return response(201, {"sessionId": session_id, "uploads": uploads})
