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

Chờ policy Production được duyệt và kiểm soát UC01 được bật trên Main CI/CD qua Branch Protection. Khi đủ điều kiện, trình bày PR validation, webhook delivery, Main CI build, Trivy JSON và CycloneDX, decision, registry readback và authorization. Tiếp đến đối chiếu Main CD, Staging digest và smoke test. Dừng tại Manual Production Approval để Project Owner quyết định. Sau approval, đối chiếu Production digest, public endpoints và Release History. Chạy các demo tiêu cực ở lab.

## Khép phiên lab

Thu evidence và log đã lọc, lưu checksum và ledger. Thu hồi token Jenkins của các lab identity và xóa các token file tạm. Dừng agent, controller, registry và realm lab. Giữ manifest, queue history, receipts, source và journal để chạy lại. Nếu demo không đạt, giữ build hiện hữu và sửa trong lab; không chạy lại một release Main để chứng minh lab.
