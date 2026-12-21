# F2 · Manual Production Approval lab

F2 dựng yêu cầu approval và chỉ gửi tới mock sink ghi JSONL cục bộ. Jenkinsfile lab dùng cùng CLI với test. [Hợp đồng F1](release-contract.md) · [Policy mẫu](../../lab/jenkins/approval-policy.example.json)

## Dữ liệu và state machine

| Bước | Điều kiện và receipt |
| --- | --- |
| Mở yêu cầu | Kiểm descriptor F1, một Staging và một Production target riêng, rollout Staging converged và smoke SUCCESS gắn với run đang xét, SHA, digest và release ID Staging. Ghi PENDING với SHA, registry/image digest, Production target/release ID, hash descriptor, hash Staging, hash quan sát target và thời hạn UTC. Khóa request lấy từ Jenkins job/build để một run chỉ mở một yêu cầu. |
| Nhận quyết định | Kiểm chính sách actor hiện hành và thời hạn. Approve mới được tiếp tục. Reject, actor ngoài allowlist, timeout, abort hoặc hết hạn ghi DENIED và zero sink call. Jenkins UI đặt Reject là lựa chọn mặc định. |
| Kiểm lại trước thao tác | Đọc lại context và policy. So descriptor, target namespace, release ID, UID/resourceVersion và trạng thái đã chụp qua hash, SHA/digest và Staging evidence. Input sai/thiếu hoặc drift ghi DENIED. |
| Claim và gọi sink | Ghi CLAIMED trong transaction SQLite trước khi gọi đúng một lần. Ghi DISPATCHED khi nhận ACK khớp hoặc SINK_REJECTED/ACK_UNKNOWN nếu lỗi hay ACK không rõ. Receipt lưu actor, quyết định, thời hạn, target binding, thời điểm UTC và có thử gọi sink hay chưa. Mọi lần chạy lại từ DB này đều bị chặn sau terminal state hoặc claim chưa giải quyết. |

Claim đã ghi nhưng mất tiến trình trước khi biết kết quả vẫn giữ CLAIMED. Nếu mock ghi receipt rồi mất ACK, audit giữ ACK_UNKNOWN và lần chạy lại không tạo thêm receipt. Tra request ID trong `audit.json` cùng `mock-sink.jsonl` để đối soát. Điều này kiểm soát số lần gọi adapter local. Với writer thật, cần đối soát ví dụ qua idempotency key và điều kiện ghi phía server trước khi đưa ra quyết định tiếp theo.

## Chạy cục bộ

Từ repo F2, dùng Python và dependencies F1. Ví dụ PowerShell với BUILD_NUMBER chưa dùng trong workspace thử:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app/requirements.txt -r tools/final/requirements.txt
$env:JOB_NAME = 'local/f2-approval'
$env:BUILD_NUMBER = '1'
.\.venv\Scripts\python.exe -m tools.final.approval fixture
.\.venv\Scripts\python.exe -m tools.final.approval open
$env:F2_INPUT_ACTOR = 'f2-lab-approver'
$env:F2_INPUT_DECISION = 'approve'
.\.venv\Scripts\python.exe -m tools.final.approval finish
.\.venv\Scripts\python.exe -m tools.final.approval audit
.\.venv\Scripts\python.exe -m pytest -q app/tests k8s/scripts/test_record_release.py tests/final
```

`fixture` tái dùng descriptor và Staging rollout của F1, rồi gắn nguồn synthetic cho rollout/smoke và tạo target state mock. Job/build đang duyệt là run F2 độc lập với CD #28 trong descriptor. Các file nằm trong `logs/f2-state/<BUILD_NUMBER>/`. CLI hỗ trợ `--context`, `--policy`, `--db` và `--sink` để tách các lượt thử. Actor từ môi trường trong runbook là dữ liệu mock. Muốn thử Reject, mở run mới và đặt `F2_INPUT_DECISION=reject`. Trả exit code khác 0 khi bị từ chối hoặc trạng thái sink chưa rõ.

## Kiểm chứng khi được cấp Jenkins lab riêng

- Trỏ Pipeline from SCM tới [Jenkinsfile lab](../../lab/jenkins/Jenkinsfile.release-approval) trên nhánh F2 đã review. Agent `f2-isolated-lab` cần Python 3 và requirements F1. Định danh actor ở policy mẫu phải tồn tại trong security realm lab. Dùng workspace và tài khoản lab có ACL riêng.
- Jenkins `input` trả actor qua `submitterParameter` và quyết định qua tham số trong cùng step. `submitter` hữu ích cho UI nhưng Jenkins administrator vẫn có thể phản hồi input. Python kiểm lại user ID theo policy mẫu. Một administrator có quyền chỉnh pipeline, policy hoặc workspace nằm ngoài trust boundary local này. Khi tích hợp, kiểm quyền Configure/Replay/Cancel/Build, identity provider và nguồn policy, cũng như user admin ngoài allowlist. [Jenkins Pipeline Input Step](https://www.jenkins.io/doc/pipeline/steps/pipeline-input-step/)
- Jenkins timeout thử là 5 phút. TTL riêng của Python áp dụng khi duyệt hoặc khi tới ranh giới gọi sink, gồm thời gian đã trôi qua lúc chuẩn bị input. Abort trước hạn ghi INTERRUPTED, ngắt sau hạn ghi TIMEOUT. Kiểm map trả về, sự kiện hủy/timeout, archive và hành vi restart trên Jenkins lab. TTL và approver policy áp dụng thực tế chờ phê duyệt. [Jenkins Pipeline timeout](https://www.jenkins.io/doc/pipeline/steps/workflow-basic-steps/#timeout-enforce-time-limit)
- Thu `audit.json` và `mock-sink.jsonl` cho approve/reject/timeout, actor ngoài policy và replay. Thử drift bằng fixture/harness lab trước khi kết nối nguồn thật. Với tích hợp CD sau này, lấy Staging evidence cùng run và đọc mới target state ngay trước khi claim, bảo vệ nơi lưu state/audit và ràng buộc UID/revision ở phía writer để tránh thay đổi giữa lần đọc và ghi. Dữ liệu lab hiện tại mô phỏng lần đọc lại bằng file JSON.

Kết quả từ pytest và CLI là local/mock. Jenkinsfile được chuẩn bị cho lab riêng, chưa có kết quả chạy trên Jenkins runtime hoặc quyền thay đổi Main CD.


## Live Production Approval - Operator Notes

The Jenkins Input Step records the operator who submits the decision.
The console message "Approved by" does not necessarily mean that
Production deployment has been authorized.

The actual authorization depends on the DECISION parameter:

- approve: continue only after approval policy and release
  preconditions have been revalidated.
- reject: stop the release before Production deployment.
- timeout: stop promotion when the approval request expires.

A rejected release may finish with Jenkins build result FAILURE.
This is expected when the approval gate denies promotion.

For a rejected release, verify that the Production deployment,
Istio configuration, Production smoke test and release recording
stages are skipped. Confirm that the existing Production image
digest and Release History remain unchanged.

Do not replay an already processed release solely to bypass an
expired or rejected approval decision.

These live operational checks are separate from the historical
local and lab-only F2 test results.
