# F3 · GitHub Webhook lab và kế hoạch cutover

Receiver lab lắng nghe HTTP trên `127.0.0.1`, path `/webhook/github`. Receiver kiểm HMAC-SHA256 trên raw bytes bằng so sánh constant-time, chỉ nhận `push` cho repo/ref trong allowlist và commit SHA hợp lệ. Body có giới hạn cấu hình và được đọc đủ theo Content-Length. Receiver lưu dữ liệu chuẩn hóa, dấu vân tay body và audit. Secret, signature và raw payload không đi vào log/SQLite. Job đích lấy từ [cấu hình lab](../../lab/webhook/config.example.yaml). Các trường override dispatch top-level bị từ chối. [GitHub signature validation](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)

| Thành phần | Hành vi |
| --- | --- |
| Receiver | `202` sau khi commit delivery, event và audit SQLite. Redelivery cùng ID/body hoặc delivery mới cùng repo/ref/SHA trả `200` với lý do duplicate. ID đã gắn với nội dung khác trả `409`. Khi SQLite từ chối commit, receiver trả `503`. |
| Queue | Một delivery ID được gắn vào một event key. Event key là hash chuẩn hóa repository/ref/SHA theo cách dùng ở F1. SQLite lưu timestamps UTC dạng Unix seconds, trạng thái, lần thử, mapping và receipt. Claim được commit trước khi gọi sink. |
| Consumer | `once` lấy tối đa một event READY đến hạn, xác nhận mapping không đổi và gọi mock adapter. Lỗi chắc chắn trước submission được retry theo delay và giới hạn attempts. Timeout, lỗi mơ hồ và ACK sai correlation giữ ACK_UNKNOWN. CLAIMED còn sau restart được giữ để đối soát. |
| Mock sink | DB SQLite riêng lưu synthetic build receipt gồm event key, delivery ID, commit, job và mock build ID. [Jenkinsfile lab](../../lab/jenkins/Jenkinsfile.webhook-sink) là job sink tùy chọn cho pha tích hợp sau. |

F3 chỉ chuyển Git SHA và metadata nguồn. Build outcome, artifact digest và release descriptor vẫn thuộc bước build đã thực sự chạy. Local queue và mock sink xác nhận hành vi trong một môi trường thử. Jenkins thật cần receipt và idempotency được kiểm chứng riêng.

## Chạy cục bộ

Tạo venv nếu chưa có dependencies, từ root repository:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app/requirements.txt -r tools/final/requirements.txt -r lab/webhook/requirements.txt
.\.venv\Scripts\python.exe -m pytest -q app/tests k8s/scripts/test_record_release.py tests/final
```

Terminal A đặt secret thử rồi chạy receiver. Trong Terminal B, dùng cùng secret thử để ký fixture và gửi vào loopback. Ví dụ PowerShell, từ root repository:

```powershell
$env:F3_WEBHOOK_SECRET = 'local-demo-only'
.\.venv\Scripts\python.exe -m tools.final.webhook_receiver
```

```powershell
$env:F3_WEBHOOK_SECRET = 'local-demo-only'
$fixture = (Resolve-Path -LiteralPath 'tests/final/fixtures/f3-push.json').Path
$body = [IO.File]::ReadAllBytes($fixture)
$key = [Text.Encoding]::UTF8.GetBytes($env:F3_WEBHOOK_SECRET)
$mac = [Security.Cryptography.HMACSHA256]::HashData($key, $body)
$headers = @{
    'X-Hub-Signature-256' = 'sha256=' + [Convert]::ToHexString($mac).ToLowerInvariant()
    'X-GitHub-Event' = 'push'
    'X-GitHub-Delivery' = [Guid]::NewGuid().ToString()
}
Invoke-RestMethod -Uri 'http://127.0.0.1:8763/webhook/github' -Method Post -ContentType 'application/json' -Headers $headers -Body $body
.\.venv\Scripts\python.exe -m tools.final.webhook_consumer once
.\.venv\Scripts\python.exe -m tools.final.webhook_consumer inspect
```

Fixture là push tổng hợp dùng SHA tham chiếu F1. Chạy lại với cùng payload tạo duplicate ngay cả khi GUID khác. Để tách lượt thử, dùng file queue và mock DB mới qua `--db` và `--mock-db`. Không xóa state để thử lại một delivery đang CLAIMED/ACK_UNKNOWN. Dừng worker tương ứng, đối chiếu key trong queue/audit với receipt của đích. Nếu kết quả chưa xác minh, giữ event để review. Việc requeue sau đối soát cần quyết định riêng.

## Checklist tích hợp thật sau phê duyệt

1. **GitHub.** Repository owner thêm webhook cho đúng repo, chọn JSON và chỉ đăng ký push. Dùng endpoint HTTPS relay đã duyệt, bật xác minh TLS và đặt secret ngoài source control. Đối soát delivery ID và kết quả ở trang delivery. Có quy trình redelivery theo receipt. Local receiver đang giới hạn chỉ push nên nếu GitHub gửi ping, phép ping cần được xử lý như một kiểm tra riêng trong tích hợp. [GitHub webhook best practices](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks) · [Webhook events](https://docs.github.com/en/webhooks/webhook-events-and-payloads#push)
2. **HTTPS relay.** Đặt HTTPS ingress ở relay, giữ Jenkins Controller trên private network. TLS terminate tại ingress đã duyệt, bảo toàn raw body/signature đến service private hoặc loopback. Áp dụng body limit, timeout, rate limit và ACL cho disk SQLite, logs và secret. Benchmark thời gian từ nhận đến trả 2xx sau commit. Đo kích thước payload để chốt limit thay vì mặc định thông số lab.
3. **Consumer và Jenkins private.** Đặt consumer ở mạng được duyệt. Consumer đi outbound tới dịch vụ dequeue/claim private của relay qua lớp xác thực đã duyệt, rồi gọi Jenkins qua đường private. SQLite local không dùng làm file chia sẻ xuyên mạng. Scope quyền gọi đúng job lab trước. Nối delivery ID, commit SHA, event key với Jenkins queue/build receipt. Xác minh Jenkins chạy đúng SHA đã khai, thay vì mặc định lấy HEAD mới hơn lúc bắt đầu.
4. **Mapping và PR Validation.** Allowlist đúng repo và `refs/heads/main`. Mapping duyệt riêng cho push → Main CI trong tương lai. Job Multibranch PR Validation giữ luồng PR riêng. Dùng receipt sample để đo giao cố định, trùng, redelivery và ảnh hưởng khi relay/consumer mất.
5. **Shadow.** Giữ Poll SCM đang hoạt động. Receiver thu event đã duyệt song song, consumer chỉ dùng mock sink hoặc ghi receipt giả lập ở lab. So repo/ref/SHA và timestamp với run Poll SCM để xác định commit bị bỏ qua, delivery chậm và trường hợp một commit có nhiều delivery ID. Đưa restart, timeout và ACK_UNKNOWN vào diễn tập lab.
6. **Cutover.** Owner ký kết quả shadow và quyền job riêng, chốt cách khóa chung theo repo/ref/SHA nếu cần chuyển giao. Drain hoặc đối chiếu queue tại cutoff, xử lý CLAIMED/ACK_UNKNOWN, rồi chỉ bật một đường dispatch Main CI. Ghi thời điểm tắt Poll SCM/bật đường webhook và theo dõi receipt, duplicate, backlog. Điều kiện đạt do owner chốt sau benchmark.
7. **Rollback.** Dừng cấp claim webhook tới Main CI, giữ audit và các claim chưa rõ, đối chiếu Git SHA đã được Jenkins chấp nhận. Khôi phục cấu hình Poll SCM đã ghi nhận và xác minh chỉ có một nguồn dispatch active. Quyết định requeue cho từng event chưa xác minh sau đối soát, tránh gửi lại theo timer.

Các bước triển khai live vẫn chờ duyệt. Kiểm thử đã làm ở F3 dùng loopback, SQLite và Python mock sink.

## Tuyến live Batch 2

GitHub POST payload JSON đã ký SHA-256 đến đúng `/github-webhook/` qua HTTPS. Nginx trên vm-k3s chuyển path này đến bridge loopback. Bridge xác minh chữ ký, từ chối payload lỗi, lọc repo/ref, giữ delivery ID và chuyển nguyên payload hợp lệ đến Jenkins qua mạng private. GitHub Branch Source tiếp tục quyết định PR revision cần checkout. GitHub push trigger của Main CI tiếp tục sử dụng GitSCM và branch `main`. UI, API và các endpoint quản trị Jenkins không thuộc tuyến public.

- `push` ngoài `main` trả trạng thái bỏ qua. Một push `main` được theo dõi theo repository/ref/SHA. Redelivery cùng ID và delivery mới cho cùng key đã nhận thành công đều không gửi lại Jenkins.
- Receipt `NATIVE_ACK` xác nhận Jenkins đã nhận HTTP, không thay cho build receipt. Đối chiếu delivery ID, SHA và cause trong Jenkins để xác nhận build thực tế. Nếu nhận `ACK_UNKNOWN`, đối chiếu queue, build và SHA trước khi quyết định xử lý lại; không tự gửi lại khi trạng thái còn mơ hồ.
- Cấu hình triển khai nằm trong `ops/webhook`. Bridge yêu cầu secret file ở ngoài repo, dùng systemd credential, giữ SQLite riêng và chỉ lắng nghe loopback. Secret Jenkins ở scope SYSTEM. Nginx giữ giới hạn kích thước 1 MiB và ghi log delivery ID, loại event và HTTP status.
- Khi rollback, giữ dữ liệu receipt, sao lưu cấu hình trạng thái hiện tại, bỏ route riêng và kiểm tra cú pháp Nginx trước reload. Tắt webhook hoặc native push trigger tương ứng, phục hồi Poll SCM/periodic indexing theo backup và đối chiếu SHA đang chờ. Giữ phê duyệt thủ công Production.
