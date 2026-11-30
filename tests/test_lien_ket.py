"""Liên kết giữa lát 1, 2, 3 trên moto (S3, SQS, DynamoDB mô phỏng sát AWS), không gọi AWS thật.

Luồng: POST /sessions (lát 3) -> tải ảnh bằng presigned POST lên S3 -> S3 gửi thông báo vào SQS
(lát 1) -> check_image xử lý đúng tin SQS đó (lát 2) -> GET /sessions/{id} (lát 3).
Chỉ Rekognition là giả vì moto không đọc chữ thật.
Phần cuối kiểm tĩnh các chỗ nối trong template.yaml.
"""

import base64
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
import requests
import yaml
from botocore.config import Config
from botocore.exceptions import ClientError
from moto import mock_aws
from PIL import Image

import app as worker
from create_session import app as create
from get_session import app as get
from get_session.mutations import save_list
from synth import needs_font
from test_app import FakeRekognition, jpeg, product_with_phone

REGION, BUCKET, TABLE = "ap-southeast-2", "spqc-images-123456789012", "spqc-Table-LIENKET"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        sqs = boto3.client("sqs", region_name=REGION)
        queue = sqs.create_queue(QueueName="spqc-ImageQueue")["QueueUrl"]
        queue_arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        # Giống NotificationConfiguration của ImagesBucket trong template.yaml (lát 1)
        s3.put_bucket_notification_configuration(Bucket=BUCKET, NotificationConfiguration={
            "QueueConfigurations": [{"QueueArn": queue_arn, "Events": ["s3:ObjectCreated:*"],
                                     "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "uploads/"}]}}}]})
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(TableName=TABLE, BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                               {"AttributeName": "SK", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                                    {"AttributeName": "SK", "KeyType": "RANGE"}])

        monkeypatch.setenv("TABLE_NAME", TABLE)
        monkeypatch.setenv("IMAGES_BUCKET", BUCKET)
        # Client giống lúc chạy thật: lát 3 ký URL bằng endpoint S3 theo vùng, kiểu virtual-hosted.
        monkeypatch.setattr(create, "s3", boto3.client(
            "s3", region_name=REGION, endpoint_url=f"https://s3.{REGION}.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"})))
        monkeypatch.setattr(get, "s3", create.s3)
        monkeypatch.setattr(create, "dynamodb", boto3.resource("dynamodb", region_name=REGION))
        monkeypatch.setattr(get, "dynamodb", boto3.resource("dynamodb", region_name=REGION))
        monkeypatch.setattr(worker, "TABLE_NAME", TABLE)
        monkeypatch.setattr(worker, "s3", boto3.client("s3", region_name=REGION))
        monkeypatch.setattr(worker, "dynamodb", ddb)
        rek = FakeRekognition()
        monkeypatch.setattr(worker, "rekognition", rek)
        yield type("Env", (), {"s3": s3, "sqs": sqs, "queue": queue, "ddb": ddb, "rek": rek})()


def auth(sub="test"):
    """Ngữ cảnh mà JWT authorizer của API Gateway gắn vào event."""
    return {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub, "token_use": "access"}}}}}


def post_session(files, sub="test", **extra):
    res = create.lambda_handler({"body": json.dumps({"files": files, **extra}), **auth(sub)}, None)
    assert res["statusCode"] == 201, res["body"]
    return json.loads(res["body"])


def get_session(session_id, sub="test", previews=False, original=None):
    event = {"pathParameters": {"id": session_id}, **auth(sub)}
    event["queryStringParameters"] = {"previews": "1" if previews else "0", "original": original}
    res = get.lambda_handler(event, None)
    return res["statusCode"], json.loads(res["body"])


def change_image(session_id, image_id, method, data=None, sub="test"):
    event = {"pathParameters": {"id": session_id, "imageId": image_id}, **auth(sub)}
    event["requestContext"]["http"] = {"method": method}
    if data is not None:
        event["body"] = json.dumps(data)
    result = get.lambda_handler(event, None)
    return result["statusCode"], json.loads(result["body"])


def upload(item, data, content_type="image/jpeg"):
    """Tải lên đúng như trình duyệt: các trường đã ký trước, file sau cùng."""
    res = requests.post(item["url"], data=item["fields"],
                        files={"file": ("anh", data, content_type)}, timeout=10)
    assert res.status_code in (200, 201, 204), res.text


def drain_queue(env):
    """Đưa từng tin SQS thật (do S3 sinh) cho check_image như event source mapping của Lambda."""
    handled = 0
    while True:
        got = env.sqs.receive_message(QueueUrl=env.queue, MaxNumberOfMessages=10,
                                      AttributeNames=["ApproximateReceiveCount"]).get("Messages", [])
        if not got:
            return handled
        for msg in got:
            event = {"Records": [{"messageId": msg["MessageId"], "body": msg["Body"],
                                  "attributes": {"ApproximateReceiveCount":
                                                 msg["Attributes"]["ApproximateReceiveCount"]}}]}
            assert worker.lambda_handler(event, None) == {"batchItemFailures": []}
            env.sqs.delete_message(QueueUrl=env.queue, ReceiptHandle=msg["ReceiptHandle"])
            handled += 1


# ---------------------------------------------------------------- luồng đầu-cuối
@needs_font
def test_post_tai_anh_s3_sqs_check_image_get(aws):
    im, line = product_with_phone()          # SĐT chèn ở góc: R09 Lỗi; sản phẩm 24%: R08
    aws.rek.lines = [line]
    data = jpeg(im)
    files = [{"name": "Ảnh bìa.jpg", "type": "image/jpeg", "size": len(data)},
             {"name": "ảnh trùng.jpg", "type": "image/jpeg", "size": len(data)}]
    body = post_session(files, coverIndex=0, ratio="1:1")
    session_id, uploads = body["sessionId"], body["uploads"]

    # Hợp đồng khóa ảnh: lát 3 tạo, lát 1 lọc tiền tố, lát 2 tách khóa.
    for item in uploads:
        key = item["fields"]["key"]
        assert key.startswith("uploads/test/" + session_id + "/")
        assert worker.parse_key(key) == ("test", session_id, item["imageId"])
        policy = json.loads(base64.b64decode(item["fields"]["policy"]))
        assert ["content-length-range", 1, 5 * 1024 * 1024] in policy["conditions"]
        assert {"Content-Type": "image/jpeg"} in policy["conditions"]

    status, before = get_session(session_id)
    assert status == 200 and before["status"] == "PROCESSING" and before["done"] == 0

    for item in uploads:
        upload(item, data)
    assert drain_queue(aws) >= 2                 # có thể kèm tin s3:TestEvent, check_image bỏ qua

    status, after = get_session(session_id)
    assert status == 200 and after["status"] == "DONE" and after["done"] == 2
    first, second = after["images"]
    assert first["role"] == "COVER" and first["fileName"] == "Ảnh bìa.jpg"
    assert second["role"] == "OTHER" and second["fileName"] == "ảnh trùng.jpg"
    assert ("R09", "FAIL") in {(f["rule"], f["level"]) for f in first["findings"]}
    assert first["rekognition"]["cacheHit"] is False and second["rekognition"]["cacheHit"] is True
    assert len(aws.rek.calls) == 2                # ảnh thứ hai lấy từ cache, không gọi lại
    assert after["summary"]["FAIL"] == 2
    assert any(f["rule"] == "R11" for f in after["batchFindings"])   # hai ảnh giống hệt nhau
    assert any(f["rule"] == "R08" and f["level"] == "FAIL" for f in after["batchFindings"])  # 24% < 40%


def test_anh_hong_thanh_error_va_get_session_bao_dung(aws):
    body = post_session([{"name": "hong.png", "type": "image/png", "size": 20}])
    upload(body["uploads"][0], b"khong phai anh png", "image/png")
    drain_queue(aws)
    _, result = get_session(body["sessionId"])
    assert result["status"] == "DONE" and result["summary"]["ERROR"] == 1
    image = result["images"][0]
    assert image["status"] == "ERROR" and image["reason"] == "invalid_image" and image["message"]


def test_fixed_jpeg_round_trip_is_private_and_does_not_requeue(aws):
    im = Image.new("RGB", (1200, 900), "white")
    im.paste((50, 100, 150), (350, 225, 850, 675))
    data = jpeg(im)
    created = post_session([{"name": "product.jpg", "type": "image/jpeg", "size": len(data)}])
    upload(created["uploads"][0], data)
    assert drain_queue(aws) >= 1
    status, body = get_session(created["sessionId"])
    assert status == 200 and body["status"] == "DONE"
    [image] = body["images"]
    assert image["status"] == "WARN" and image["fix"]["state"] == "FIXED"
    assert "fixedDigest" not in image
    url = urlsplit(image["downloadUrl"])
    assert url.hostname == f"{BUCKET}.s3.{REGION}.amazonaws.com"
    assert url.path.startswith(f"/fixed/test/{created['sessionId']}/i1/")
    assert parse_qs(url.query)["X-Amz-Expires"] == ["300"]
    assert "attachment;" in parse_qs(url.query)["response-content-disposition"][0]
    response = requests.get(image["downloadUrl"], timeout=10)
    assert response.status_code == 200
    with Image.open(io.BytesIO(response.content)) as fixed:
        assert fixed.width == fixed.height and not fixed.getexif()
    assert get_session(created["sessionId"], sub="other-user")[0] == 404
    assert len(aws.rek.calls) == 2 and drain_queue(aws) == 0
    assert any(f["rule"] == "R08" and "Bản sửa" in f["advice"] for f in body["batchFindings"])


def test_preview_survives_removal_of_original_and_requires_owner(aws):
    image = Image.new("RGB", (640, 640), "white")
    image.paste((55, 95, 155), (35, 35, 605, 605))
    data = jpeg(image)
    created = post_session([{"name": "photo.jpg", "type": "image/jpeg", "size": len(data)}])
    signed = created["uploads"][0]
    upload(signed, data)
    assert drain_queue(aws) >= 1
    session_id = created["sessionId"]
    assert "previewUrl" not in get_session(session_id)[1]["images"][0]
    [full] = get_session(session_id, previews=True, original="i1")[1]["images"]
    assert urlsplit(full["originalUrl"]).path == "/" + signed["fields"]["key"]
    aws.s3.delete_object(Bucket=BUCKET, Key=signed["fields"]["key"])
    [result] = get_session(session_id, previews=True, original="i1")[1]["images"]
    assert "originalUrl" not in result
    assert "thumbnailDigest" not in result
    preview = urlsplit(result["previewUrl"])
    assert preview.hostname == f"{BUCKET}.s3.{REGION}.amazonaws.com"
    assert preview.path.startswith(f"/thumbs/test/{session_id}/i1/")
    assert parse_qs(preview.query)["X-Amz-Expires"] == ["300"]
    response = requests.get(result["previewUrl"], timeout=10)
    assert response.status_code == 200
    with Image.open(io.BytesIO(response.content)) as thumb:
        assert thumb.size == (160, 160) and not thumb.getexif()
    assert get_session(session_id, sub="other-user", previews=True)[0] == 404
    assert drain_queue(aws) == 0


def test_legacy_preview_only_points_to_existing_original(aws):
    data = jpeg(Image.new("RGB", (600, 600), "white"))
    created = post_session([{"name": "weird-name.png", "type": "image/jpeg", "size": len(data)}])
    session_id, [signed] = created["sessionId"], created["uploads"]
    upload(signed, data)
    drain_queue(aws)
    lookup = {"PK": {"S": f"SESSION#{session_id}"}, "SK": {"S": "IMG#i1"}}
    row = aws.ddb.get_item(TableName=TABLE, Key=lookup)["Item"]
    result = json.loads(row["result"]["S"])
    del result["thumbnailDigest"]
    row["result"]["S"] = json.dumps(result)
    aws.ddb.put_item(TableName=TABLE, Item=row)
    original = signed["fields"]["key"]
    body = get_session(session_id, previews=True)[1]
    assert urlsplit(body["images"][0]["previewUrl"]).path == f"/{original}"
    aws.s3.delete_object(Bucket=BUCKET, Key=original)
    assert "previewUrl" not in get_session(session_id, previews=True)[1]["images"][0]


def test_rename_and_delete_are_owner_only_persistent_and_update_batch(aws):
    image = Image.new("RGB", (900, 400), "white")
    image.paste((55, 95, 155), (270, 60, 630, 340))
    data = jpeg(image)
    created = post_session([{"name": f"photo{i}.jpg", "type": "image/jpeg", "size": len(data)}
                            for i in range(2)])
    session_id = created["sessionId"]
    other_id = post_session([{"name": "Lô khác.jpg", "type": "image/jpeg", "size": len(data)}])["sessionId"]
    assert get_session(session_id)[1]["batchName"] is None
    rename = {"pathParameters": {"id": session_id}, **auth("other-user"),
              "body": json.dumps({"batchName": "  Ảnh tháng 11  "})}
    rename["requestContext"]["http"] = {"method": "PATCH"}
    assert get.lambda_handler(rename, None)["statusCode"] == 404
    rename.update(auth())
    rename["requestContext"]["http"] = {"method": "PATCH"}
    invalid = {**rename, "body": json.dumps({"batchName": "á" * 128})}
    assert get.lambda_handler(invalid, None)["statusCode"] == 400
    renamed_batch = get.lambda_handler(rename, None)
    assert renamed_batch["statusCode"] == 200
    assert json.loads(renamed_batch["body"]) == {"batchName": "Ảnh tháng 11"}
    assert get_session(other_id)[1]["batchName"] is None
    assert change_image(session_id, "i1", "PATCH", {"fileName": "chưa kiểm"})[0] == 409
    for signed in created["uploads"]:
        upload(signed, data)
    drain_queue(aws)
    new_name = {"fileName": "Áo xanh.jpg"}
    assert change_image(session_id, "i2", "PATCH", new_name, sub="other-user")[0] == 404
    assert change_image(session_id, "i2", "DELETE", sub="other-user")[0] == 404
    assert change_image(session_id, "i2", "PATCH", {"fileName": "x\x00.jpg"})[0] == 400
    assert change_image(session_id, "i2", "PATCH", new_name) == (200, {"imageId": "i2", **new_name})
    renamed = get_session(session_id, previews=True)[1]
    assert renamed["images"][1]["fileName"] == new_name["fileName"]
    assert any(new_name["fileName"] in f["message"] for f in renamed["batchFindings"] if f["rule"] == "R11")
    assert change_image(session_id, "i1", "DELETE") == (200, {"imageId": "i1", "cleanupPending": False})
    remaining = get_session(session_id, previews=True)[1]
    assert remaining["batchName"] == "Ảnh tháng 11"
    assert remaining["done"] == remaining["imageCount"] == 1 and remaining["coverRemoved"]
    assert remaining["images"][0]["role"] == "OTHER" and remaining["images"][0]["fileName"] == new_name["fileName"]
    assert all(f["rule"] != "R11" for f in remaining["batchFindings"])
    keys = {item["Key"] for item in aws.s3.list_objects_v2(Bucket=BUCKET)["Contents"]}
    assert all("/i1/" not in key and not key.endswith("/i1.jpg") for key in keys)
    assert any("/i2/" in key for key in keys) and len(aws.rek.calls) == 2
    assert change_image(session_id, "i2", "DELETE")[0] == 200
    assert change_image(session_id, "i2", "DELETE")[0] == 200
    assert get_session(session_id)[1]["images"] == []


def test_failed_delete_can_resume_and_stale_updates_cannot_overwrite(aws, monkeypatch):
    data = jpeg(Image.new("RGB", (640, 640), "white"))
    created = post_session([{"name": "original.jpg", "type": "image/jpeg", "size": len(data)}])
    session_id = created["sessionId"]
    upload(created["uploads"][0], data)
    drain_queue(aws)
    now = datetime.now(timezone.utc)
    stale, _ = get.load_session(session_id, "test", now)
    assert change_image(session_id, "i1", "PATCH", {"fileName": "new-name.jpg"})[0] == 200
    assert not save_list(get.dynamodb.Table(TABLE), stale, [], now, pending="i1")

    def failed_delete(**_):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "test"}}, "DeleteObjects")

    with monkeypatch.context() as blocked:
        blocked.setattr(get.s3, "delete_objects", failed_delete)
        assert change_image(session_id, "i1", "DELETE")[0] == 202
    body = get_session(session_id, previews=True)[1]
    assert body["images"] == [] and body["pendingDeletes"] == ["i1"]
    assert change_image(session_id, "i1", "DELETE")[0] == 200
    assert get_session(session_id)[1]["pendingDeletes"] == []


def test_dieu_kien_ghi_tren_dynamodb_mo_phong(aws, monkeypatch):
    # Lượt trùng đọc IMG# lúc chưa có (đọc cũ), xử lý xong rồi mới ghi: DynamoDB phải chặn ghi đè.
    data = jpeg(product_with_phone()[0]) if os.path.exists("C:/Windows/Fonts/arialbd.ttf") else None
    if data is None:
        pytest.skip("cần font để dựng ảnh")
    body = post_session([{"name": "a.jpg", "type": "image/jpeg", "size": len(data)}])
    upload(body["uploads"][0], data)
    messages = aws.sqs.receive_message(QueueUrl=aws.queue, MaxNumberOfMessages=10,
                                       AttributeNames=["ApproximateReceiveCount"])["Messages"]
    image_msgs = [m for m in messages if "Records" in json.loads(m["Body"])]
    event = {"Records": [{"messageId": "m1", "body": image_msgs[0]["Body"],
                          "attributes": {"ApproximateReceiveCount": "1"}}]}
    worker.lambda_handler(event, None)
    first = aws.ddb.get_item(TableName=TABLE, Key={"PK": {"S": f"SESSION#{body['sessionId']}"},
                                                   "SK": {"S": "IMG#i1"}})["Item"]

    real_get = worker.get_item
    monkeypatch.setattr(worker, "get_item",
                        lambda pk, sk, consistent=False: None if sk.startswith("IMG#") else real_get(pk, sk, consistent))
    worker.lambda_handler(event, None)            # lượt trùng: điều kiện ghi phải thất bại, không ném lỗi
    again = aws.ddb.get_item(TableName=TABLE, Key={"PK": {"S": f"SESSION#{body['sessionId']}"},
                                                   "SK": {"S": "IMG#i1"}})["Item"]
    assert again["processedAt"] == first["processedAt"] and again["status"] == first["status"]

    # ERROR ở lần nhận cuối cũng không được đè kết quả đã xong.
    aws.rek.error = "ThrottlingException"
    monkeypatch.setattr(worker, "rekognition_results", lambda _: (_ for _ in ()).throw(RuntimeError("x")))
    final = {"Records": [{**event["Records"][0], "attributes": {"ApproximateReceiveCount": "3"}}]}
    assert worker.lambda_handler(final, None) == {"batchItemFailures": []}
    last = aws.ddb.get_item(TableName=TABLE, Key={"PK": {"S": f"SESSION#{body['sessionId']}"},
                                                  "SK": {"S": "IMG#i1"}})["Item"]
    assert last["status"] == first["status"]


def test_phien_cua_nguoi_khac_khong_doc_duoc(aws):
    owner = "01bc7252-3985-41ad-86f6-4282a3ff57ab"
    body = post_session([{"name": "a.jpg", "type": "image/jpeg", "size": 100}], sub=owner)
    key = body["uploads"][0]["fields"]["key"]
    assert worker.parse_key(key) == (owner, body["sessionId"], "i1")
    assert get_session(body["sessionId"], sub=owner)[0] == 200
    assert get_session(body["sessionId"], sub="nguoi-khac")[0] == 404


# ---------------------------------------------------------------- chỗ nối trong template.yaml
class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", lambda loader, tag, node: {
    tag: (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
              else loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
              else loader.construct_mapping(node))})


@pytest.fixture(scope="module")
def tpl():
    return yaml.load((ROOT / "template.yaml").read_text(encoding="utf-8"), Loader=_CfnLoader)["Resources"]


def test_template_noi_dung_giua_cac_lat(tpl):
    fn = {name: tpl[name]["Properties"] for name in ("CheckImageFn", "CreateSessionFn", "GetSessionFn")}
    # Cả ba hàm dùng chung một bảng
    assert all(p["Environment"]["Variables"]["TABLE_NAME"] == {"Ref": "Table"} for p in fn.values())
    # Lần nhận cuối của check_image khớp số lần SQS giao trước khi sang DLQ
    assert int(fn["CheckImageFn"]["Environment"]["Variables"]["MAX_RECEIVES"]) == \
        tpl["ImageQueue"]["Properties"]["RedrivePolicy"]["maxReceiveCount"]
    # Visibility timeout ít nhất 6 lần timeout của Lambda
    assert tpl["ImageQueue"]["Properties"]["VisibilityTimeout"] >= 6 * fn["CheckImageFn"]["Timeout"]
    # S3 chỉ báo ảnh trong uploads/ (khớp check_image); create_session ký đúng tiền tố được phép ghi
    rules = tpl["ImagesBucket"]["Properties"]["NotificationConfiguration"]["QueueConfigurations"][0]
    assert rules["Filter"]["S3Key"]["Rules"][0]["Value"] == "uploads/"
    # Quyền ghi của create_session phải khớp tiền tố khóa nó ký: uploads/{chủ phiên}/...
    put = [s for s in fn["CreateSessionFn"]["Policies"][0]["Statement"] if s["Action"] == "s3:PutObject"][0]
    assert put["Resource"] == {"Sub": "${ImagesBucket.Arn}/uploads/*"}
    # Mã của các hàm nằm đúng chỗ CodeUri + Handler trỏ tới
    for name, p in fn.items():
        module = p["Handler"].rsplit(".", 1)[0].replace(".", "/") + ".py"
        assert (ROOT / p["CodeUri"] / module).is_file(), name
    # get_session đọc batch_rules và rules_shopee.json qua đường dẫn bên trong src/
    assert (ROOT / "src" / "check_image" / "batch_rules.py").is_file()
    assert (ROOT / "src" / "check_image" / "rules_shopee.json").is_file()
    rename = fn["GetSessionFn"]["Events"]["RenameSession"]["Properties"]
    assert (rename["Path"], rename["Method"], rename["ApiId"]) == (
        "/sessions/{id}", "PATCH", {"Ref": "HttpApi"})


def test_alarm_dimensions_thresholds_and_topic_policy(tpl):
    expected = {
        "WorkerErrorsAlarm": ("AWS/Lambda", "Errors", "FunctionName", {"Ref": "CheckImageFn"}, 300, 1, "Sum"),
        "DlqVisibleAlarm": ("AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName",
                            {"GetAtt": "ImageDLQ.QueueName"}, 60, 1, "Maximum"),
        "Api5xxAlarm": ("AWS/ApiGateway", "5xx", "ApiId", {"Ref": "HttpApi"}, 300, 5, "Sum"),
        "WorkerDurationAlarm": ("AWS/Lambda", "Duration", "FunctionName", {"Ref": "CheckImageFn"}, 600, 20000, "p95"),
    }
    assert {key for key, item in tpl.items() if item["Type"] == "AWS::CloudWatch::Alarm"} == set(expected)
    topic = {"Ref": "AlertsTopic"}
    policy = tpl["AlertsTopicPolicy"]["Properties"]["PolicyDocument"]["Statement"][0]
    assert policy["Principal"] == {"Service": "cloudwatch.amazonaws.com"} and policy["Resource"] == topic
    assert policy["Action"] == "sns:Publish"
    assert policy["Condition"]["StringEquals"] == {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}
    arn_prefix = "arn:${AWS::Partition}:cloudwatch:${AWS::Region}:${AWS::AccountId}:alarm:"
    alarm_arns = set()
    for key, (namespace, metric, dim, value, period, threshold, stat) in expected.items():
        entry = tpl[key]
        props = entry["Properties"]
        assert entry["DependsOn"] == "AlertsTopicPolicy"
        assert (props["Namespace"], props["MetricName"]) == (namespace, metric)
        assert props["Dimensions"] == [{"Name": dim, "Value": value}]
        assert (props["Period"], props["Threshold"], props["EvaluationPeriods"]) == (period, threshold, 1)
        assert props.get("ExtendedStatistic", props.get("Statistic")) == stat
        comparison = "GreaterThanThreshold" if stat == "p95" else "GreaterThanOrEqualToThreshold"
        assert props["ComparisonOperator"] == comparison
        assert props["TreatMissingData"] == "notBreaching" and props["AlarmActions"] == [topic]
        alarm_arns.add(arn_prefix + props["AlarmName"]["Sub"])
    assert {entry["Sub"] for entry in policy["Condition"]["ArnEquals"]["aws:SourceArn"]} == alarm_arns
    assert tpl["AlertsSubscription"]["Properties"] == {"Protocol": "email", "TopicArn": topic,
                                                       "Endpoint": {"Ref": "AlertEmail"}}


def test_dashboard_uses_existing_dimensions_and_emf_metrics(tpl):
    body = json.loads(tpl["MonitoringDashboard"]["Properties"]["DashboardBody"]["Sub"])
    widgets = body["widgets"]
    assert len(widgets) == 7
    assert widgets[0]["type"] == "alarm" and len(widgets[0]["properties"]["alarms"]) == 4
    assert all(widget["properties"]["region"] == "${AWS::Region}" for widget in widgets[1:])
    metrics = [metric for widget in widgets[1:] for metric in widget["properties"]["metrics"]]
    assert {metric[1] for metric in metrics if metric[0] == "SellerPhotoQC"} == {
        "ImagesProcessed", "ResultError", "ResultPass", "ResultWarn", "ResultFail", "RekognitionCalls", "CacheHits",
    }
    assert {metric[-1]["stat"] for metric in metrics if metric[:2] == ["AWS/Lambda", "Duration"]} == {"p50", "p95"}
    assert sum(isinstance(metric[0], dict) and metric[0]["expression"].startswith("IF(total>0,")
               for metric in metrics) == 3
