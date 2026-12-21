# UC01-B1 · Offline gate contract

Scope **OFFLINE_TEST_ONLY**. Baseline source `220f5e9d4585bbae48368c2f9a9829835257495c`. Các outcome từ policy mẫu phục vụ fixture. Severity thresholds, freshness và timeout là TEST_ONLY/PROPOSED, dựa theo hợp đồng 12. Source dùng schema release descriptor, `check_artifact` và canonical digest của Foundation. CI lineage, SHA và descriptor hash giữ liên kết với Foundation; manual production approval giữ contract riêng.

## Interface và trust boundary

| Thành phần | Dữ liệu giao nhận | Quyền và trách nhiệm khi sang B2 |
|---|---|---|
| Artifact builder | Immutable descriptor, OCI manifest/index, selected platform, CI lineage, JUnit + SBOM hashes | Không cấp quyền ghi Production. Builder provenance phải được xác minh độc lập. |
| Scanner | Raw normalized JSON chứa source/subject/build hashes, scanner ID/version, DB pin/time, findings | Chỉ đọc artifact đã duyệt; report và policy nằm ngoài quyền sửa của PR/build. B1 dùng fixture, không tích hợp scanner. |
| Evaluator | Policy version/hash, raw report hash, subject và build evidence, waiver metadata, outcome và expiry | Pure offline. B2 phải có đường truyền báo cáo/waiver được xác thực và kiểm provenance; schema/hash tự chúng không xác thực producer. |
| Publisher | ALLOW hợp lệ và bytes đã duyệt → quarantine | Credential chỉ ghi package lab, giữ artifact bị cách ly khi digest thay đổi. Mock ghi audit attempt. |
| Registry verifier | Đọc độc lập raw manifest và selected platform; xác minh cả hai digest và index membership | Identity đọc riêng; B1 mô phỏng bằng một bước đọc từ quarantine mock, chưa chứng minh độc lập về quyền. |
| Release authorizer | Decision đã xác minh và readback khớp → authorization có expiry, subject và key | Digest/representation đổi phải quét lại subject đọc từ registry; kiểm timestamp, descriptor, build, policy và platform. Không chuyển authorization này đến Main CD. |
| Dispatch coordinator và sink | Authorization → SQLite claim → receipt gắn key, subject và authorization hash | Coordinator có journal riêng, không có kubeconfig. Sink mock chỉ tạo receipt, không ghi cluster. |

Các object build, decision, waiver và readback là đầu vào tin cậy trong process thử; adapter giả lập thẩm quyền của từng producer. B1 không có signed report, signed authorization hoặc ACL của B2. Khi tích hợp thật, producer/caller không được tự khai thành trusted evaluator hay tự ghi journal. Một state `CLAIMED` hoặc `ACK_UNKNOWN` cần đối soát receipt và quyết định riêng; replay không gửi lại mù.

## Decision matrix

| Điều kiện fixture | Outcome | Quyền phát hành |
|---|---|---|
| Report hợp lệ, subject/bằng chứng khớp, không có finding bị policy chặn | ALLOW | Có thể vào quarantine mock, authorization chỉ sau readback |
| Finding vi phạm, không có waiver đúng phạm vi hoặc waiver hết hạn | BLOCK | Zero mock publish và dispatch |
| Scanner unavailable, permanent error, stale DB, JSON lỗi, sai subject hoặc dữ liệu không hợp lệ | HOLD | Zero mock publish và dispatch |
| Tất cả finding bị chặn có waiver đúng source, digest/platform, target, finding, policy hash, approver và expiry | ALLOW_WITH_EXCEPTION | Expiry không vượt waiver hoặc cửa sổ freshness |
| Registry digest đổi | HOLD ở bước authorization cho tới khi có re-scan đúng subject | ALLOW mới cho phép bind đúng remote digest; BLOCK mới giữ bản đã upload trong quarantine mock |
| Mất ACK hoặc receipt không liên hệ đúng authorization | HOLD / ACK_UNKNOWN tại coordinator | Không retry dispatch tự động |

Scanner adapter thử tối đa hai lần với **một retry cho transient**; permanent dừng ngay. Mock clock kiểm budget đề xuất 120s, không đo thời gian scanner thật. Verification contract B2 sẽ cần timeout adapter thật, backoff có giới hạn, fixture benign có provenance, và audit đủ cửa sổ bằng chứng theo hợp đồng 12.

## Chạy local

Từ worktree, dùng môi trường Python đã có `tools/final/requirements.txt`, `lab/webhook/requirements.txt` và dependencies của app.

```powershell
python -m pytest -q -p no:cacheprovider tests/final/test_release_gate.py
python -m pytest -q -p no:cacheprovider app/tests k8s/scripts/test_record_release.py tests/final
```

Fixture `tests/final/fixtures/uc01-b1.json` có seed, mock clock, source SHA, JUnit/SBOM và finding tổng hợp. Test xây manifest bytes xác định. Không có artifact chứa mã gây hại. A01 kiểm local/mock/replay; A02 chỉ kiểm offline fixture; A03 kiểm fixture và mock clock. AP-A1/A2/A3 live vẫn chờ runner/ACL, quarantine/sink + audit, scanner/DB pin + archive được duyệt.

## Replay bằng chứng scanner thật của B2

Runner Trivy đọc OCI layout chỉ đọc, giữ nguyên bytes của manifest. Adapter kiểm schema report, phiên bản Trivy, OCI manifest và platform, image config digest có mặt trong cả report và CycloneDX, và ít nhất một test JUnit thành công. Report thô và bản chuẩn hóa có hash riêng. Ưu tiên finding vi phạm policy khi có cả finding đã phân loại và finding UNKNOWN. Nếu finding UNKNOWN là điều kiện còn lại có thể mở release, evaluator trả HOLD.

Từ worktree, dùng bundle `UC01-B2-STATIC` và descriptor trong hồ sơ Foundation. Cột thời điểm dưới đây tái lập lần đánh giá lịch sử trong cửa sổ DB còn đủ mới.

```powershell
$evidence = 'D:/Codex-Workspace/devops-final-revalidation/evidence'
python -m tools.final.trivy_gate_adapter "$evidence/UC01-B2-STATIC" "$evidence/B3-V42/cd4-descriptor.json" --at 2026-12-21T11:58:32.694460+00:00
```

Mong đợi `BLOCK / POLICY_FINDING`. Dùng `2026-12-21T12:09:10+00:00` để tái lập `HOLD / DATABASE_STALE`. Cả hai lệnh chỉ đọc file và in decision; `--at` dành cho tái lập bằng chứng. Runner lab khi được đưa vào Jenkins phải lấy UTC thực tế, kiểm tra DB và khóa nguồn report trước khi cấp quyền ghi registry. Adapter này hỗ trợ OCI/Docker single-platform manifest; nguồn là index phải được pin platform trước và ghi lại index gốc. Nó không tạo authorization, publish hoặc gọi Jenkins.
