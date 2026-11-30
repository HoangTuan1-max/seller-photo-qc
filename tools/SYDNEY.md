# Vận hành Seller Photo QC trên CloudShell Sydney

## Deploy và thử demo

Lấy mã nguồn bằng Git theo README hoặc giải nén gói triển khai, rồi chạy `bash tools/run-sydney.sh` từ thư mục chứa `template.yaml`. Nhập email nhận cảnh báo SNS khi script hỏi, rồi xác nhận deploy. Dùng lại địa chỉ đã đăng ký nếu cập nhật stack sau này. Script cập nhật stack `spqc`, in `WebUrl` và `UserPoolId`, kiểm cấu hình giám sát rồi kiểm luồng tải ảnh với một tài khoản Cognito tạm. Bài thử kiểm ảnh mới gọi Rekognition, ảnh trùng lấy từ cache và bản JPEG sửa tải được bằng URL ký. Dòng `PASS xử lý ảnh` xuất hiện sau khi tài khoản tạm đã được dọn.

Người dùng mới bấm **Tạo tài khoản miễn phí** trên web, nhập email và mật khẩu ở trang Cognito, rồi xác minh email bằng mã Cognito gửi. Tài khoản đã có tiếp tục dùng **Đăng nhập**.

Email SNS dành cho cảnh báo. Nếu cần mời riêng một tài khoản demo, có thể yêu cầu Cognito gửi mật khẩu tạm:

```bash
read -r -p 'Email demo: ' DEMO_EMAIL
DEMO_EMAIL="$DEMO_EMAIL" bash tools/run-sydney.sh
```

Nếu đã deploy, dùng hai lệnh tạo user mà script in ra. Nếu thư chưa đến, có thể tạo user trong Cognito Console bằng mật khẩu tạm do bạn đặt. Mở `WebUrl`, đăng nhập bằng tài khoản demo, đổi mật khẩu lần đầu và tải ảnh để kiểm Managed Login cùng luồng trên trình duyệt thật.

### Chạy lại riêng bài kiểm ảnh

Khi stack đã cập nhật và có `PASS hạ tầng`, chạy trong thư mục vừa giải nén để lấy thông tin từ stack hiện tại và thử lại luồng ảnh:

```bash
python3 tools/smoke-sydney.py smoke-stack spqc
```

Bài kiểm tạo rồi dọn một user Cognito tạm. Nếu bước dọn cũng lỗi, script báo riêng lỗi dọn và giữ lại thông báo lỗi ban đầu.

### Kiểm sửa ảnh trên web

Tạo lô mới bằng ảnh lệch tỉ lệ, ví dụ `tools/sample.jpg` (900×400). Bấm **Xem ảnh đã sửa** để so sánh và đọc kết luận **Bản sửa đạt** hoặc **Bản sửa chưa đạt**. Bấm **Tải bản đã sửa** để lấy JPEG. Bản sửa lưu 7 ngày. Khi mở lại lô, khung so sánh lấy ảnh gốc nếu còn lưu hoặc ảnh thu nhỏ nếu có.

Ảnh thu nhỏ nằm bên trái tên ảnh trong thẻ kết quả. Lô mới có JPEG thu nhỏ lưu 7 ngày trong `thumbs/`. Với lô trước khi có tính năng này, web lấy ảnh gốc còn trong thời hạn 1 ngày, hoặc ảnh bìa đã lưu ngay trên trình duyệt.

Bấm ảnh thu nhỏ để mở **Xem lại ảnh**. Bạn cũng có thể mở bản sửa từ cửa sổ này. Nút cây bút đổi tên ảnh hoặc lô. **Đổi lô** mở các lô gần đây trên cùng trình duyệt.

**Xóa ảnh** yêu cầu xác nhận, sau đó bỏ ảnh khỏi kết quả, cập nhật kiểm tra cả lô và dọn tệp ảnh gốc, thu nhỏ, bản sửa. Nếu dọn tệp tạm thời thất bại, web hiện nút **Thử dọn lại**. Khi xóa ảnh bìa, các ảnh còn lại giữ vai trò ảnh phụ đã dùng lúc kiểm.

## Kiểm CloudWatch và email SNS

1. Mở thư **AWS Notification – Subscription Confirmation** cho topic `spqc-alerts` và bấm **Confirm subscription**. Kiểm tra thư rác nếu chưa thấy.
2. Mở CloudWatch Sydney → **Dashboards → `spqc-ap-southeast-2`**. Dashboard có trạng thái bốn alarm, số ảnh, tỉ lệ kết quả, p50/p95, hàng đợi và cache. Tải một lô ảnh trên web để có số liệu mới. Metric và đồ thị có thể cập nhật chậm vài phút.
3. Kiểm tra cấu hình và thử gửi một email bằng CloudWatch. Email thử có dấu `SPQC-TEST-…` trong lý do. CloudWatch tự đánh giá lại trạng thái alarm từ metric thật. Xác nhận đã nhận email trong hộp thư.

```bash
python3 tools/smoke-sydney.py monitor inspect spqc
python3 tools/smoke-sydney.py monitor test-email spqc
```

### Thử retry và DLQ bằng một tin tổng hợp

Thử ngoài thời điểm tải ảnh demo. Chờ ít nhất một phút sau đợt tải cuối để số đếm SQS cập nhật. Lệnh gửi một tin đánh dấu thiếu `Records`, nên Lambda báo lỗi trước khi đọc S3 hoặc DynamoDB. Script kiểm số đếm của hai hàng đợi, trạng thái alarm worker/DLQ và kết nối SQS với Lambda trước khi gửi. Nếu vừa chạy `test-email`, chờ Worker Errors về OK rồi chạy:

```bash
python3 tools/smoke-sydney.py monitor test-retry spqc
```

- Trong log group `/aws/lambda/spqc-check-image-ap-southeast-2`, tìm `MessageId` mà script in và kiểm các dòng `sqs_record_failed` với lượt nhận 1, 2, 3.
- Xem `spqc-worker-errors` báo trước, `spqc-dlq-visible` báo khi tin vào DLQ, thường mất khoảng 18 phút cộng thời gian cập nhật metric. Nếu chạy lệnh lỗi do mất kết nối, kiểm log và queue trước khi gửi một tin nữa.
- Bài thử không tạo phiên ảnh nên không có kết quả `ERROR` trong web. Tin thử giữ trong DLQ theo thời hạn 14 ngày. Khi cần dọn sớm, chỉ xóa tin có nội dung `spqcMonitoringTest` đã đối chiếu với lượt chạy. Tránh purge hoặc redrive cả DLQ.

### Khi CloudFormation báo lỗi

CloudFront, Cognito Essentials và Managed Login v2 được cập nhật cùng stack. Lần chạy trên tài khoản Sydney sẽ xác nhận tài khoản cho phép tạo các tài nguyên này. Nếu cập nhật lỗi, xem tài nguyên báo `CREATE_FAILED` hoặc `UPDATE_FAILED` cùng lý do trong tab **Events** của stack `spqc`.

- `UPDATE_ROLLBACK_COMPLETE` nghĩa là stack đã về trạng thái hoạt động trước lần cập nhật. Đó là `3a` nếu `3a` là bản đang chạy trước đó.
- `UPDATE_ROLLBACK_FAILED` nghĩa là rollback cần được xử lý tiếp. Xem Events trước khi thực hiện thao tác khác với stack.
- Nếu SAM cập nhật xong nhưng bước đăng web hoặc kiểm thử ảnh báo lỗi, lần cập nhật CloudFormation đã hoàn tất. Xem bước script báo lỗi để xử lý tiếp.

## Dọn sau khi kết thúc demo

Chỉ chạy khi đã xác nhận có thể xóa ảnh, kết quả và tài khoản của stack `spqc`. Các lệnh đọc tên hai bucket từ output trong đúng tài khoản CloudShell. Chúng làm rỗng bucket ảnh và bucket web trước khi SAM xóa stack.

```bash
(
  set -euo pipefail
  export AWS_REGION=ap-southeast-2 AWS_DEFAULT_REGION=ap-southeast-2 AWS_PAGER=""
  account=$(aws sts get-caller-identity --query Account --output text)
  stack_output() {
    aws cloudformation describe-stacks --stack-name spqc \
      --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue | [0]" --output text
  }
  web_bucket=$(stack_output WebBucketName)
  images_bucket=$(stack_output ImagesBucketName)
  [[ $web_bucket == spqc-webbucket-* && $images_bucket == "spqc-images-$account" ]]

  aws s3 rm "s3://$web_bucket" --recursive --dryrun
  aws s3 rm "s3://$images_bucket" --recursive --dryrun
  read -r -p 'Gõ XOA-spqc để dọn hai bucket và xóa stack: ' confirm
  [[ $confirm == XOA-spqc ]]

  aws s3 rm "s3://$web_bucket" --recursive
  aws s3 rm "s3://$images_bucket" --recursive
  sam delete --stack-name spqc --region ap-southeast-2
)
```

Bucket đóng gói `spqc-sam-art-<account>` được tạo ngoài stack. Kiểm tra trong S3 sau `sam delete` và chỉ dọn bucket này nếu dành riêng cho Seller Photo QC và không còn cần các gói triển khai trước.

### Các phiên bản Lambda layer được giữ lại

Các phiên bản `spqc-deps-ap-southeast-2` từng báo `DELETE_SKIPPED` ở lát 1 đã được giữ lại ngoài stack. Sau khi xóa stack, liệt kê những phiên bản còn tồn tại:

```bash
aws lambda list-layer-versions --region ap-southeast-2 \
  --layer-name spqc-deps-ap-southeast-2 \
  --query 'LayerVersions[].[Version,LayerVersionArn]' --output table
```

Trong **Lambda → Layers**, chọn đúng layer và số phiên bản để xóa từng bản cũ đã xác nhận hết dùng. Kiểm tra cả các phiên bản hàm đã publish nếu chúng có thể tham chiếu layer này.

### Tài nguyên thử ngày 27/11

Các tài nguyên này được tạo riêng ở Sydney. Kiểm tra từng mục trong đúng tài khoản và dọn nếu còn tồn tại và đã hết dùng.

| Dịch vụ | Tài nguyên | Cách dọn |
| --- | --- | --- |
| S3 | `spqc-test-1` | Kiểm tra chủ sở hữu và Region, sao lưu dữ liệu cần giữ, làm rỗng rồi xóa bucket. |
| SQS | `spqc-test-queue` | Kiểm tra không còn ứng dụng gửi hoặc đọc tin. Xem số tin đang chờ và đang xử lý trước khi xóa hàng đợi. |
| CloudWatch Logs | `/aws/lambda/testing` | Kiểm tra Lambda thử đã ngừng ghi log và lưu log cần giữ trước khi xóa log group. |
