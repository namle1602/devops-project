# UC01 operator demo

## Phạm vi

Chạy trên Jenkins lab 2.580.1 trong network namespace riêng, Trivy 0.77.0 và Distribution loopback trên vm-jenkins. Dùng controller home của lab đã có, không dùng agent Main CI hoặc Production. Policy trong `lab/security/policy.lab.yaml` là TEST_ONLY, chặn HIGH/CRITICAL, freshness 24 giờ và HOLD nếu UNKNOWN còn ảnh hưởng đến quyết định cấp quyền.

## Preflight

- Khởi động controller lab và agent lab, registry TLS và token realm dành cho verifier. Dùng cấu hình đã lưu trong handover. Xác nhận Jenkins controller có 0 executor, agent lab online và Main Jenkins nằm ngoài network namespace. Không đổi ACL hoặc credential của Main.
- Ghim source bằng Git blob và checksum. Sử dụng byte từ Git object cho fixture text; Git archive trên Windows có thể dùng CRLF theo cấu hình EOL. So sánh revision ghim trong build provenance, manifest ở Jenkins và hash JUnit.
- Xin token lab mới trong một maintenance session. Giữ scope publisher `uc01-quarantine/fixture` chỉ có pull/push, verifier pull, evaluator chỉ đọc Jenkins metadata, coordinator chỉ POST job `UC01-Lab/sink`. Giữ token ở file cục bộ có ACL/ownership phù hợp. Không gửi token vào Jenkins parameters, process argv, console hoặc báo cáo.
- Trước mỗi run, đối chiếu nguồn DB tin cậy mới nhất và hash DB bytes, kiểm `UpdatedAt` và tuổi DB dưới policy bằng đồng hồ UTC thực. Dùng detector thử lỗi hoặc thời điểm đánh giá có gắn nhãn cho stale test. Giữ nguyên metadata DB thật.
- Mở Jenkins QueueListener và registry access log. Chạy positive control trước các case từ chối. Thu thời điểm bắt đầu, terminal, cuối quan sát và watermark export. Tách run ngoài phạm vi dựa trên full job name, queue ID và timestamps.

## Demo lab

| Kịch bản | Bước quan sát | Kết quả |
| --- | --- | --- |
| A01 ALLOW | Trigger `UC01-Lab/build` từ lab controller, lấy build number. Kiểm `out/provenance.json`, `out/junit.xml`, OCI tar và digest. Chạy scanner sandbox và evaluator có quyền đọc. Chỉ chạy publisher nếu quyết định mới còn hiệu lực. Sau đó lấy bytes bằng Skopeo với verifier, đối chiếu digest, cho coordinator chạy qua SQLite journal. | Một manifest PUT cho run, một enqueue 201 vào sink, một receipt có đúng authorization hash và replay key. |
| A01 ACK_UNKNOWN | Dùng build identity mới, giữ cùng source và fixture đã kiểm. Bật fault tại callback acknowledgement. | Một sink build thực đã được đối soát qua audit. Coordinator ghi HOLD / ACK_UNKNOWN và không gửi lại khi replay. |
| A01 digest drift | Chạy `python -m pytest -q tests/final/test_release_gate.py -k "drift or rescan"` từ worktree để tái hiện digest đổi và quyết định lại trong replay harness. | Digest đổi HOLD cho tới khi re-scan đúng subject. Replay ALLOW cấp đúng digest, replay BLOCK giữ quarantine và không phát hành authorization. |
| A02 BLOCK | Scan OCI archive v42 đã lưu và normalize với JUnit CI #42 đúng lineage. Chạy lại lane policy fixture HIGH có cùng audit. | Cả hai lane BLOCK / POLICY_FINDING và không có authorization, manifest write hoặc enqueue sink trong cửa sổ tương ứng. |
| A03 HOLD/BLOCK | Dùng timeout thật của Trivy với giới hạn cố ý rất ngắn cho transient. Dùng controlled clock cho stale, mutate bản copy fixture cho malformed và sai subject. Dùng waiver hết hạn cho case BLOCK. | Transient thử hai lần, một retry. Bốn HOLD có reason riêng. Waiver hết hạn BLOCK. Cả năm case không publish hoặc enqueue. |
| A03 waiver | Dùng build identity mới, benign fixture và đúng scope waiver thử nghiệm trên synthetic finding. | ALLOW_WITH_EXCEPTION, một authorization, một enqueue và một receipt. |

Mở decision, manifest readback, QueueListener và receipt theo tên case/run ở handover. Để chạy lại, dùng build number mới từ job cố định, output path mới và khởi tạo token còn hạn. Dùng lại ledger đã có. Khi mất ACK, tìm queue ID và receipt trước mọi quyết định tiếp theo; không gửi lại cùng key. Khi scan hoặc auth hết hạn, giữ HOLD và đánh giá lại từ cùng immutable subject.

## Demo live

Policy Production `uc01-production-v1` đã được Project Owner duyệt. Activation chờ kiểm tra credential GHCR dành riêng cho publisher và cutover qua Branch Protection.

1. Trong GitHub, tạo PAT classic hạn ngắn bằng [trang chọn write:packages](https://github.com/settings/tokens/new?scopes=write:packages). Kiểm tra tài khoản có quyền ghi package `namle1602/devops-flask-app` và token chỉ có `write:packages` cùng quyền đọc package đi kèm. Trong Jenkins mở **Release-Gate → Credentials → Folder → Add Credentials**, chọn **Username with password** và nhập trực tiếp token vào Password. ID là `uc01-ghcr-publisher`. Giữ job gate disabled cho đến khi kiểm tra xong.
2. Trong cửa sổ cutover, đối soát Main queue và webhook ledger, kiểm credential scope và lưu backup cấu hình. Sau khi PR required check đạt và operator sẵn sàng cho Manual Approval, thu hồi publisher credential khỏi Main CI, mở gate và merge qua Branch Protection. Giữ đường dispatch ở trạng thái fail-closed nếu một bước không đạt.
3. Mở Jenkins Main CI build và `Release-Gate/uc01-publish` tương ứng. Xem `ci-run.json`, `junit.xml`, `manifest.json`, `database.json`, `vuln.json`, `sbom.json`, `decision.json`, `registry-manifest.json` và `permit.json`. Đối chiếu source SHA, CI build, policy/DB pin, manifest/platform digest và gate run. Dùng registry digest bất biến trong dữ liệu đối chiếu. BLOCK/HOLD phải dừng trước publish hoặc dispatch.
4. Trong Main CD, kiểm stage xác thực permit trước Staging, kiểm smoke và Pod imageID, rồi dừng tại **Manual Production Approval**. Operator chọn Approve hoặc Reject trên Jenkins. Sau Approve, đối chiếu Production rollout và Release History. Chạy các demo từ chối trong lab.
5. Nếu credential bind, digest readback, upstream, chữ ký hoặc expiry sai, dừng ở trạng thái đóng. Đối soát claim theo CI build và registry metadata trước mọi retry. Nếu cần rollback cấu hình, disable gate và giữ dispatch, dùng bản backup để phục hồi cấu hình hợp lệ, rồi đối soát queue và v42. Khôi phục đường publish cũ thiếu gate cần quyết định riêng.

## Khép phiên lab

Thu evidence và log đã lọc, lưu checksum và ledger. Thu hồi token Jenkins của các lab identity và xóa các token file tạm. Dừng agent, controller, registry và realm lab. Giữ manifest, queue history, receipts, source và journal để chạy lại. Nếu demo không đạt, giữ build hiện hữu và sửa trong lab; không chạy lại một release Main để chứng minh lab.
