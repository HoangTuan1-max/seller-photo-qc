#!/usr/bin/env bash
# Chạy từ gốc dự án bằng: bash tools/run-sydney.sh
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
export AWS_REGION=ap-southeast-2 AWS_DEFAULT_REGION=ap-southeast-2 AWS_PAGER=""
account=$(aws sts get-caller-identity --query Account --output text)
artifact="spqc-sam-art-$account"
images="spqc-images-$account"
stack=spqc
group="/aws/lambda/spqc-check-image-$AWS_REGION"

stop() { printf '%s\n' "$*" >&2; exit 1; }

bucket_exists() {
    local message
    if message=$(aws s3api head-bucket --bucket "$1" \
            --expected-bucket-owner "$account" 2>&1); then
        return 0
    fi
    if [[ "$message" == *"(404)"* ]]; then return 1; fi
    stop "Không kiểm tra được bucket $1: $message"
}

# Dừng khi stack hỏng để bạn kiểm tra và chủ động dọn tài nguyên.
if status=$(aws cloudformation describe-stacks --stack-name "$stack" \
        --query 'Stacks[0].StackStatus' --output text 2>&1); then
    if [[ "$status" == "ROLLBACK_COMPLETE" || "$status" == *_FAILED ]]; then
        printf 'Stack %s đang ở trạng thái %s. Kiểm tra Events trước khi dọn.\n' \
            "$stack" "$status" >&2
        printf 'Nếu đã xác nhận, chạy: sam delete --stack-name %s\n' "$stack" >&2
        exit 1
    fi
    case "$status" in
        CREATE_COMPLETE|UPDATE_COMPLETE|UPDATE_ROLLBACK_COMPLETE|IMPORT_COMPLETE|IMPORT_ROLLBACK_COMPLETE)
            stack_exists=true
            ;;
        # SAM cũng xem REVIEW_IN_PROGRESS là chưa có stack đã triển khai.
        DELETE_COMPLETE|REVIEW_IN_PROGRESS)
            stack_exists=false
            ;;
        *)
            stop "Stack $stack đang ở trạng thái $status. Chờ thao tác hiện tại hoàn tất rồi chạy lại."
            ;;
    esac
elif [[ "$status" == *"(ValidationError)"* && "$status" == *"does not exist"* ]]; then
    stack_exists=false
else
    stop "Không kiểm tra được stack $stack: $status"
fi

if [[ "$stack_exists" == true ]]; then
    live_table=$(aws cloudformation describe-stacks --stack-name "$stack" \
        --query "Stacks[0].Outputs[?OutputKey=='TableName'].OutputValue" --output text)
    if [[ "$live_table" == spqc-table ]]; then
        stop "Stack $stack đang dùng bảng spqc-table của bản 2a. Bản hiện tại có thể thay bảng. Kiểm tra changeset và giữ dữ liệu trước khi cập nhật."
    fi
fi

# Khi chưa có stack, báo các tài nguyên trùng tên để bạn tự kiểm tra và dọn.
if [[ "$stack_exists" == false ]]; then
    leftovers=0
    if bucket_exists "$images"; then
        printf 'Bucket còn tồn tại: %s\nGợi ý dọn sau khi kiểm tra: aws s3 rb s3://%s --force\n' \
            "$images" "$images" >&2
        leftovers=1
    fi

    if group_result=$(aws logs describe-log-groups \
            --log-group-name-prefix "$group" \
            --query "logGroups[?logGroupName=='$group'].logGroupName" \
            --output text 2>&1); then
        if [[ "$group_result" == "$group" ]]; then
            printf 'Log group còn tồn tại: %s\nGợi ý dọn sau khi kiểm tra: aws logs delete-log-group --log-group-name %s\n' \
                "$group" "$group" >&2
            leftovers=1
        fi
    else
        stop "Không kiểm tra được log group $group: $group_result"
    fi

    [[ "$leftovers" == 0 ]] || exit 1
fi
for file in template.yaml web/index.html web/styles.css web/client.js web/app.js \
        tools/smoke-sydney.py tools/sample.jpg; do
    [[ -r "$file" ]] || stop "Thiếu file $file. Hãy giải nén lại gói lát 6."
done
fonts=(web/fonts/*.woff2)
[[ -r ${fonts[0]} ]] || stop "Thiếu phông trong web/fonts. Hãy giải nén lại gói lát 6."
if [[ -z ${ALERT_EMAIL:-} ]]; then
    read -r -p 'Email nhận cảnh báo SNS: ' ALERT_EMAIL || stop "Cần email nhận cảnh báo."
fi
ALERT_EMAIL=${ALERT_EMAIL%$'\r'}
[[ $ALERT_EMAIL =~ ^[^[:space:]@,]+@[^[:space:]@,]+\.[^[:space:]@,]+$ && ${#ALERT_EMAIL} -le 254 ]] \
    || stop "Email nhận cảnh báo không hợp lệ."
printf 'Triển khai stack %s vào tài khoản %s tại %s? [y/N] ' "$stack" "$account" "$AWS_REGION" >&2
read -r answer || stop "Đã hủy triển khai."
answer=${answer%$'\r'}
if [[ "${answer,,}" != y && "${answer,,}" != yes ]]; then
    stop "Đã hủy triển khai."
fi

# Cài vào thư mục rỗng để pip bỏ hẳn mã và metadata của bản cũ.
mkdir -p layers/deps
layer_build=$(mktemp -d layers/.deps-build.XXXXXX)
trap 'rm -rf -- "$layer_build"' EXIT
python3 -m pip install --disable-pip-version-check --no-cache-dir \
    --platform manylinux2014_x86_64 --platform manylinux_2_28_x86_64 \
    --only-binary=:all: --implementation cp --python-version 3.13 \
    --target "$layer_build/python" numpy==2.5.5 pillow==13.0.0
rm -rf -- layers/deps/python
mv -T -- "$layer_build/python" layers/deps/python

sam validate --lint --template-file template.yaml --region "$AWS_REGION"
if bucket_exists "$artifact"; then
    region=$(aws s3api get-bucket-location --bucket "$artifact" --query LocationConstraint --output text)
    [[ "$region" == "$AWS_REGION" ]] || stop "Artifact bucket $artifact is in $region, expected $AWS_REGION."
else
    aws s3api create-bucket --bucket "$artifact" --region "$AWS_REGION" --create-bucket-configuration "LocationConstraint=$AWS_REGION"
fi
if ! sam deploy --stack-name "$stack" --s3-bucket "$artifact" --template-file template.yaml \
        --region "$AWS_REGION" --capabilities CAPABILITY_IAM \
        --parameter-overrides "AlertEmail=$ALERT_EMAIL" \
        --no-confirm-changeset --no-fail-on-empty-changeset; then
    status=$(aws cloudformation describe-stacks --stack-name "$stack" \
        --query 'Stacks[0].StackStatus' --output text 2>&1 || true)
    if [[ "$status" == UPDATE_ROLLBACK_COMPLETE ]]; then
        stop "Deploy lỗi; stack đã quay về bản trước (UPDATE_ROLLBACK_COMPLETE). Gửi dòng lỗi đầu tiên ở trên."
    fi
    stop "Deploy lỗi; trạng thái stack hiện là: $status. Chưa chắc đã quay về bản trước: kiểm tra Events trên CloudFormation trước khi làm gì tiếp."
fi
aws cloudformation describe-stacks --stack-name "$stack" \
    --query 'Stacks[0].Outputs' --output json > "$layer_build/outputs.json"
python3 - "$layer_build" <<'PY'
import json
import sys
from pathlib import Path

work = Path(sys.argv[1])
outputs = {item['OutputKey']: item['OutputValue']
           for item in json.loads((work / 'outputs.json').read_text())}
config = {field: outputs[key] for field, key in {
    'apiUrl': 'ApiUrl', 'redirectUri': 'WebUrl', 'cognitoDomain': 'CognitoDomain',
    'clientId': 'CognitoClientId', 'region': 'Region', 'imagesBucket': 'ImagesBucketName',
}.items()}
assert config['region'] == 'ap-southeast-2', 'Output stack không ở Sydney'
(work / 'config.json').write_bytes((json.dumps(config) + '\n').encode('utf-8'))
keys = ('WebBucketName', 'WebBucketDomain', 'DistributionId', 'WebUrl', 'ApiUrl', 'UserPoolId', 'SmokeClientId')
(work / 'web-output').write_bytes(''.join(outputs[key] + '\n' for key in keys).encode('utf-8'))
PY
mapfile -t web_output < "$layer_build/web-output"
web_bucket=${web_output[0]} web_bucket_domain=${web_output[1]} distribution=${web_output[2]}
web_url=${web_output[3]} api_url=${web_output[4]} pool=${web_output[5]} smoke_client=${web_output[6]}

publish() {
    aws s3 cp "$1" "s3://$web_bucket/${1##*/}" --content-type "$2" --cache-control "$3" --only-show-errors
}
# Phông tự lưu trên web vì CSP chỉ cho tải tài nguyên nội bộ.
for font in "${fonts[@]}"; do
    aws s3 cp "$font" "s3://$web_bucket/fonts/${font##*/}" --content-type font/woff2 \
        --cache-control 'public, max-age=604800' --only-show-errors
done
publish web/client.js 'text/javascript; charset=utf-8' 'no-cache'
publish web/app.js 'text/javascript; charset=utf-8' 'no-cache'
publish web/styles.css 'text/css; charset=utf-8' 'no-cache'
publish "$layer_build/config.json" application/json 'no-store'
publish web/index.html 'text/html; charset=utf-8' 'no-cache'

invalidation=$(aws cloudfront create-invalidation --distribution-id "$distribution" \
    --paths '/*' --query Invalidation.Id --output text)
aws cloudfront wait invalidation-completed --distribution-id "$distribution" --id "$invalidation"

curl --fail --silent --show-error --max-time 20 "$web_url" -o "$layer_build/site.html"
cmp -s web/index.html "$layer_build/site.html" || stop "CloudFront chưa trả đúng index.html vừa tải lên."
curl --fail --silent --show-error --max-time 20 "${web_url}config.json" -o "$layer_build/site-config.json"
cmp -s "$layer_build/config.json" "$layer_build/site-config.json" || stop "CloudFront chưa trả đúng config.json vừa tải lên."
for script in app.js client.js; do
    curl --fail --silent --show-error --max-time 20 "${web_url}${script}" -o "$layer_build/$script"
    cmp -s "web/$script" "$layer_build/$script" || stop "CloudFront chưa trả đúng $script vừa tải lên."
done

http_status() { curl --silent --show-error --max-time 20 -o /dev/null -w '%{http_code}' "$@"; }
[[ "$(http_status "https://$web_bucket_domain/index.html")" == 403 ]] || stop "S3 web cần trả 403 khi truy cập trực tiếp."
[[ "$(http_status -X POST "$api_url/sessions")" == 401 ]] || stop "POST /sessions cần trả 401 khi thiếu token."
[[ "$(http_status "$api_url/sessions/unauthenticated-probe")" == 401 ]] || stop "GET /sessions/{id} cần trả 401 khi thiếu token."

# Hai route có JWT, còn preflight của trình duyệt phải đi qua CORS công khai.
origin=${web_url%/}
curl --fail --silent --show-error --max-time 20 -X OPTIONS "$api_url/sessions" \
    -H "Origin: $origin" -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: authorization,content-type' -D "$layer_build/preflight" -o /dev/null
tr -d '\r' < "$layer_build/preflight" | grep -Fxi "access-control-allow-origin: $origin" >/dev/null \
    || stop "API chưa cho phép CORS từ CloudFront."

printf '\nPASS hạ tầng: CloudFront -> S3 riêng tư; API yêu cầu JWT và CORS đúng origin.\n'
printf 'WebUrl: %s\nUserPoolId: %s\n' "$web_url" "$pool"
python3 tools/smoke-sydney.py monitor inspect "$stack" \
    || stop "Stack đã deploy, nhưng kiểm tra CloudWatch/SNS thất bại."
if [[ -z ${DEMO_EMAIL:-} ]]; then
    printf '\nĐể tạo tài khoản đăng nhập web, chạy hai lệnh từ thư mục này:\n'
    printf '%s\n' "read -r -p 'Email demo: ' DEMO_EMAIL"
    printf 'DEMO_EMAIL="$DEMO_EMAIL" python3 tools/smoke-sydney.py invite %q\n' "$pool"
fi
printf '\nĐang thử luồng xử lý ảnh trên AWS bằng tài khoản tạm…\n'
if ! SPQC_WEB_ORIGIN="$origin" python3 tools/smoke-sydney.py smoke "$api_url" "$pool" "$smoke_client" tools/sample.jpg; then
    stop "Stack đã deploy, nhưng kiểm thử ảnh thất bại. Xem lỗi phía trên trước khi demo."
fi
if [[ -n ${DEMO_EMAIL:-} ]]; then
    python3 tools/smoke-sydney.py invite "$pool" \
        || stop "Đã kiểm xong luồng ảnh. Lời mời demo lỗi, tạo user trực tiếp trong Cognito."
fi
