import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config

import app as worker
from create_session import app as create
from get_session import app as get
from test_app import FakeDynamo, FakeRekognition, FakeS3, event


class SessionTable:
    def __init__(self, db):
        self.db = db
        self.calls = []
        self.page_size = 10

    def Table(self, name):
        assert name == worker.TABLE_NAME
        return self

    def put_item(self, Item, ConditionExpression):
        assert ConditionExpression == "attribute_not_exists(PK)"
        assert (Item["PK"], "META") not in self.db.items
        serializer = TypeSerializer()
        self.db.put_item(worker.TABLE_NAME, {k: serializer.serialize(v) for k, v in Item.items()})

    def query(self, KeyConditionExpression, ExpressionAttributeValues, ConsistentRead,
              ScanIndexForward, ExclusiveStartKey=None):
        self.calls.append(ExclusiveStartKey)
        assert KeyConditionExpression == "PK = :pk" and ConsistentRead and not ScanIndexForward
        pk = ExpressionAttributeValues[":pk"]
        rows = sorted((key for key in self.db.items if key[0] == pk), reverse=True)
        if ExclusiveStartKey is not None:
            rows = rows[rows.index((pk, ExclusiveStartKey["SK"])) + 1:]
        decoder = TypeDeserializer()
        page = {"Items": [{k: decoder.deserialize(v) for k, v in self.db.items[key].items()}
                          for key in rows[:self.page_size]]}
        if len(rows) > self.page_size:
            page["LastEvaluatedKey"] = {"PK": pk, "SK": rows[self.page_size - 1][1]}
        return page


@pytest.fixture
def services(monkeypatch):
    db, incoming, rek = FakeDynamo(), FakeS3(), FakeRekognition()
    table = SessionTable(db)
    signer = boto3.client(
        "s3", region_name="ap-southeast-2", endpoint_url="https://s3.ap-southeast-2.amazonaws.com",
        aws_access_key_id="LOCALTESTONLY", aws_secret_access_key="dummy",
        aws_session_token="dummy-session",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )
    monkeypatch.setenv("IMAGES_BUCKET", "spqc-example-images")
    monkeypatch.setenv("TABLE_NAME", worker.TABLE_NAME)
    monkeypatch.setattr(create, "s3", signer)
    monkeypatch.setattr(get, "s3", signer)
    monkeypatch.setattr(create, "dynamodb", table)
    monkeypatch.setattr(get, "dynamodb", table)
    monkeypatch.setattr(worker, "dynamodb", db)
    monkeypatch.setattr(worker, "s3", incoming)
    monkeypatch.setattr(worker, "rekognition", rek)
    return table, incoming, rek


def auth(sub="test", token_use="access"):
    return {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub, "token_use": token_use}}}}}


def call_post(body, *, encoded=False):
    raw = json.dumps(body)
    if encoded:
        raw = base64.b64encode(raw.encode()).decode()
    return create.lambda_handler({"body": raw, "isBase64Encoded": encoded, **auth()}, None)


def call_get(session, sub="test"):
    return get.lambda_handler({"pathParameters": {"id": session}, **auth(sub)}, None)


JPEG = {"name": "Ảnh bìa.jpg", "type": "image/jpeg", "size": 100}
PNG = {"name": "ảnh phụ.png", "type": "image/png", "size": 100}


@pytest.mark.parametrize("payload", [
    [], {}, {"files": []}, {"files": [JPEG] * 10}, {"files": [None]},
    {"files": [{**JPEG, "type": []}]}, {"files": [{**JPEG, "type": "image/webp"}]},
    {"files": [{**JPEG, "size": True}]}, {"files": [{**JPEG, "size": 0}]},
    {"files": [{**JPEG, "size": 5 * 1024 * 1024 + 1}]}, {"files": [{**JPEG, "name": "\ud800"}]},
    {"files": [{**JPEG, "name": " \t "}]}, {"files": [{**JPEG, "name": "a" * 256}]},
    {"files": [JPEG], "coverIndex": True}, {"files": [JPEG], "coverIndex": 1},
    {"files": [JPEG], "ratio": []}, {"files": [JPEG], "category": "unknown"},
])
def test_invalid_input_does_not_create_meta(services, payload):
    assert call_post(payload)["statusCode"] == 400
    assert services[0].db.puts == []


@pytest.mark.parametrize("event", [{"body": "{"}, {"body": "%%%", "isBase64Encoded": True}, {}])
def test_invalid_body(services, event):
    assert create.lambda_handler({**event, **auth()}, None)["statusCode"] == 400
    assert services[0].db.puts == []


@pytest.mark.parametrize("claims", [{}, auth(token_use="id"), auth(sub="a/b"), auth(sub=None)])
def test_api_requires_valid_access_claims(services, claims):
    assert create.lambda_handler({"body": json.dumps({"files": [JPEG]}), **claims}, None)["statusCode"] == 401
    assert get.lambda_handler({"pathParameters": {"id": "sample"}, **claims}, None)["statusCode"] == 401
    assert services[0].db.puts == [] and services[0].calls == []


def test_create_meta_and_signed_fields(services, monkeypatch):
    now = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("botocore.auth.get_current_datetime", lambda: now)
    monkeypatch.setattr("botocore.signers.get_current_datetime", lambda: now)
    response = call_post(
        {"files": [{**JPEG, "size": 5 * 1024 * 1024}, PNG], "category": "fashion",
         "coverIndex": 1, "ratio": "3:4", "owner": "caller-supplied"},
        encoded=True,
    )
    assert response["statusCode"] == 201 and response["headers"]["cache-control"] == "no-store"
    created = json.loads(response["body"])
    session = created["sessionId"]
    for upload, file, ext in zip(created["uploads"], (JPEG, PNG), (".jpg", ".png"), strict=True):
        assert upload["url"] == "https://spqc-example-images.s3.ap-southeast-2.amazonaws.com/"
        fields = upload["fields"]
        key = f"uploads/test/{session}/{upload['imageId']}{ext}"
        assert fields["key"] == key and fields["Content-Type"] == file["type"]
        policy = json.loads(base64.b64decode(fields["policy"]))
        assert {"key": key} in policy["conditions"]
        assert {"bucket": "spqc-example-images"} in policy["conditions"]
        assert {"Content-Type": file["type"]} in policy["conditions"]
        assert ["content-length-range", 1, 5 * 1024 * 1024] in policy["conditions"]
        signing = datetime.strptime(fields["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        expires = datetime.fromisoformat(policy["expiration"])
        assert (expires - signing).total_seconds() == 300
    item = services[0].db.items[(f"SESSION#{session}", "META")]
    assert item["owner"] == {"S": "test"}
    assert item["coverImageId"] == {"S": "i2"} and item["ratio"] == {"S": "3:4"}


def test_post_upload_worker_and_get(services):
    table, incoming, rek = services
    created = json.loads(call_post({"files": [JPEG, {**JPEG, "name": "ảnh lỗi.jpg"}, JPEG]})["body"])
    session = created["sessionId"]
    assert json.loads(call_get(session)["body"])["done"] == 0
    original = Path("tools/sample.jpg").read_bytes()
    for upload, content in zip(created["uploads"], [original, b"invalid image", original], strict=True):
        key = upload["fields"]["key"]
        incoming.objects[key] = content
        assert worker.lambda_handler(event(key), None) == {"batchItemFailures": []}
    table.page_size = 1
    response = call_get(session)
    data = json.loads(response["body"])
    assert data["status"] == "DONE" and data["done"] == data["imageCount"] == 3
    assert [img["imageId"] for img in data["images"]] == ["i1", "i2", "i3"]
    assert data["summary"] == {"PASS": 0, "WARN": 2, "FAIL": 0, "ERROR": 1, "PENDING": 0}
    first, broken, duplicate = data["images"]
    assert first["role"] == "COVER" and first["fileName"] == JPEG["name"]
    assert broken["status"] == "ERROR" and broken["reason"] == "invalid_image"
    assert duplicate["rekognition"]["cacheHit"] is True
    assert rek.calls == ["DetectText", "DetectModerationLabels"]
    assert any(f["rule"] == "R11" and f["images"] == ["i1", "i3"] for f in data["batchFindings"])
    assert table.calls[-4:] == [None, {"PK": f"SESSION#{session}", "SK": "META"},
                               {"PK": f"SESSION#{session}", "SK": "IMG#i3"},
                               {"PK": f"SESSION#{session}", "SK": "IMG#i2"}]


def test_missing_images_after_two_minutes_and_owner_check(services):
    table = services[0]
    session = json.loads(call_post({"files": [JPEG, PNG]})["body"])["sessionId"]
    initial = json.loads(call_get(session)["body"])
    assert initial["status"] == "PROCESSING" and initial["done"] == 0
    assert initial["missingImages"] == [] and initial["summary"]["PENDING"] == 2
    assert initial["batchFindings"] == []
    stored = table.db.items[(f"SESSION#{session}", "META")]
    stored["createdAt"]["S"] = (datetime.now(timezone.utc) - timedelta(seconds=121)).isoformat()
    assert json.loads(call_get(session)["body"])["missingImages"] == [
        {"imageId": "i1", "fileName": JPEG["name"]}, {"imageId": "i2", "fileName": PNG["name"]},
    ]
    assert call_get(session, sub="other") == call_get("no-such-session", sub="other")
    assert call_get("bad/path")["statusCode"] == 404
    stored["ttl"] = {"N": "1"}
    assert call_get(session)["statusCode"] == 404


def test_expired_and_unreadable_records(services):
    table, incoming, _ = services
    created = json.loads(call_post({"files": [JPEG, JPEG]})["body"])
    original = Path("tools/sample.jpg").read_bytes()
    for upload in created["uploads"]:
        key = upload["fields"]["key"]
        incoming.objects[key] = original
        worker.lambda_handler(event(key), None)
    pk = "SESSION#" + created["sessionId"]
    table.db.items[(pk, "IMG#i1")]["ttl"] = {"N": "1"}
    table.db.items[(pk, "IMG#i2")]["result"] = {"S": "broken JSON"}
    data = json.loads(call_get(created["sessionId"])["body"])
    assert data["status"] == "PROCESSING" and data["done"] == 1
    assert [img["status"] for img in data["images"]] == ["PENDING", "ERROR"]
    assert data["images"][1]["reason"] == "result_unreadable"
    assert data["batchFindings"] == []
    first = table.db.items[(pk, "IMG#i1")]
    first["ttl"] = {"N": str(int(datetime.now(timezone.utc).timestamp()) + 3600)}
    payload = json.loads(first["result"]["S"])
    payload["metrics"]["fill"] = 0.30
    first["result"]["S"] = json.dumps(payload)
    complete = json.loads(call_get(created["sessionId"])["body"])
    assert complete["status"] == "DONE"
    assert [f["level"] for f in complete["batchFindings"] if f["rule"] == "R08"] == ["WARN"]
