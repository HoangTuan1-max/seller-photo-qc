"""Kiểm thử bằng access token Cognito và tạo lời mời demo khi được yêu cầu."""

import argparse
import base64
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

REGION = "ap-southeast-2"
FINAL_RESULTS = {"PASS", "WARN", "FAIL"}
ALARM_OUTPUTS = ("WorkerErrorsAlarmName", "DlqVisibleAlarmName", "Api5xxAlarmName", "WorkerDurationAlarmName")


class AwsError(RuntimeError):
    def __init__(self, command, code, exit_code=None, detail=None):
        reason = code or detail or "không nhận được mã lỗi"
        suffix = "" if exit_code is None else f", AWS CLI exit {exit_code}"
        super().__init__(f"{command} thất bại ({reason}{suffix}).")
        self.code = code
        self.exit_code = exit_code


def cli_detail(stderr):
    # AWS CLI có thể in lại input khi lỗi cú pháp. Chỉ hiện chẩn đoán đã biết, không in stderr thô.
    message = stderr.lower()
    if "unable to locate credentials" in message or "error loading sso token" in message:
        return "thiếu phiên đăng nhập AWS hợp lệ"
    if "unable to load paramfile" in message or "error parsing parameter '--cli-input-json'" in message:
        return "AWS CLI không đọc được file JSON yêu cầu"
    if "could not connect to the endpoint" in message or "ssl validation failed" in message:
        return "lỗi kết nối hoặc TLS tới endpoint AWS"
    if "unknown options" in message or "invalid choice" in message or "parameter validation failed" in message:
        return "lệnh hoặc tham số bị AWS CLI từ chối"
    return None


def aws_json(service, command, *, retry=True, **payload):
    # File tạm chỉ chủ tiến trình đọc được và được dọn khi kết thúc lệnh, kể cả khi lệnh lỗi.
    with NamedTemporaryFile(mode="w", encoding="utf-8", prefix="spqc-aws-", suffix=".json",
                            delete_on_close=False) as request_file:
        json.dump(payload, request_file)
        request_file.close()  # AWS CLI đọc lại file đã đóng, không phụ thuộc /dev/stdin.
        completed = subprocess.run(
            ["aws", service, command, "--region", REGION, "--no-cli-pager", "--no-cli-auto-prompt",
             "--output", "json", "--cli-input-json", f"file://{request_file.name}"],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
            env=None if retry else dict(os.environ, AWS_MAX_ATTEMPTS="1"),
        )
    if completed.returncode:
        code = re.search(r"An error occurred \(([\w.]+)\) when calling", completed.stderr)
        raise AwsError(f"{service} {command}", code[1] if code else None,
                       completed.returncode, cli_detail(completed.stderr))
    return json.loads(completed.stdout) if completed.stdout.strip() else {}


def cognito(command, **payload):
    return aws_json("cognito-idp", command, **payload)


def invite(pool, email):
    email = email.strip()
    if len(email) > 128 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("DEMO_EMAIL cần là một địa chỉ email hợp lệ.")
    try:
        cognito("admin-create-user", UserPoolId=pool, Username=email,
                UserAttributes=[{"Name": "email", "Value": email}],
                DesiredDeliveryMediums=["EMAIL"])
    except AwsError as exc:
        if exc.code != "UsernameExistsException":
            raise
        print("Tài khoản demo đã tồn tại. Dùng mật khẩu hiện tại hoặc đặt lại trong Cognito.")
    else:
        print("Cognito đã nhận yêu cầu gửi mật khẩu tạm cho tài khoản demo. Kiểm tra hộp thư.")


def curl(config, *args):
    completed = subprocess.run(
        ["curl", "--disable", "--silent", "--show-error", "--max-time", "25",
         "--proto", "=https", "--write-out", "\n%{http_code}", "--config", "-", *args],
        input=config, capture_output=True, encoding="utf-8", timeout=30,
    )
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or "curl thất bại.")
    body, _, status = completed.stdout.rpartition("\n")
    return int(status), body


def bearer(token):
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, flags=re.ASCII):
        raise ValueError("Cognito không trả về JWT hợp lệ.")
    return "header = " + json.dumps("Authorization: Bearer " + token) + "\n"


def request(url, auth, expected, body=None, method=None):
    args = []
    if body is not None:
        args = ["--header", "content-type: application/json", "--data-binary", json.dumps(body)]
    if method:
        args.extend(["--request", method])
    status, text = curl(auth, *args, url)
    if status not in expected:
        raise RuntimeError(f"API trả HTTP {status}, mong đợi {expected}.")
    return json.loads(text)


def write_fresh_png(path):
    """Tạo các ô màu ngẫu nhiên để ảnh vẫn khác sau khi chuẩn hóa JPEG."""
    nonce = uuid4().int
    edge, tile = 512, 16
    colors = (bytes((37, 82, 154)) * tile, bytes((237, 175, 62)) * tile)
    white = b"\xff" * 3
    margin = white * ((edge - 16 * tile) // 2)
    blank_row = b"\x00" + white * edge
    vertical_margin = (edge - 8 * tile) // 2
    rows = [blank_row] * vertical_margin
    for y in range(8):
        blocks = b"".join(colors[(nonce >> (16 * y + x)) & 1] for x in range(16))
        rows.extend([b"\x00" + margin + blocks + margin] * tile)
    rows.extend([blank_row] * vertical_margin)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", edge, edge, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                     + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def upload_image(upload, image, content_type):
    url = upload["url"]
    host = urlsplit(url)
    if (not re.fullmatch(rf"[a-z0-9-]+\.s3\.{REGION}\.amazonaws\.com", host.netloc)
            or host.scheme != "https" or host.path != "/" or host.query or host.fragment):
        raise RuntimeError("API không trả URL S3 virtual-hosted của Sydney.")
    config = "".join(
        "form-string = " + json.dumps(f"{name}={value}") + "\n"
        for name, value in upload["fields"].items()
    )
    file_field = f"file=@{json.dumps(str(image), ensure_ascii=False)};type={content_type}"
    config += "form = " + json.dumps(file_field, ensure_ascii=False) + "\n"
    status, _ = curl(config, url)
    if status not in (200, 201, 204):
        raise RuntimeError(f"S3 từ chối ảnh {upload['imageId']} (HTTP {status}).")


def wait_result(url, auth, expected_done):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        result = request(url, auth, (200,))
        for image in result["images"]:
            if image["status"] == "ERROR":
                raise RuntimeError(f"Ảnh {image['imageId']} bị lỗi: {image.get('reason', 'unknown')}")
        if result["done"] == expected_done:
            return result
        time.sleep(3)
    raise RuntimeError(f"Hết thời gian chờ {expected_done} ảnh hoàn tất.")


def verify_fixed_download(image, upload_url, path):
    fix = image.get("fix") or {}
    if fix.get("state") != "PARTIAL" or fix.get("method") != "PAD":
        raise RuntimeError("Ảnh mẫu 900×400 phải được đệm, giữ cảnh báo độ phân giải R03.")
    if {finding["rule"] for finding in fix["findings"]}.intersection({"R03", "R04"}) != {"R03"}:
        raise RuntimeError("Kết quả kiểm lại cần giữ R03 và hết R04.")
    if (fix["metrics"]["width"], fix["metrics"]["height"]) != (900, 900):
        raise RuntimeError("Bản sửa ảnh mẫu phải là 900×900 px.")
    signed = image.get("downloadUrl", "")
    target, expected = urlsplit(signed), urlsplit(upload_url)
    if (target.scheme != "https" or target.netloc != expected.netloc
            or not target.path.startswith("/fixed/") or not target.query):
        raise RuntimeError("API chưa trả link ký tải bản sửa từ đúng bucket.")
    args = ["--output", str(path)]
    origin = os.environ.get("SPQC_WEB_ORIGIN")
    headers = path.with_suffix(".headers")
    if origin:
        args.extend(["--header", f"Origin: {origin}", "--dump-header", str(headers)])
    # URL ký là thông tin truy cập tạm, gửi qua stdin thay vì đối số tiến trình.
    status, _ = curl("url = " + json.dumps(signed) + "\n", *args)
    if status != 200:
        raise RuntimeError(f"Tải bản sửa qua URL ký thất bại (HTTP {status}).")
    if origin:
        allowed = [value.strip() for key, _, value in (line.partition(":") for line in
                   headers.read_text(encoding="latin-1").splitlines()) if key.lower() == "access-control-allow-origin"]
        if origin not in allowed:
            raise RuntimeError("Bucket ảnh chưa cho phép CloudFront xem bản sửa qua GET.")
    data = path.read_bytes()
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise RuntimeError("S3 chưa trả bản sửa dạng JPEG.")


def verify_session_media(session_url, auth, uploads, path):
    session = request(session_url + "?previews=1", auth, (200,))
    images = session["images"]
    for image, upload in zip(images, uploads, strict=True):
        signed = image.get("previewUrl", "")
        url, expected = urlsplit(signed), urlsplit(upload["url"])
        if url.scheme != "https" or url.netloc != expected.netloc or not url.path.startswith("/thumbs/") or not url.query:
            raise RuntimeError("Kết quả chưa kèm link ký ảnh thu nhỏ từ đúng bucket.")
        status, _ = curl("url = " + json.dumps(signed) + "\n", "--output", str(path))
        if status != 200:
            raise RuntimeError(f"Tải ảnh thu nhỏ thất bại (HTTP {status}).")
        data = path.read_bytes()
        if len(data) > 65536 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
            raise RuntimeError("Ảnh thu nhỏ chưa phải JPEG dung lượng nhỏ.")
    image_id = images[-1]["imageId"]
    target = f"{session_url}/images/{image_id}"
    name = "smoke-renamed.jpg"
    batch_name = "Lô kiểm thử Sydney"
    request(session_url, auth, (200,), {"batchName": batch_name}, method="PATCH")
    request(target, auth, (200,), {"fileName": name}, method="PATCH")
    renamed = request(session_url, auth, (200,))
    if renamed.get("batchName") != batch_name:
        raise RuntimeError("Tên lô sau khi đổi chưa được lưu.")
    if not any(item["imageId"] == image_id and item["fileName"] == name for item in renamed["images"]):
        raise RuntimeError("Tên ảnh sau khi đổi chưa được lưu.")
    deleted = request(target, auth, (200, 202), method="DELETE")
    if deleted.get("cleanupPending"):
        raise RuntimeError("Ảnh đã xóa khỏi lô thử, nhưng dọn tệp chưa xong.")
    remaining = request(session_url, auth, (200,))
    if remaining["imageCount"] != len(images) - 1 or any(item["imageId"] == image_id for item in remaining["images"]):
        raise RuntimeError("Xóa ảnh chưa cập nhật số ảnh hoặc kết quả của lô.")
    if remaining.get("batchName") != batch_name:
        raise RuntimeError("Xóa ảnh đã làm thay đổi tên lô.")
    print("PASS ảnh trong lô: tải ảnh thu nhỏ, đổi tên, xóa ảnh thử.")
    print("PASS quản lý lô: đổi tên và giữ tên sau khi xóa ảnh.")


def run_session(api_url, sample, fresh, tokens):
    api_url = api_url.rstrip("/")
    if not re.fullmatch(rf"https://[a-z0-9-]+\.execute-api\.{REGION}\.amazonaws\.com", api_url):
        raise RuntimeError("ApiUrl phải là URL execute-api ở Sydney.")
    samples = [(fresh, "image/png", "fresh.png"), (fresh, "image/png", "fresh-copy.png"),
               (sample, "image/jpeg", "sample.jpg")]
    files = [{"name": name, "type": content_type, "size": path.stat().st_size}
             for path, content_type, name in samples]

    create_url = api_url + "/sessions"
    auth = bearer(tokens["AccessToken"])
    payload = tokens["AccessToken"].split(".")[1]
    # Token lấy từ Cognito qua AWS CLI. Đọc sub để đối chiếu khóa ảnh API trả về.
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    subject = claims["sub"]
    if curl(bearer(tokens["IdToken"]), "--header", "content-type: application/json",
            "--data-binary", json.dumps({"files": files}), create_url)[0] != 401:
        raise RuntimeError("API phải từ chối ID token ở POST /sessions.")
    body = request(create_url, auth, (201,), {"files": files})
    uploads = body["uploads"]
    if len(uploads) != len(samples) or len({item["imageId"] for item in uploads}) != len(samples):
        raise RuntimeError("Tạo phiên phải trả ba lượt tải ảnh với mã riêng.")
    session_id = body["sessionId"]
    if not re.fullmatch(r"[a-f0-9]{32}", session_id):
        raise RuntimeError("API phải trả mã phiên dạng UUID hex.")
    for upload, (_, content_type, _) in zip(uploads, samples, strict=True):
        extension = ".png" if content_type == "image/png" else ".jpg"
        if upload["fields"]["key"] != f"uploads/{subject}/{session_id}/{upload['imageId']}{extension}":
            raise RuntimeError("Khóa S3 không khớp chủ phiên Cognito.")
    session_url = f"{create_url}/{session_id}"
    if curl(bearer(tokens["IdToken"]), session_url)[0] != 401:
        raise RuntimeError("API phải từ chối ID token ở GET /sessions/{id}.")
    initial = request(session_url, auth, (200,))
    if (initial["status"] != "PROCESSING" or initial["done"] != 0
            or initial["imageCount"] != len(samples) or initial["batchFindings"]):
        raise RuntimeError("Phiên vừa tạo phải có ba ảnh đang chờ và chưa có kết luận cả lô.")

    upload_image(uploads[0], fresh, "image/png")
    first = wait_result(session_url, auth, 1)
    first_image = next((img for img in first["images"] if img["imageId"] == uploads[0]["imageId"]), None)
    if first_image is None or first_image["status"] not in FINAL_RESULTS:
        raise RuntimeError("API chưa trả kết quả hoàn tất cho ảnh đầu.")
    rek = first_image.get("rekognition") or {}
    if rek.get("cacheHit") is not False or rek.get("calls") != 2:
        raise RuntimeError("Ảnh mới phải gọi đủ hai API Rekognition.")
    if first["status"] != "PROCESSING" or first["batchFindings"]:
        raise RuntimeError("Không kết luận cả lô khi còn ảnh đang chờ.")

    # Chờ ảnh đầu ghi cache rồi tải cả hai ảnh còn lại để giữ hạn POST 5 phút.
    upload_image(uploads[1], fresh, "image/png")
    upload_image(uploads[2], sample, "image/jpeg")
    result = wait_result(session_url, auth, len(samples))
    for upload, image in zip(uploads, result["images"], strict=True):
        if image["imageId"] != upload["imageId"] or image["status"] not in FINAL_RESULTS:
            raise RuntimeError("API trả kết quả ảnh không khớp.")
        print(json.dumps({"imageId": image["imageId"], "status": image["status"],
                          "rekognition": image["rekognition"]}, ensure_ascii=False))

    cached = result["images"][1]["rekognition"]
    if cached.get("cacheHit") is not True or cached.get("calls") != 0:
        raise RuntimeError("Ảnh thứ hai phải trúng cache và không gọi Rekognition.")
    if result["images"][2]["rekognition"].get("lines", 0) < 1:
        raise RuntimeError("Rekognition không đọc được chữ từ sample.jpg.")
    duplicate_pair = [upload["imageId"] for upload in uploads[:2]]
    if (result["status"] != "DONE"
            or not any(f["rule"] == "R11" and f.get("images") == duplicate_pair
                       for f in result["batchFindings"])):
        raise RuntimeError("Phiên phải DONE và cả lô phải nhận ra hai ảnh PNG trùng nhau.")
    verify_fixed_download(result["images"][2], uploads[2]["url"], fresh.with_name("smoke-fixed.jpg"))
    print("PASS sửa ảnh: đệm ảnh mẫu, kiểm lại R03/R04, tải JPEG từ URL ký S3.")
    verify_session_media(session_url, auth, uploads, fresh.with_name("smoke-thumbnail.jpg"))


def run_smoke(api_url, pool, client, sample):
    email = f"spqc-smoke-{uuid4().hex}@example.com"
    temporary_password = secrets.token_urlsafe(24) + "aA0!"
    password = secrets.token_urlsafe(24) + "aA0!"
    # Dùng email riêng nếu tạo thành công nhưng mất phản hồi. Trên Cognito có thể xóa theo alias.
    username = email
    failed = False
    try:
        try:
            created = cognito("admin-create-user", UserPoolId=pool, Username=email,
                              UserAttributes=[{"Name": "email", "Value": email}],
                              MessageAction="SUPPRESS", TemporaryPassword=temporary_password)
        except AwsError as exc:
            if exc.exit_code in (2, 252, 253) or exc.code in (
                "UsernameExistsException", "InvalidParameterException", "InvalidPasswordException",
                "NotAuthorizedException", "AccessDeniedException", "ResourceNotFoundException",
            ):
                username = None
            raise
        username = created["User"]["Username"]
        cognito("admin-set-user-password", UserPoolId=pool, Username=username,
                Password=password, Permanent=True)
        auth = cognito("admin-initiate-auth", UserPoolId=pool, ClientId=client,
                       AuthFlow="ADMIN_USER_PASSWORD_AUTH",
                       AuthParameters={"USERNAME": email, "PASSWORD": password})
        if "AuthenticationResult" not in auth:
            raise RuntimeError("Cognito chưa cấp access token cho tài khoản thử.")
        run_images(api_url, sample, auth["AuthenticationResult"])
    except BaseException:
        failed = True
        raise
    finally:
        if username:
            try:
                cognito("admin-delete-user", UserPoolId=pool, Username=username)
            except (AwsError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                if not isinstance(exc, AwsError) or exc.code != "UserNotFoundException":
                    print(f"Dọn user thử {username} trong pool {pool} chưa xong: {exc}", file=sys.stderr)
                    if not failed:
                        raise
    print("PASS xử lý ảnh: JWT -> POST /sessions -> S3 -> SQS -> Lambda -> Rekognition/cache -> DynamoDB -> GET /sessions/{id}")


def run_images(api_url, sample, tokens):
    with TemporaryDirectory(prefix="spqc-smoke-") as directory:
        fresh = Path(directory) / "fresh.png"
        write_fresh_png(fresh)
        run_session(api_url, Path(sample).resolve(), fresh, tokens)


def stack_outputs(stack):
    result = aws_json("cloudformation", "describe-stacks", StackName=stack)
    stacks = result["Stacks"]
    if len(stacks) != 1:
        raise RuntimeError("Không tìm thấy đúng một stack để kiểm thử.")
    return {item["OutputKey"]: item["OutputValue"] for item in stacks[0].get("Outputs", [])}


def smoke_stack(stack):
    outputs = stack_outputs(stack)
    if not all(outputs.get(key) for key in ("ApiUrl", "UserPoolId", "SmokeClientId")):
        raise RuntimeError("Stack thiếu ApiUrl, UserPoolId hoặc SmokeClientId của lát 4–5.")
    sample = Path(__file__).with_name("sample.jpg")
    if not sample.is_file():
        raise RuntimeError("Thiếu tools/sample.jpg trong gói kiểm thử.")
    run_smoke(outputs["ApiUrl"], outputs["UserPoolId"], outputs["SmokeClientId"], sample)


def inspect_monitoring(outputs):
    if not all(outputs.get(key) for key in (*ALARM_OUTPUTS, "AlertsTopicArn", "DashboardName")):
        raise RuntimeError("Stack chưa có đủ output giám sát của lát 6.")
    topic = outputs["AlertsTopicArn"]
    names = [outputs[key] for key in ALARM_OUTPUTS]
    result = aws_json("cloudwatch", "describe-alarms", AlarmNames=names)
    alarms = {alarm["AlarmName"]: alarm for alarm in result["MetricAlarms"]}
    if len(alarms) != len(ALARM_OUTPUTS) or set(alarms) != set(names):
        raise RuntimeError("CloudWatch chưa trả đủ 4 alarm của stack.")
    for name in names:
        alarm = alarms[name]
        if not alarm["ActionsEnabled"] or alarm["AlarmActions"] != [topic]:
            raise RuntimeError(f"{name} chưa gửi cảnh báo tới đúng topic SNS.")
        print(f"{name}: {alarm['StateValue']}")
    dashboard = aws_json("cloudwatch", "get-dashboard", DashboardName=outputs["DashboardName"])
    widgets = json.loads(dashboard["DashboardBody"])["widgets"]
    alarm_widgets = [widget["properties"]["alarms"] for widget in widgets if widget["type"] == "alarm"]
    if not alarm_widgets or set(alarm_widgets[0]) != {alarm["AlarmArn"] for alarm in alarms.values()}:
        raise RuntimeError("Dashboard chưa hiển thị đủ 4 alarm của stack.")
    subscriptions = aws_json("sns", "list-subscriptions-by-topic", TopicArn=topic)["Subscriptions"]
    email = [sub for sub in subscriptions if sub["Protocol"] == "email"]
    confirmed = sum(sub["SubscriptionArn"].startswith(topic + ":") for sub in email)
    if not email:
        raise RuntimeError("Topic SNS chưa có đăng ký email. Kiểm tra AlertsSubscription trong stack.")
    print(f"PASS cấu hình giám sát: 4 alarm, dashboard {outputs['DashboardName']}, SNS.")
    print(f"Email SNS: {confirmed} đã xác nhận, {len(email) - confirmed} chưa xác nhận.")
    return alarms, confirmed


def test_retry(outputs, alarms):
    # Chỉ dùng đúng cặp hàng đợi của stack và kiểm khi không có việc đang chờ hay đang chạy.
    active_alarms = [outputs[key] for key in ALARM_OUTPUTS[:2] if alarms[outputs[key]]["StateValue"] != "OK"]
    if active_alarms:
        raise RuntimeError("Chờ alarm worker và DLQ về OK trước khi thử retry.")
    queue_url, dlq_url = outputs["ImageQueueUrl"], outputs["ImageDLQUrl"]
    counts = ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible",
              "ApproximateNumberOfMessagesDelayed"]
    queue = aws_json("sqs", "get-queue-attributes", QueueUrl=queue_url,
                     AttributeNames=[*counts, "QueueArn", "RedrivePolicy", "VisibilityTimeout"])["Attributes"]
    dlq = aws_json("sqs", "get-queue-attributes", QueueUrl=dlq_url,
                   AttributeNames=[*counts, "QueueArn"])["Attributes"]
    if any(int(attrs[name]) for attrs in (queue, dlq) for name in counts):
        raise RuntimeError("Hàng đợi chính và DLQ cần rỗng để phân biệt tin thử với tin thật.")
    policy = json.loads(queue["RedrivePolicy"])
    if (policy["deadLetterTargetArn"] != dlq["QueueArn"] or int(policy["maxReceiveCount"]) != 3
            or int(queue["VisibilityTimeout"]) != 360):
        raise RuntimeError("Cấu hình retry của SQS trên stack chưa khớp bài thử.")
    mappings = aws_json("lambda", "list-event-source-mappings", EventSourceArn=queue["QueueArn"],
                        FunctionName=outputs["CheckImageFunctionName"])["EventSourceMappings"]
    if len(mappings) != 1 or mappings[0]["State"] != "Enabled" or mappings[0]["BatchSize"] != 1:
        raise RuntimeError("Cần đúng một event source mapping CheckImage đang Enabled với BatchSize=1.")
    # JSON hợp lệ nhưng thiếu Records. Worker báo lỗi trước khi đọc S3 hoặc DynamoDB.
    marker = uuid4().hex
    message = aws_json("sqs", "send-message", retry=False, QueueUrl=queue_url,
                       MessageBody=json.dumps({"spqcMonitoringTest": marker}))
    print(f"Đã gửi một tin thử. MessageId: {message['MessageId']}, spqcMonitoringTest: {marker}")
    print("Xem alarm worker trước, rồi alarm DLQ. Redrive thường mất khoảng 18 phút, cộng thời gian cập nhật metric.")


def monitor(stack, mode):
    outputs = stack_outputs(stack)
    alarms, confirmed = inspect_monitoring(outputs)
    if mode == "inspect":
        return
    if not confirmed:
        raise RuntimeError("Hãy bấm Confirm subscription trong email SNS trước khi thử cảnh báo.")
    if mode == "test-retry":
        test_retry(outputs, alarms)
        return
    name = outputs["WorkerErrorsAlarmName"]
    if alarms[name]["StateValue"] == "ALARM":
        raise RuntimeError("Alarm worker đang ALARM. Xem lý do và đợi alarm về OK trước khi thử email.")
    marker = "SPQC-TEST-" + uuid4().hex[:8]
    aws_json("cloudwatch", "set-alarm-state", retry=False, AlarmName=name, StateValue="ALARM",
             StateReason=f"{marker}: kiem thu SNS, khong phai loi xu ly anh")
    print(f"Đã yêu cầu CloudWatch phát cảnh báo thử {marker}. Kiểm tra hộp thư và Alarm History.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    smoke = commands.add_parser("smoke")
    smoke.add_argument("api_url")
    smoke.add_argument("pool")
    smoke.add_argument("client")
    smoke.add_argument("sample")
    commands.add_parser("smoke-stack").add_argument("stack", nargs="?", default="spqc")
    commands.add_parser("invite").add_argument("pool")
    monitoring = commands.add_parser("monitor")
    monitoring.add_argument("mode", choices=("inspect", "test-email", "test-retry"))
    monitoring.add_argument("stack", nargs="?", default="spqc")
    args = parser.parse_args()
    if args.command == "invite":
        invite(args.pool, os.environ.get("DEMO_EMAIL", ""))
    elif args.command == "smoke-stack":
        smoke_stack(args.stack)
    elif args.command == "monitor":
        monitor(args.stack, args.mode)
    else:
        run_smoke(args.api_url, args.pool, args.client, args.sample)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"Seller Photo QC: {exc}", file=sys.stderr)
        sys.exit(1)
