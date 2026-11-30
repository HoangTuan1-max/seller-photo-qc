import base64
import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("smoke_sydney", ROOT / "tools/smoke-sydney.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)

POOL, CLIENT = "ap-southeast-2_TestPool", "testclient"
API = "https://api-test.execute-api.ap-southeast-2.amazonaws.com"
SESSION = "01bc7252398541ad86f64282a3ff57ab"
TOPIC = "arn:aws:sns:ap-southeast-2:123456789012:spqc-alerts"


@pytest.mark.parametrize("fail", [False, True])
def test_smoke_removes_temporary_user_on_success_and_failure(monkeypatch, capsys, fail):
    calls = []

    def aws(command, **kwargs):
        calls.append((command, kwargs))
        if command == "admin-create-user":
            return {"User": {"Username": "temporary-user"}}
        if command == "admin-initiate-auth":
            return {"AuthenticationResult": {"AccessToken": "access"}}
        return {}

    def run_images(api_url, sample, tokens):
        assert api_url == API and sample == "sample.jpg" and tokens == {"AccessToken": "access"}
        if fail:
            raise RuntimeError("Lỗi ảnh giả")

    monkeypatch.setattr(smoke, "cognito", aws)
    monkeypatch.setattr(smoke, "run_images", run_images)
    if fail:
        with pytest.raises(RuntimeError, match="Lỗi ảnh giả"):
            smoke.run_smoke(API, POOL, CLIENT, "sample.jpg")
    else:
        smoke.run_smoke(API, POOL, CLIENT, "sample.jpg")
    assert [command for command, _ in calls] == [
        "admin-create-user", "admin-set-user-password", "admin-initiate-auth", "admin-delete-user",
    ]
    created, password, auth, deleted = (args for _, args in calls)
    assert created["Username"].endswith("@example.com") and created["MessageAction"] == "SUPPRESS"
    assert password["Permanent"] is True and password["Password"] != created["TemporaryPassword"]
    assert auth["AuthFlow"] == "ADMIN_USER_PASSWORD_AUTH" and auth["ClientId"] == CLIENT
    assert auth["AuthParameters"]["USERNAME"] == created["Username"]
    assert auth["AuthParameters"]["PASSWORD"] == password["Password"]
    assert deleted == {"UserPoolId": POOL, "Username": "temporary-user"}
    output = capsys.readouterr()
    assert ("PASS xử lý ảnh" in output.out) is not fail
    assert password["Password"] not in output.out + output.err
    assert created["TemporaryPassword"] not in output.out + output.err


@pytest.mark.parametrize("already_exists", [False, True])
def test_invite_uses_email_and_leaves_existing_user_alone(monkeypatch, capsys, already_exists):
    email = "test@example.com"
    calls = []

    def aws(argv, **kwargs):
        path = Path(argv[-1].removeprefix("file://"))
        calls.append((argv, path, json.loads(path.read_text(encoding="utf-8"))))
        assert "input" not in kwargs
        if already_exists:
            return CompletedProcess(argv, 254, "", "An error occurred (UsernameExistsException) when calling AdminCreateUser")
        return CompletedProcess(argv, 0, json.dumps({"User": {"Username": email}}), "")

    monkeypatch.setattr(smoke.subprocess, "run", aws)
    smoke.invite(POOL, email)
    [(argv, path, data)] = calls
    assert argv[:3] == ["aws", "cognito-idp", "admin-create-user"]
    assert email not in " ".join(argv)
    assert not path.exists()
    assert data["DesiredDeliveryMediums"] == ["EMAIL"] and data["Username"] == email
    assert "MessageAction" not in data and "TemporaryPassword" not in data
    output = capsys.readouterr().out
    assert email not in output
    assert ("đã tồn tại" in output) is already_exists


def test_cli_error_reports_phase_and_keeps_payload_private(monkeypatch):
    request_file = None

    def aws(argv, **kwargs):
        nonlocal request_file
        request_file = Path(argv[-1].removeprefix("file://"))
        secret = json.loads(request_file.read_text(encoding="utf-8"))["TemporaryPassword"]
        return CompletedProcess(argv, 252, "", f"Unable to load paramfile: {secret}")

    monkeypatch.setattr(smoke.subprocess, "run", aws)
    with pytest.raises(smoke.AwsError, match="admin-create-user.*file JSON.*AWS CLI exit 252") as exc:
        smoke.cognito("admin-create-user", TemporaryPassword="private-test-value")
    assert "private-test-value" not in str(exc.value)
    assert not request_file.exists()


@pytest.mark.parametrize("exit_code", [252, 255])
def test_create_failure_survives_cleanup_failure(monkeypatch, capsys, exit_code):
    calls = []

    def aws(command, **kwargs):
        calls.append(command)
        if command == "admin-create-user":
            raise smoke.AwsError(command, None, exit_code, "lỗi ban đầu")
        raise smoke.AwsError(command, "AccessDeniedException", 254)

    monkeypatch.setattr(smoke, "cognito", aws)
    with pytest.raises(smoke.AwsError, match="admin-create-user.*lỗi ban đầu"):
        smoke.run_smoke(API, POOL, CLIENT, "sample.jpg")
    if exit_code == 252:
        assert calls == ["admin-create-user"]
    else:
        assert calls == ["admin-create-user", "admin-delete-user"]
        assert "admin-delete-user thất bại (AccessDeniedException" in capsys.readouterr().err


def test_smoke_stack_reads_deployed_outputs_without_deploying(monkeypatch):
    def aws(service, command, **kwargs):
        assert (service, command, kwargs) == ("cloudformation", "describe-stacks", {"StackName": "spqc"})
        outputs = {"ApiUrl": API, "UserPoolId": POOL, "SmokeClientId": CLIENT}
        return {"Stacks": [{"Outputs": [{"OutputKey": key, "OutputValue": value}
                                       for key, value in outputs.items()]}]}

    calls = []
    monkeypatch.setattr(smoke, "aws_json", aws)
    monkeypatch.setattr(smoke, "run_smoke", lambda *args: calls.append(args))
    smoke.smoke_stack("spqc")
    assert calls == [(API, POOL, CLIENT, ROOT / "tools/sample.jpg")]


@pytest.mark.parametrize("allow_origin", [True, False])
def test_verify_fixed_download_checks_browser_origin(monkeypatch, tmp_path, allow_origin):
    origin = "https://example.cloudfront.net"
    monkeypatch.setenv("SPQC_WEB_ORIGIN", origin)
    upload = "https://fixture.s3.ap-southeast-2.amazonaws.com/"
    image = {
        "fix": {"state": "PARTIAL", "method": "PAD", "findings": [{"rule": "R03"}],
                "metrics": {"width": 900, "height": 900}},
        "downloadUrl": f"{upload}fixed/example.jpg?X-Amz-Signature=fixture",
    }
    target = tmp_path / "fixed.jpg"

    def curl(config, *args):
        assert config == "url = " + json.dumps(image["downloadUrl"]) + "\n"
        assert args[:4] == ("--output", str(target), "--header", f"Origin: {origin}")
        assert args[4] == "--dump-header"
        value = origin if allow_origin else "https://unrelated.cloudfront.net"
        Path(args[5]).write_text(f"HTTP/2 200\naccess-control-allow-origin: {value}\n")
        target.write_bytes(b"\xff\xd8fixture\xff\xd9")
        return 200, ""

    monkeypatch.setattr(smoke, "curl", curl)
    if allow_origin:
        smoke.verify_fixed_download(image, upload, target)
    else:
        with pytest.raises(RuntimeError, match="chưa cho phép CloudFront"):
            smoke.verify_fixed_download(image, upload, target)


@pytest.fixture
def monitoring():
    names = ("spqc-worker-errors", "spqc-dlq-visible", "spqc-api-5xx", "spqc-worker-p95")
    outputs = dict(zip(smoke.ALARM_OUTPUTS, names, strict=True))
    outputs.update(AlertsTopicArn=TOPIC, DashboardName="spqc-ap-southeast-2",
                   ImageQueueUrl="queue-url", ImageDLQUrl="dlq-url", CheckImageFunctionName="worker")
    alarms = {name: {"AlarmName": name, "StateValue": "OK", "ActionsEnabled": True,
                     "AlarmArn": "arn:aws:cloudwatch:ap-southeast-2:123456789012:alarm:" + name,
                     "AlarmActions": [TOPIC]} for name in names}
    return outputs, alarms


@pytest.mark.parametrize("confirmed", [False, True])
def test_inspect_monitoring_distinguishes_pending_and_keeps_email_private(monkeypatch, capsys, monitoring, confirmed):
    outputs, alarms = monitoring
    email = "private-fixture@example.com"
    subscription = TOPIC + ":confirmed" if confirmed else "PendingConfirmation"

    def aws(service, command, **kwargs):
        if (service, command) == ("cloudwatch", "describe-alarms"):
            assert kwargs == {"AlarmNames": list(alarms)}
            return {"MetricAlarms": list(alarms.values())}
        if (service, command) == ("cloudwatch", "get-dashboard"):
            assert kwargs == {"DashboardName": outputs["DashboardName"]}
            widget = {"type": "alarm", "properties": {"alarms": [a["AlarmArn"] for a in alarms.values()]}}
            return {"DashboardBody": json.dumps({"widgets": [widget]})}
        assert (service, command, kwargs) == ("sns", "list-subscriptions-by-topic", {"TopicArn": TOPIC})
        return {"Subscriptions": [{"Protocol": "email", "SubscriptionArn": subscription, "Endpoint": email}]}

    monkeypatch.setattr(smoke, "aws_json", aws)
    assert smoke.inspect_monitoring(outputs) == (alarms, int(confirmed))
    printed = capsys.readouterr().out
    assert email not in printed and f"{int(confirmed)} đã xác nhận" in printed
    alarms[outputs["Api5xxAlarmName"]]["AlarmActions"] = []
    with pytest.raises(RuntimeError, match="đúng topic SNS"):
        smoke.inspect_monitoring(outputs)


@pytest.mark.parametrize("confirmed, state", [(0, "OK"), (1, "ALARM"), (1, "OK")])
def test_test_email_only_changes_alarm_after_confirmation(monkeypatch, capsys, monitoring, confirmed, state):
    outputs, alarms = monitoring
    name = outputs["WorkerErrorsAlarmName"]
    alarms[name]["StateValue"] = state
    calls = []
    monkeypatch.setattr(smoke, "stack_outputs", lambda _: outputs)
    monkeypatch.setattr(smoke, "inspect_monitoring", lambda _: (alarms, confirmed))
    monkeypatch.setattr(smoke, "aws_json", lambda *args, **kwargs: calls.append((args, kwargs)))
    if not confirmed or state == "ALARM":
        with pytest.raises(RuntimeError, match="Confirm subscription|đang ALARM"):
            smoke.monitor("spqc", "test-email")
        assert calls == []
    else:
        smoke.monitor("spqc", "test-email")
        [(command, kwargs)] = calls
        assert command == ("cloudwatch", "set-alarm-state")
        assert kwargs["AlarmName"] == name and kwargs["StateValue"] == "ALARM" and not kwargs["retry"]
        assert kwargs["StateReason"].split(":")[0] in capsys.readouterr().out


@pytest.mark.parametrize("failure", [None, "busy", "redrive", "alarm", "disabled"])
def test_retry_uses_only_verified_empty_stack_queue(monkeypatch, capsys, monitoring, failure):
    outputs, alarms = monitoring
    if failure == "alarm":
        alarms[outputs["DlqVisibleAlarmName"]]["StateValue"] = "ALARM"
    dlq_arn = "arn:aws:sqs:ap-southeast-2:123456789012:spqc-dlq"
    queue_arn = "arn:aws:sqs:ap-southeast-2:123456789012:spqc-queue"
    calls = []

    def aws(service, command, **args):
        if (service, command) == ("lambda", "list-event-source-mappings"):
            assert args == {"EventSourceArn": queue_arn, "FunctionName": "worker"}
            return {"EventSourceMappings": [{"State": "Disabled" if failure == "disabled" else "Enabled",
                                             "BatchSize": 1}]}
        assert service == "sqs"
        if command == "send-message":
            calls.append(args)
            return {"MessageId": "test-message-id"}
        assert command == "get-queue-attributes"
        attributes = {k: "0" for k in args["AttributeNames"] if k.startswith("Approximate")}
        if args["QueueUrl"] == outputs["ImageQueueUrl"]:
            attributes["QueueArn"] = queue_arn
            attributes["RedrivePolicy"] = json.dumps({"maxReceiveCount": 3, "deadLetterTargetArn":
                                                       "other" if failure == "redrive" else dlq_arn})
            attributes["VisibilityTimeout"] = "360"
        else:
            assert args["QueueUrl"] == outputs["ImageDLQUrl"]
            attributes["QueueArn"] = dlq_arn
            attributes["ApproximateNumberOfMessagesNotVisible"] = "1" if failure == "busy" else "0"
        return {"Attributes": attributes}

    monkeypatch.setattr(smoke, "aws_json", aws)
    if failure:
        with pytest.raises(RuntimeError):
            smoke.test_retry(outputs, alarms)
        assert not calls
    else:
        smoke.test_retry(outputs, alarms)
        [sent] = calls
        assert sent["QueueUrl"] == outputs["ImageQueueUrl"] and not sent["retry"]
        record = json.loads(sent["MessageBody"])
        assert set(record) == {"spqcMonitoringTest"}
        printed = capsys.readouterr().out
        assert record["spqcMonitoringTest"] in printed and "test-message-id" in printed


@pytest.mark.parametrize("cached", [False, True])
def test_smoke_rejects_wrong_cache_result(monkeypatch, tmp_path, cached):
    sample = ROOT / "tools/sample.jpg"
    fresh = tmp_path / "fresh.png"
    smoke.write_fresh_png(fresh)
    png_bytes = fresh.read_bytes()
    posted = []
    access = base64.urlsafe_b64encode(b'{"sub":"owner-sub"}').decode().rstrip("=")
    tokens = {"AccessToken": f"a.{access}.sig", "IdToken": "a.id.sig"}
    uploads = [{"imageId": f"i{index}", "url": "https://images.s3.ap-southeast-2.amazonaws.com/",
                "fields": {"key": f"uploads/owner-sub/{SESSION}/i{index}{ext}"}}
               for index, ext in enumerate((".png", ".png", ".jpg"), 1)]

    def http(config, *args):
        url = args[-1]
        if "a.id.sig" in config:
            return 401, ""
        if url == API + "/sessions":
            assert config == smoke.bearer(tokens["AccessToken"])
            return 201, json.dumps({"sessionId": SESSION, "uploads": uploads})
        assert url == API + "/sessions/" + SESSION
        count = len(posted)
        results = [{"imageId": f"i{i}", "status": "WARN",
                    "rekognition": {"cacheHit": i == 2 and cached, "calls": 0 if i == 2 else 2, "lines": 1}}
                   for i in range(1, count + 1)]
        batch = [{"rule": "R11", "images": ["i1", "i2"]}] if count == 3 else []
        return 200, json.dumps({"status": "DONE" if count == 3 else "PROCESSING", "done": count,
                                "imageCount": 3, "images": results, "batchFindings": batch})

    def upload(item, path, content_type):
        posted.append((item["imageId"], path.read_bytes(), content_type))

    monkeypatch.setattr(smoke, "curl", http)
    monkeypatch.setattr(smoke, "upload_image", upload)
    downloaded = []
    monkeypatch.setattr(smoke, "verify_fixed_download", lambda *args: downloaded.append(args))
    managed = []
    monkeypatch.setattr(smoke, "verify_session_media", lambda *args: managed.append(args))
    if cached:
        smoke.run_session(API, sample, fresh, tokens)
    else:
        with pytest.raises(RuntimeError, match="phải trúng cache"):
            smoke.run_session(API, sample, fresh, tokens)
    assert posted[:2] == [("i1", png_bytes, "image/png"), ("i2", png_bytes, "image/png")]
    assert len(downloaded) == int(cached)
    assert len(managed) == int(cached)
