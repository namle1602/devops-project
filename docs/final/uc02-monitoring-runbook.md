# UC02 — Runbook giám sát theo phiên và demo

## Kiến trúc và phạm vi

Máy Windows chạy Docker Compose `uc02-monitoring` với Prometheus, Grafana, Blackbox Exporter, Alertmanager, Python Semantic Probe, evaluator và Primary Inbox. Blackbox kiểm tra reachability riêng. Semantic Probe đọc `/api/info` và `/health`, xác thực TLS cho Production và kiểm tra HTTP, JSON, application, environment, version và Git SHA. Lab dùng marker cố định. Production ghi marker quan sát và đối chiếu với release đã biết trong nghiệm thu. Grafana chỉ bind loopback. SQLite của hai inbox lưu cả lần nhận thô và lần hiển thị theo khóa `session/incident/phase`.

Watcher và Secondary Inbox chạy chung một service systemd độc lập trên vm-jenkins, cùng failure domain với nhau. Hai thành phần vẫn hoạt động khi collector/Primary Inbox trên Windows dừng. Phạm vi nghiệm thu không bao gồm mất vm-jenkins, đồng thời mất hai host hoặc mất toàn Tailnet. Hai inbox lưu receipt tại từng host. B5 bổ sung hai đường SMTP chọn bật theo phiên. Hai đường dùng chung nhà cung cấp Gmail. Lớp nghiệm thu nhận thư cần bằng chứng trong hộp thư Gmail.

Lab target là Deployment/Service `uc02-fixture` trong namespace `uc02-monitoring-lab`. Port 8081 mô phỏng edge riêng, chuyển tiếp tới ứng dụng trên 8080. Direct witness đi cổng khác tới cùng Pod. Cả hai đường dùng SSH xuyên Tailnet, qua port-forward giới hạn namespace. Điều này phân biệt hỏng proxy fixture với lỗi ứng dụng trong phép thử. Hỏng tuyến SSH chung làm mất cả hai đường và không đủ điều kiện để suy luận B03. Production probe dùng HTTPS công khai theo DNS hiện hành. Monitoring không sở hữu Kubernetes writer.

### Tham số và cách đọc dữ liệu

| Thuộc tính | Giá trị PROPOSED dùng ở lab |
|---|---:|
| Chu kỳ Semantic Probe / heartbeat | 15 giây |
| Timeout Blackbox / ngân sách hai HTTP request bình thường của Semantic Probe | 5 giây / 4,8 giây |
| SERVICE_FAILURE pending / recovery | 45 giây / 4 mẫu tốt fresh liên tiếp |
| NO_DATA / heartbeat TTL | 30 giây / 60 giây |
| Alertmanager group wait / repeat | 5 giây / 10 phút |
| Mục tiêu detection / recovery trong contract | 120 giây |
| B01 baseline / B02 và B03 fault | ≥240 giây và ≥16 mẫu tốt / ≥180 giây |

Panel Semantic probe duration (ms) đo thời gian của cả lượt probe, gồm mạng/TLS, đọc và xác thực phản hồi. Probe gọi /api/info trước, rồi gọi /health nếu hợp đồng của /api/info đạt. HTTP status lấy từ /api/info. Màu xanh lá cho 2xx, cam cho 4xx, đỏ cho 5xx. Khi chưa nhận HTTP response, panel hiện No HTTP response. `-1` trong panel TLS lab là không áp dụng do HTTP qua tunnel. HTTP code 0 biểu thị chưa nhận HTTP response. Mất mẫu quá 30 giây đưa availability về NO DATA. Mất chính evaluator hoặc exporter tạo khoảng trống trong Grafana. Watcher heartbeat age tính bằng giây kể từ ACK của watcher. No ACK hoặc khoảng trống cần kiểm tra watcher và đường hầm SSH. Secondary Inbox xác nhận MONITOR_LOSS. Current incident state phân biệt SERVICE_FAILURE và NO_DATA. Incident state history tách theo target, loại cảnh báo và session. Clear sau Open trong cùng session là phục hồi. Recovery chỉ hiển thị khi đủ mẫu mới và receiver nhận proof. Raw delivery retry có thể xuất hiện nhiều lần trong audit mà inbox chỉ hiển thị một lần mỗi phase.

## Vận hành từ Windows

Mở PowerShell 7 hoặc Windows PowerShell 5.1, chạy từ worktree UC02 trên D:. Các lệnh dưới đây chạy trực tiếp trong shell hiện tại. Nếu Execution Policy chặn script, kiểm tra Get-ExecutionPolicy -List và chỉ đặt policy cho Process bằng Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned. Policy này hết hiệu lực khi đóng cửa sổ. Nếu Group Policy quản lý máy chặn script, xử lý qua quản trị viên máy. Bật Docker Desktop và kết nối Tailscale. Các SSH key và known-hosts hiện có được dùng tại máy vận hành. Token watcher, token fixture, token Primary và mật khẩu Grafana được giữ trong thư mục runtime riêng được Windows ACL bảo vệ, ngoài Git. Tại vm-jenkins, `uc02-watcher.service` phải enabled và active. Sau bảo trì, nếu cần khôi phục service, chạy `sudo systemctl enable --now uc02-watcher` trên vm-jenkins. Start kiểm tra kết nối watcher và ACK mới trước khi xác nhận phiên sẵn sàng. Với lab, chạy thêm `uc02-fixture-forward.service` trên vm-k3s. Service forwarder cần kubeconfig lab ngắn hạn. Khi hết hạn, chạy `sudo sh issue-forwarder.sh` trên vm-k3s trong phiên quản trị đã có, rồi restart riêng `uc02-fixture-forward.service`. Script tạo token chỉ cho ServiceAccount lab, không đưa nội dung token ra stdout.

```powershell
$runtime = 'D:/Codex-Workspace/uc02-runtime'
& ./lab/monitoring/session.ps1 -Action Start -Mode lab -Runtime $runtime
& ./lab/monitoring/session.ps1 -Action Status -Runtime $runtime
```

Nếu cần chuyển từ lab sang Production, thu evidence và stop phiên hiện hành trước khi dùng `-Mode production`. Giữ một session ID duy nhất trong vòng đời mỗi lần chạy. Start lặp lại cùng mode giữ session đang active. Khi watcher báo session khác còn active, kiểm tra máy sở hữu và kết thúc phiên đó theo đúng quy trình. Warm-up đến khi thấy mẫu mới, Watcher heartbeat age giảm lại theo chu kỳ và inbox có positive control. Harness tự chờ baseline B01 theo contract.

| Màn hình | URL |
|---|---|
| Grafana Lab | http://127.0.0.1:19300/d/uc02-lab |
| Grafana Production | http://127.0.0.1:19300/d/uc02-production |
| Primary Inbox | http://127.0.0.1:18995/receipts |
| Secondary Inbox | http://127.0.0.1:18994/receipts |
| Alertmanager | http://127.0.0.1:19093 |
| Prometheus Targets | http://127.0.0.1:19090/targets |

## Phiên email B5

[Nhập và xoay App Password](uc02-email-credentials.md) trước khi bật email. Chỉ thực hiện thử lỗi với session lab. Chạy lệnh từ PowerShell 5.1 hoặc PowerShell 7:

```powershell
$runtime = 'D:/Codex-Workspace/uc02-runtime'
& ./lab/monitoring/session.ps1 -Action Start -Mode lab -EnableEmail -Runtime $runtime
python -u lab/monitoring/acceptance_email.py --runtime $runtime --output D:/Codex-Workspace/uc02-runs/b5-session
& ./lab/monitoring/session.ps1 -Action Stop -Runtime $runtime
```

Các subject demo bắt đầu bằng `[UC02 LAB]`. Đối chiếu FIRING/RESOLVED của từng Incident ID với receipt trong Primary Inbox, hoặc với `/mail-audit?session=<id>` trên Watcher. Short demo có thể chọn một kịch bản B02 trong phần bên dưới khi session đã bật email. Email RESOLVED đến sau bốn mẫu tốt được xác minh. Duy trì một lỗi quan sát trong cửa sổ demo để kiểm tra deduplication. E06 chạy hai phép thử riêng. Dừng Alertmanager trong khi evaluator vẫn gửi heartbeat để kiểm tra PRIMARY_DELIVERY_LOSS. Dừng cả hai để kiểm tra MONITOR_LOSS. Chờ Watcher ghi SMTP 250 khi kênh chính còn ngừng. Sau khi khôi phục, chờ bốn heartbeat hợp lệ rồi đối chiếu thư RESOLVED với cùng Incident ID.

Nếu Inbox hiện rỗng, truy vấn `/receipts?session=<id>` với ID của lượt demo và kiểm tra `/audit?session=<id>` nếu cần. Phiên Production hoặc phiên mới có thể có 0 receipt dù demo lab đã giao nhận trước đó. Email mang trạng thái SMTP được chấp nhận có thể vẫn phải tìm trong Gmail Spam hoặc All Mail. Mã SMTP 535 yêu cầu kiểm tra tài khoản gửi và App Password tương ứng. STARTTLS lỗi cần kiểm tra DNS, TCP 587 và hostname certificate. Nếu watcher mất kết nối do Gmail đổi IP, áp dụng hướng dẫn làm mới danh sách IP trong tài liệu credential.

Có thể bật phiên Production bằng cách đổi `-Mode lab` thành `-Mode production` sau khi đã dừng phiên lab. Production chỉ được giám sát qua endpoint read-only. Trong Gmail, tìm theo subject và Incident ID. Ghi số thư từng trạng thái và thời điểm nhận kèm múi giờ. Cặp FIRING/RESOLVED của mỗi incident phải khớp với log SMTP và Inbox UC02. Báo PASS giao nhận end-to-end sau khi người nhận xác nhận.

## Demo trực tiếp

Chỉ mở dashboard **Controlled Lab** khi thực hiện lỗi. Lệnh harness chỉ nhận session có prefix `lab-`. Các ID không có trong allowlist của script bị từ chối. Host SSH đã biết là mặc định cho B03. Dùng một thư mục kết quả mới cho mỗi lần chạy.

```powershell
python -u lab/monitoring/acceptance.py --runtime $runtime --output D:/Codex-Workspace/uc02-runs/demo-503 B02-503
```

1. **HTTP 503.** Quan sát ô HTTP status chuyển 503 và Semantic Validation chuyển từ 1 sang 0. Primary Inbox hiển thị một `SERVICE_FAILURE firing`. Sau 180 giây lỗi, script trả fixture về healthy và inbox ghi một `resolved` khi đủ bốn mẫu mới.
2. **HTTP 200 sai contract.** Chạy lệnh trên với thư mục output mới và scenario `B02-semantic`. Ô HTTP status vẫn 200 trong khi Semantic Validation chuyển 0. Mở `results.json` để xem `invalid_body`, firing và resolved.
3. **Mất monitoring.** Chạy `B04` với output mới. Mở hai inbox trước khi chạy. Sau khi probe dừng, Primary Inbox ghi `NO_DATA` và không đóng incident đang mở. Khi thử dừng Primary Inbox rồi dừng evaluator, Secondary Inbox lần lượt ghi `PRIMARY_DELIVERY_LOSS` và `MONITOR_LOSS`. Các lần dừng chỉ tác động container UC02.
4. **Production read-only.** Chuyển mode và mở dashboard Production. Đối chiếu version/SHA với `/api/info` và Release History, xem TLS và sample freshness. Có thể trích v45 đã ghi trong evidence để trình bày phiên nghiệm thu mà không cần phát hành release mới.

Để lặp formal acceptance, bỏ đối số cuối để chạy lần lượt B01, B02-503, B02-semantic, B03, B04. B01 có 240 giây baseline và positive delivery control. B03 giữ lỗi proxy ≥180 giây và so Pod/Deployment/EndpointSlice cùng từng cặp external/direct. Luồng demo ngắn có thể chọn một hoặc hai tình huống, dùng evidence có sẵn cho các tình huống còn lại.

```powershell
& ./lab/monitoring/session.ps1 -Action Collect -Runtime $runtime -EvidenceDir D:/Codex-Workspace/uc02-runs/session-snapshot
& ./lab/monitoring/session.ps1 -Action Stop -Runtime $runtime
```

Stop gửi `/end` đã xác thực đến watcher rồi mới dừng Compose và tunnel theo PID đã đối chiếu. Volumes và evidence được giữ. Watcher trên vm-jenkins vẫn chạy nhẹ để đọc lịch sử và nhận session mới. Sau buổi demo cuối có thể dừng riêng watcher và port-forward bằng `systemctl stop` trên host tương ứng.

## Xử lý lỗi và hoàn tác

- **Grafana trống.** Mở Prometheus Targets, sau đó `Status`. Kiểm tra đúng mode, thời điểm scrape cuối, trạng thái probe/evaluator và kết nối tunnel. No data là trạng thái riêng.
- **Lab fixture unreachable.** Kiểm tra listener 18991/18992 trên vm-k3s, expiry kubeconfig lab, trạng thái forwarder và Pod. Chỉ cấp lại token của ServiceAccount lab tương ứng nếu hết hạn.
- **Secondary Inbox trống.** Kiểm tra watcher systemd, SSH tunnel 18994 và session/heartbeat. Nếu failure domain gồm vm-jenkins, kết quả ngoài phạm vi failover đã thử.
- **Dừng demo giữa chừng.** Harness trả fixture về healthy và khởi động lại các container test trong `finally` đối với lỗi xử lý được. Nếu bị ngắt cưỡng bức, khôi phục fixture bằng `POST /control` với mode `healthy` và token từ file runtime trong một process cục bộ. Sau đó thực hiện Stop chuẩn.
- **Rollback UC02.** Kết thúc phiên trước, dừng stack theo project ID, dừng hai service riêng và giữ evidence. Có thể thu hồi token lab bằng hết hạn, hoặc xóa đối tượng ServiceAccount của riêng UC02 khi ngừng hẳn fixture. Không chạy prune hoặc xóa volumes để reset dedup. Runtime Production và luồng CI/CD không tham gia hoàn tác UC02.
