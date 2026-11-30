"""Phản hồi JSON của hai endpoint phiên."""

import json
import re

SUBJECT = re.compile(r"[A-Za-z0-9_-]{1,128}")


def session_owner(event):
    """Đọc sub từ access token mà JWT authorizer của API Gateway đã xác thực."""
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
        subject = claims["sub"]
        if claims["token_use"] == "access" and isinstance(subject, str) and SUBJECT.fullmatch(subject):
            return subject
    except (KeyError, TypeError):
        pass
    return None


def response(status, body):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
        "body": json.dumps(body, ensure_ascii=False, allow_nan=False),
    }
