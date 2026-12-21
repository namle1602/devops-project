# F1 · Release Evidence Contract

F1 đối chiếu bằng chứng release từ JSON cục bộ. Schema mô tả dữ liệu, validator kiểm cấu trúc và replay kiểm tính nhất quán giữa các bản ghi. Kết quả `PASS` đo chuỗi bằng chứng đã cung cấp. Phạm vi kết quả là `local_replay`.

```mermaid
flowchart LR
    D[Release descriptor v1] --> S[JSON Schema validation]
    E[Release events v1] --> S
    H[Release history schema 1] --> R[Deterministic replay]
    S --> R
    R --> O[Report with independent statuses]
```

## Dữ liệu vào

| Dữ liệu | Trường và vai trò |
| --- | --- |
| [Descriptor v1](../../schemas/release-descriptor.v1.schema.json) | Git repository, full ref, commit, CI/CD job và build, release version, image repository/tag, digest và media type ở registry, các target environment/namespace/release ID. `platform_manifest` chỉ ghi khi có bằng chứng tường minh. |
| [Event v1](../../schemas/release-event.v1.schema.json) | Event ID, loại, dữ liệu theo loại và provenance. Replay dùng một `ci_run`, một `cd_run`, một `registry_observation`, một `recorder_result` và một `rollout_observation` cho từng target. Các ID hoặc vị trí sự kiện trùng được phát hiện dù đổi event ID. |
| [Release history schema 1](../../tests/final/fixtures/release-history-v1.json) | Payload `releases.json` với `schema_version=1` và danh sách object. Reader giữ dạng cũ, kể cả danh sách rỗng và các entry cũ thiếu trường. Entry được chọn cho replay phải có đúng release ID, version, commit, image, environment, status, CD build và thời điểm deploy có timezone. |

Bundle replay gồm `descriptor`, `events` và `history_evidence`. Mỗi source có `reference`, `source`, `kind` và `scope` để tách loại nguồn khỏi phạm vi quan sát. Ví dụ, log năm 2026 lưu dưới dạng bản chép của operator có `kind=operator_transcription` và `scope=historical_execution`. `captured_at` dùng timestamp có timezone khi có bằng chứng. Mốc không được biết được để thiếu. Các event ID trong fixture dùng để tham chiếu trong replay.

### Đối chiếu và giới hạn

- CI và CD được đối chiếu riêng theo job/build/commit. CD phải nối upstream và IMAGE_TAG tới descriptor. Report giữ riêng `cd_jenkins_build`, `release_operation`, `recorder_stage` và `evidence_recording`. Overall Jenkins `SUCCESS` với recorder `UNSTABLE` hoặc recording `FAILURE` vẫn tạo replay `FAIL`.
- Image ở Deployment hoặc record có thể là tag đã khai báo hoặc ref ghim đúng digest. Pod imageID phải mang repository và digest mong đợi. Chấp nhận prefix `docker-pullable://` khi phần còn lại là ref đầy đủ. Với single manifest, replay so digest manifest theo đúng loại đã báo. Với image index, replay yêu cầu một child manifest có OS, architecture và evidence về entry trong index, so child digest với Pod imageID và giữ index digest riêng. Nếu khai platform của single manifest, evidence phải chỉ rõ nguồn image config và cùng manifest digest. [OCI image manifest](https://github.com/opencontainers/image-spec/blob/main/manifest.md) · [OCI descriptor](https://github.com/opencontainers/image-spec/blob/main/descriptor.md)
- Rollout phải khớp target/release ID, converged generation và đủ Pod Ready. Nếu có EndpointSlice targetRef UID trong input, tập UID phải khớp các Pod đã đưa vào snapshot. Với các field chưa quan sát như EndpointSlice Staging, để thiếu.
- Replay chỉ xét evidence đã cung cấp. Việc xác minh tác giả, timestamp, registry bytes, quan hệ build-time push hoặc tính liên tục của runtime cần nguồn có thẩm quyền khác. F1 không mở kết nối hoặc tự bổ sung provenance. `input_digest` là SHA-256 của JSON chuẩn hóa trong replay, tách riêng với OCI digest hoặc hash file gốc. Đổi thứ tự event hoặc key không đổi kết quả. Giữ thứ tự các mảng khác theo tài liệu đầu vào.
- JSON Schema Draft 2020-12 được kiểm qua `jsonschema`. Tham chiếu liên schema được đăng ký từ file checkout cục bộ. `tools/final/requirements.txt` tách thư viện validator khỏi Flask runtime. [Tài liệu jsonschema](https://python-jsonschema.readthedocs.io/en/stable/validate/)

### Fixture v36

| Phạm vi | Nguồn tham chiếu |
| --- | --- |
| CI #36, CD #28 và recorder stage | E1-PIPE-001-R01 trong hồ sơ revalidation, transcript lịch sử, cùng đối chiếu log recorder tại báo cáo M06. |
| Registry digest và loại manifest | E1-ARTIFACT-001-R01, bản chép metadata GHCR. Capture time và platform chính xác chưa có. Fixture giữ OCI single manifest và không thêm `platform_manifest`. |
| Rollout, Pod imageID và record schema 1 | E1-PIPE-001-R02, bản chép audit runtime `2026-12-01T14:45:12Z`. `deployed_at` nằm trong record lịch sử, khác thời điểm đọc record. Hai endpoint Production được lưu theo Pod UID. |
| Input âm và image index | Test tạo đột biến hoặc provenance `local_fixture` trong bộ nhớ. Kết quả đo validator/replay bằng dữ liệu tổng hợp. |

[Bundle v36](../../tests/final/fixtures/v36-release.json) và fixture history là JSON biên soạn từ các mẩu đã lọc. Chúng giữ provenance theo từng phần và không chứa credential hoặc log gốc.

## Runbook cục bộ từ checkout sạch

Từ thư mục repo, tạo venv riêng. Ví dụ PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app/requirements.txt -r tools/final/requirements.txt
.\.venv\Scripts\python.exe -m pytest -q app/tests k8s/scripts/test_record_release.py tests/final
.\.venv\Scripts\python.exe tools/final/release_evidence.py validate history tests/final/fixtures/release-history-v1.json
.\.venv\Scripts\python.exe tools/final/release_evidence.py replay tests/final/fixtures/v36-release.json tests/final/fixtures/release-history-v1.json
```

CLI cũng nhận `validate descriptor` và `validate event` với tài liệu đơn lẻ. Mã thoát `0` cho `PASS`, `1` khi document hoặc chuỗi không đạt. Đọc `issues` để phân biệt input thiếu, trùng và liên kết sai. Kiểm tra `statuses` trước khi kết luận về recorder, ngay cả khi Jenkins overall thành công.

## Bàn giao cho các pha sau

F2/F3 có thể đọc danh tính run, target và digest từ descriptor hoặc report. UC01 có subject đã phân biệt manifest/index/platform để gắn scan evidence. UC02 có release marker và target để đối chiếu observation. UC03 có tham chiếu rollout, Pod UID và release ID phục vụ classification. Approval, event delivery, security enforcement và recovery writer thuộc các pha sau.
