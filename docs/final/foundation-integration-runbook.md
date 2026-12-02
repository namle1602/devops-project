# Foundation I0 · Chuẩn bị tích hợp và chạy thử I1–I6

## Luồng tích hợp và ranh giới

Webhook F3 chỉ chuyển repository/ref/SHA, delivery ID, event key và receipt của đích. Hợp đồng F1 bắt đầu ở CI, sau khi đã checkout và có build evidence. CD bổ sung định danh run, target và rollout evidence. F2 mở yêu cầu sau Staging smoke, rồi kiểm lại descriptor, digest, bằng chứng Staging, actor, expiry và target state trước khi claim. F1 replay sau cùng đối chiếu thêm release-history và giữ riêng kết quả build, release và recorder.

~~~mermaid
flowchart LR
  G[GitHub push] --> R[HTTPS relay]
  R --> Q[HMAC, allowlist, durable queue]
  Q --> C[Private outbound consumer]
  C --> J[Fixed Jenkins job]
  J --> B[CI evidence and verified digest]
  B --> S[CD and Staging smoke]
  S --> A[Approval, actor and drift checks]
  A --> W[Promotion writer]
  W --> E[Rollout, recorder and audit]
~~~

Local thực thi Python F3 và hai mock sink. Jenkins I1 dùng các job cô lập, không có Production writer. Job tích hợp dùng cùng một Jenkins run cho hai vai CI/CD để kiểm tra hợp đồng. Pytest còn thử hai run độc lập. Jenkinsfile lab checkout mã triển khai I0 ở revision duyệt riêng và giữ SHA nguồn từ webhook là dữ liệu mô phỏng. Digest của subject synthetic thuộc registry.invalid, có scope synthetic_fixture. [Hợp đồng F1](release-contract.md) · [F2 lab](manual-approval-runbook.md) · [F3 lab](webhook-cutover.md)

## I1 · Jenkins lab

1. Người vận hành chỉ định controller lab private và agent Linux riêng. Cấp labels foundation-isolated-lab, f2-isolated-lab, f3-isolated-lab cho agent lab đã duyệt hoặc tách riêng agent theo label. Kiểm tra mọi label chắc chắn không trỏ ci-agent-01 hoặc Built-In Node. Job lab có workspace/UID và phạm vi credential riêng, không có GHCR write, kubeconfig, Podman/Docker socket dùng chung hoặc đường ghi Production. Nếu chưa có controller cô lập, vị trí và cách cô lập là quyết định I1 trước tạo job.
2. Chọn một nguồn SCM lab chỉ đọc trỏ đúng commit I0 đã bàn giao. Dùng checkout local được cấp cho controller lab hoặc nhánh lab sau phê duyệt riêng về vận chuyển mã. Trong **New Item → Pipeline → Pipeline script from SCM**, tạo ba job trong folder lab. Tắt mọi trigger. Tạo policy lab đã review với user ID thực, áp dụng cùng policy tệp cho submitter và Python. Ví dụ hiện hành yêu cầu user f2-lab-approver. Source, Configure, Replay, script approval và ACL thuộc người vận hành lab. Tài khoản relay lab chỉ có Overall/Read và Job/Read, Job/Build cần cho một job đã khóa, không có Configure, Replay, Cancel hoặc quyền ở job khác. Scope quyền item/folder được thử bằng cả trường hợp cho phép và từ chối.
3. Kiểm tra Python, Git, workspaces và TLS trust trên agent. Cấp Python 3.10+ với hai bộ dependencies đã pin trong [F1](../../tools/final/requirements.txt) và [F3](../../lab/webhook/requirements.txt). Cấp riêng [Flask/test requirements](../../app/requirements.txt) nếu chạy pytest trên agent. Dùng package source đã duyệt và ghi versions.

| Jenkins job lab | Script Path | Mục đích |
| --- | --- | --- |
| lab/f3-webhook-sink | lab/jenkins/Jenkinsfile.webhook-sink | Smoke hẹp cho parameter và receipt, tùy chọn trước job tích hợp |
| lab/f2-release-approval | lab/jenkins/Jenkinsfile.release-approval | Kiểm Jenkins Input Step độc lập và tương thích F2 gốc |
| lab/foundation-integration | lab/jenkins/Jenkinsfile.foundation-integration | Kiểm receipt → CI evidence → Staging → approval → mock writer → F1 replay |

Plugin cần cho I1 gồm Pipeline: Declarative (pipeline-model-definition), Pipeline: Job (workflow-job), Pipeline: Groovy (workflow-cps), Pipeline: Basic Steps (workflow-basic-steps), Pipeline: Nodes and Processes (workflow-durable-task-step), Pipeline: SCM Step (workflow-scm-step), Pipeline: Input Step (pipeline-input-step) và Git (git), cùng dependencies transitively cần cho chúng. Folders (cloudbees-folder) và Matrix Authorization (matrix-auth) cần nếu dùng cấu hình folder/project matrix theo runbook này. Kiểm tra versions theo controller lab. I2 có thể tái sử dụng Pipeline: Build Step và Credentials Binding hiện hành; Copy Artifact chỉ cần nếu chọn cách truyền artifact qua plugin đó. GitHub webhook plugin, runner Kubernetes plugin và plugin HTTP Request không cần cho I1. [Jenkins Pipeline development](https://www.jenkins.io/doc/book/pipeline/development/) · [Input Step](https://www.jenkins.io/doc/pipeline/steps/pipeline-input-step/)

4. Chạy Declarative linter của controller lab trên cả ba file trước **Build with Parameters**. Ví dụ dưới dùng phiên Jenkins SSH CLI đã cấu hình riêng cho lab. Lưu stdout/stderr đã lọc và danh sách plugin trong evidence. Kiểm tra thêm Groovy sandbox và lỗi CPS ở runtime. Nếu UI mới tạo job chưa hiện params, người vận hành cho phép một lượt khởi tạo riêng với tham số rỗng và kiểm chứng bị từ chối trước approval. [Declarative linter](https://www.jenkins.io/doc/book/pipeline/development/#command-line-pipeline-linter)

~~~sh
for file in lab/jenkins/Jenkinsfile.webhook-sink lab/jenkins/Jenkinsfile.release-approval lab/jenkins/Jenkinsfile.foundation-integration; do
    ssh -p "$LAB_JENKINS_SSH_PORT" "$LAB_JENKINS_LINT_HOST" declarative-linter < "$file" || exit 1
done
~~~

5. Để nhập tay params lab, dùng fixture push và key do chính F3 tính. Tạo UUID mới cho run thử. Cho phép operator chọn LAB_SCENARIO. Relay pilot chỉ truyền ba trường bắt buộc và để scenario mặc định normal.

~~~sh
python3 - <<'PY'
from pathlib import Path
from uuid import uuid4
from tools.final.release_evidence import read_json
from tools.final.webhook_queue import Push
data = read_json(Path("tests/final/fixtures/f3-push.json"))
push = Push(str(uuid4()), data["repository"]["full_name"], data["ref"], data["after"])
print("DELIVERY_ID =", push.delivery_id)
print("COMMIT_SHA  =", push.commit)
print("EVENT_KEY   =", push.key)
PY
~~~

6. Mở run và đọc audit cuối lượt. Mỗi lượt dùng build number mới. Khi thử restart, giữ workspace và SQLite của run đang chờ. Nếu mất workspace hoặc mất ACK, dừng và đối soát. Không suy ra trạng thái từ việc thiếu file archive nếu chính quá trình archive hoặc workspace đã lỗi. Đối chiếu Console, Stage View, trigger.json, ci-events.json, context.json, audit.json, mock-sink.jsonl và replay.json. Kiểm các điều kiện trong bảng.

| Ca I1 | Verification và bằng chứng |
| --- | --- |
| normal + approve | Jenkins Input trả user ID đã duyệt. audit PENDING → CLAIMED → DISPATCHED, đúng một dòng mock-sink, replay PASS. So SHA, registry digest, release ID và job/build. |
| normal + reject | Chọn reject rồi gửi qua cùng Input Step. Audit DENIED/REJECTED. Không có claim và không có dòng mock-sink. |
| timeout và abort | Để hết hạn rồi thử hủy sớm ở run khác. Có TIMEOUT cho timeout qua TTL, INTERRUPTED cho abort trước TTL. Job kết thúc ABORTED. Xác minh boundary 5 phút lab và độ lệch đồng hồ. TTL 300s bắt đầu từ lúc mở yêu cầu, hơi sớm hơn timeout Jenkins nên EXPIRED cũng là kết quả đúng nếu chọn approve ở cửa sổ chênh lệch. |
| unauthorized | User bình thường ngoài submitter bị UI từ chối. Kiểm riêng admin lab ngoài policy với quyền thử: revalidation từ chối khi response thực trả actor đó. Kiểm ACL và quyền sửa/Replay riêng vì quyền điều khiển job vượt trust boundary của gate. |
| smoke-fail | DENIED trước Jenkins Input. Không có claim hoặc receipt mock sink. |
| drift | Chọn drift rồi approve. Lab thay resourceVersion synthetic sau Input. Audit TARGET_STATE_DRIFT, không mock dispatch. |
| recorder-unstable | Chọn recorder-unstable rồi approve. Mock release có receipt, stage recorder UNSTABLE, Jenkins overall SUCCESS (cần xác minh thật), replay FAIL với recorder UNSTABLE/FAILURE và thiếu history. |
| duplicate, restart và ACK_UNKNOWN | Python regression đã chạy. Trên Jenkins lab kiểm resume một run đang chờ và sink receiver receipt. Trong relay pilot I4 kiểm delivery trùng, queue restart, mất queue Location hoặc ACK, và đối soát bằng queue/build metadata. |

Nếu linter, ACL, actor provenance, archived receipts hoặc điều kiện zero-write thất bại, dừng I1. Tắt riêng job lab và giữ lại log/artefacts, không xóa evidence. Dọn lab sau khi đã bàn giao evidence và người vận hành quyết định retention. I1 không cần public relay, webhook thật, Main CI/CD hoặc Kubernetes.

## Main CI/CD · Patch proposal cho I2 và điểm chèn I3

Chuẩn đối chiếu source là v36 971eb85bf10112e536a99b6661fa373123347be6. Baseline v36 có Main CI label ci-agent, checkout main, build Podman và push tag versioned/latest, sau đó dispatch CD với IMAGE_TAG và wait:false. Main CD dùng cùng label, serial build, checkout lại nhánh, Staging trước Production, bao gồm Service, Deployment, Istio, smoke và release history. Recorder gọi từ catchError và có thể UNSTABLE khi overall SUCCESS. PR Validation có file riêng. Quan sát source chỉ cho biết đường thực thi dự kiến, quyền hiệu lực cần xác minh trước triển khai.

### I2 · Observation patch và hợp đồng còn phải hoàn thiện

[Bản diff chuẩn bị](main-ci-cd-observation.patch) là bản đầu cho hai Jenkinsfile trong I2. Diff được tạo từ baseline và kiểm bằng git apply --check --unidiff-zero. Chỉ chạy linter và review trong worktree thử. Bản diff ghi JUnit XML, checkout SHA, receipt digest của publisher trước dispatch, marker release/smoke, recorder exit và Jenkins result tại post. Nó giữ cơ chế IMAGE_TAG, trigger và deploy cũ. Receipt --digestfile ghi kết quả phía publisher, cần thêm lượt đọc registry độc lập trước khi chốt digest. Nếu bước archive lỗi có thể ảnh hưởng trạng thái build, đo và xét riêng trong lab. [Podman push](https://docs.podman.io/en/stable/markdown/podman-push.1.html)

| Vị trí source | Thay đổi cụ thể cần review trước I2 |
| --- | --- |
| app/Jenkinsfile · Checkout / Unit Test / Push Image to GHCR | Giữ Poll SCM. Ràng buộc git rev-parse HEAD với COMMIT_SHA của image và archive test result. Ghi build number/job, tag, SHA, publisher digest. Đọc registry bằng identity chỉ đọc, kiểm manifest digest/media type và platform descriptor nếu là index. Lưu origin và timestamp. So registry digest với receipt publisher. Chỉ archive sanitized evidence, không lấy auth hoặc verbose headers. |
| app/Jenkinsfile · Trigger CD Pipeline | IMAGE_TAG tiếp tục làm label/version. Đề xuất thêm tham chiếu CI_JOB/CI_BUILD tới artifact bất biến, cùng record digest. Archive trước build step, wait:false để không deadlock với agent hiện có. Jenkins CD xác nhận upstream cause và lấy artifact đúng build. CI chưa kết thúc khi CD được enqueue, nên trạng thái CI cuối lấy lại từ Jenkins lúc reconciliation. |
| k8s/Jenkinsfile · Verify Image Tag / Checkout / Verify Kubernetes Connection | Kiểm fixed source, CI artifact và upstream cause trước mọi credential ghi. Checkout revision đã duyệt tương ứng commit nguồn, đối chiếu SHA và image digest. Ghép CD JOB_NAME/BUILD_NUMBER cùng target/release ID vào đúng descriptor.schema v1. Nếu cho phép rerun, phải tham chiếu đúng upstream artifact và approval riêng, không dùng parameter tự khai làm nguồn tin. Giữ READ-ONLY lấy registry và target state ở preflight. |
| k8s/Jenkinsfile · Staging Smoke / Production Smoke / Record Production Release | Thu rollout generation, pods Ready/imageID theo container, release ID/ns, smoke health và version/commit, timestamp/origin. Phân biệt registry index digest với platform manifest/imageID. Archive recorder output và stage result riêng. Query final build result/stage status sau khi hoàn tất. Dùng tools/final/release_evidence.py replay sau khi có đủ events và history snapshot. So các trường raw và mô tả thiếu hụt rõ ràng. |
| k8s/scripts/record_release.py | Giữ history schema v1 và ConfigMap replace theo resourceVersion. Đề xuất validate Production API commit bằng expected descriptor SHA và bổ sung structured outcome. Kiểm trùng release ID theo toàn bộ identity, cùng ID nhưng dữ liệu khác phải STOP. Giữ logic concurrency conflict và không đưa token/kubeconfig vào artifacts. |
| app/Jenkinsfile.pr | Giữ SCM Multibranch, trigger và status context. Không share credentials hoặc evidence namespace với PR. Xác minh PR job không thể write ảnh, artifact hoặc chạy promotion. |

Dùng fixed producer job và build ref để resolve archive bằng API authenticated hoặc Copy Artifact sandbox đã duyệt. Metadata do sender truyền cần được xác nhận bằng Jenkins build cause và artifact của run. Artifact store, retention và trust của SCM/agent là điều kiện I2. Kiểm Podman, registry client, Jenkins core/plugins, downstream parameters/cause serialization, agent/shared executor, quyền artifact và Windows/Linux line endings ở lab trước đổi job thật. [Jenkins RunWrapper](https://javadoc.jenkins.io/plugin/workflow-support/org/jenkinsci/plugins/workflow/support/steps/build/RunWrapper.html)

### I3 · Chèn approval vào Main CD

Đề xuất đặt các block theo thứ tự sau trong k8s/Jenkinsfile. Bản writer live cần được review và xác minh riêng theo quyền thực tế.

~~~text
Staging Release
  ... Deploy to Staging / Staging Smoke Test
  Capture descriptor + rollout/smoke binding (same CD run)
Production Approval
  Open durable request using read-only target snapshot
  Jenkins input: reject default, trusted submitterParameter, bound TTL
  Re-read current policy + immutable CI/CD evidence + current target state
  Deny or atomically claim
Production Release
  Start writer only with fresh claim, expected resource identity and digest
  Record separate write receipts for each authorized operation
  Production Smoke + Release Recorder + separate audit archive
~~~

Tách Staging writer, Production read-only, Production writer và recorder store. CD v36 bind chung kubeconfig trước approval và cập nhật Production Service trước khi bật flag rollback, nên phải đưa toàn bộ đường có thể ghi về sau gate, kể cả apply Service, Deployment, Istio, ConfigMap, rollback và bước post/failure. Một claim và grep log không ngăn được actor khác thay đổi object giữa lần đọc và ghi. Chốt cách ràng buộc UID/resourceVersion hay điều kiện nguyên tử phía Kubernetes ở từng resource, thứ tự ghi và cách dừng/đối soát khi ghi một phần. Xác nhận image được triển khai đúng digest đã duyệt. Nếu manifest vẫn dùng tag, cần quyết định chuyển sang digest để loại bỏ tag drift trước writer. Mọi thao tác phải có request ID, target namespace, expected state và receipt; mọi chữ ký/ID nhạy cảm theo policy retention.

Bỏ giữ executor chung trong lúc chờ input bằng cách thiết kế stage agents và lưu state/evidence ngoài workspace tạm. Kiểm replay/restart/resume, approver group hoặc user thực, actor provenance, clock, drift, timeout, policy change và bypass paths gồm Configure/Replay/Admin/RBAC. Jenkins admin, người sửa pipeline và người quản lý credential thuộc trust boundary, cần tách quyền hoặc giới hạn được chấp nhận. Nếu không tách được Production writer ra khỏi PR/CI và chưa có kiểm soát hiệu lực, STOP I3. Timeout/TTL lab chỉ là tham số thử. Phương án lỗi là giữ gate fail-closed và tạm giữ Production promotion. Quay về pipeline cũ mà làm mất gate cần quyết định riêng. [Jenkins Input Step](https://www.jenkins.io/doc/pipeline/steps/pipeline-input-step/)

## I4 · Webhook relay proposal

- Đặt public HTTPS ingress trên host relay riêng. Chỉ route POST webhook đến receiver private/loopback. Bảo toàn raw bytes và signature qua proxy. Giữ verified TLS, giới hạn body/concurrency, rate limit, timeouts, disk quota, backup và cảnh báo backlog/disk/bad signature. So p95/p99 từ GitHub đến ACK durable với giới hạn nhà cung cấp trước mở pilot. Xác thực GitHub ping và ghi health receipt riêng, zero enqueue. F3 local chỉ nhận push, cần bổ sung xử lý ping hoặc chốt quy trình kiểm ping riêng. Cấm Jenkins URL/tokens trong public ingress. [GitHub webhook best practices](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)
- Worker private chủ động mở kết nối outbound mTLS qua mạng riêng tới API claim/settle của relay. SQLite thuộc một relay host và volume bền vững, worker không truy cập file DB qua mạng. API claim/settle chưa có trong I0, cần định nghĩa service identity, ACL, claim ownership và audit, bảo toàn transaction hiện hữu. Dự toán CPU/RAM/disk theo rate, kích thước event, backlog và retention. Giữ phương án lab một worker; đánh giá chi phí host/volume/DNS/TLS/connectivity và người có thể trực sự cố. Nếu không bố trí egress mạng riêng hoặc isolation TLS/identity phù hợp, dừng trước đưa webhook thật.
- Worker chỉ gọi Jenkins private qua fixed mapping repo/ref → lab/foundation-integration. Dùng API token của user lab vừa đủ Job/Read và Job/Build, TLS có CA tin cậy, tránh log query/auth, cấm redirect ngoài origin. POST form cho DELIVERY_ID, COMMIT_SHA, EVENT_KEY tới /job/lab/job/foundation-integration/buildWithParameters. HTTP Basic dùng username/API token được miễn crumb trên Jenkins được tài liệu hiện hành hỗ trợ. Kiểm version/behavior lab, giữ CSRF bật. Nếu dùng session auth trong môi trường khác phải lấy crumb đúng session/cookie theo tài liệu, không tự fallback bằng password. [Jenkins Remote Access API](https://www.jenkins.io/doc/book/using/remote-access-api/) · [CSRF](https://www.jenkins.io/doc/book/security/csrf-protection/)
- Thu queue Location/id khi Jenkins chấp nhận và kiểm cùng origin. Query queue API tới executable/build URL, xác nhận build params và artifact trigger.json khớp delivery ID/SHA/key. Receipt enqueue, start, completion và approval là bốn mốc riêng. Token hết hạn, missing Location, timeout sau POST hay metadata mâu thuẫn đều dừng mới và hold record có thể đã được chấp nhận. Đối chiếu queue, build parameters và artifacts trước mọi redrive. Không xóa hoặc reset queue để redeliver. Cần triển khai adapter Jenkins riêng và giữ trạng thái QUEUE_ACCEPTED hay ACK_UNKNOWN rõ ràng; mock hiện hành chỉ trả receipt mock đồng bộ. [Jenkins Remote Access API](https://www.jenkins.io/doc/book/using/remote-access-api/)
- Chủ repo dùng **Settings → Webhooks → Add webhook** sau phê duyệt I4 riêng. Chọn HTTPS relay URL, application/json, secret riêng, bật SSL verification và push only. Dùng **Recent Deliveries** để theo dõi ping, delivery ID, HTTP response và redelivery được duyệt. Không đưa secret vào URL hoặc bản bàn giao. GitHub delivery và Jenkins queue/build được ghép theo event key; cùng SHA được đối chiếu với Main CI Poll SCM nhưng chỉ job lab nhận webhook lúc shadow. Mọi push phải được so với chính sách build-head hoặc build-every-push mà owner duyệt. [GitHub deliveries](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/viewing-webhook-deliveries)

Thông số cần owner/security chốt gồm hosting và vùng, domain/CA và rotation TLS, đường GitHub ingress và private worker/relay/Jenkins egress, firewall, webhook permissions, vault và rotation, controller/user/token và quyền từng job, failure domain và recovery, quota/benchmark/chi phí. Thời lượng shadow, max lag, duplicate/missing allowance và chính sách superseded SHA còn PROPOSED. Mẫu F3 dùng body 64 KiB trong lab, benchmark trước khi dùng cho payload thực.

## I1 → I6 · Quy trình theo đợt

| Đợt, thay đổi và người thao tác | Trước thay đổi và sau thay đổi | STOP, rollback và bàn giao |
| --- | --- | --- |
| **I1** · Jenkins folder lab, agent/ACL lab, pipeline SCM theo bảng. Jenkins lab admin có quyền tạo/sửa job lab; operator/quyền approver chỉ ở lab. | Pin commit, kiểm isolation, dependencies/linter. Chạy matrix I1 và xác nhận runtime, archive, zero unauthorized mock write. | STOP khi linter/runtime/ACL fail hoặc thiếu audit. Disable job lab, giữ receipts và workspace snapshot nếu cần. Bàn giao config đã lọc, versions, screenshots/logs, evidence hash. |
| **I2** · Main CI/CD Jenkinsfile và recorder proposal nêu trên, repo maintainer và Jenkins operator có change approval; registry reader và archive reader theo đúng job. Poll SCM và PR settings giữ nguyên. | Code review, lint, rehearsal sau I1, snapshot job/SCM, xác minh independent digest read và archive trust. Chạy release traceability theo phạm vi được phê duyệt. PASS khi checkout SHA, build, registry digest, CD, Staging/Production rollout, recorder và history ràng buộc được. Nếu người vận hành chỉ duyệt observation read-only thì đợi release được ủy quyền sẵn và ghi scope. | STOP khi nguyên nhân upstream/digest không khớp, rollout/smoke lỗi, recorder UNSTABLE hoặc evidence thiếu. Ngưng dispatch theo kế hoạch duyệt, giữ dữ liệu, revert revision/job đến snapshot I2 nếu được phép. Không lấy rollback workload làm rollback cấu hình. Bàn giao cả ba outcome và canonical hashes. |
| **I3** · k8s/Jenkinsfile, policy nguồn tin, folder/job ACL, stage agent và credential scope. Jenkins admin, approver được chỉ định và Kubernetes security/operator phê duyệt phần quyền. | Tập dượt isolated writer; xác minh actor/expiry/drift, exact digest, quyền read/write, toàn bộ post/failure và unwind. PASS khi có audit deny qua Main CD an toàn trước write và approve bound writer được kiểm trong môi trường đã duyệt. Thử actual Production write cần phê duyệt riêng. | STOP khi còn đường ghi pre-gate hoặc không đánh giá được guard một phần. Tạm giữ promotion và dispatcher, bảo toàn audit. Trả job về revision gated an toàn hoặc trì hoãn release; không bỏ gate để khôi phục CI/CD. Bàn giao zero-write evidence và approval/rollout/record correlation. |
| **I4** · Cấu hình relay HTTPS/queue/worker, Jenkins lab token và GitHub repo webhook push only. Owner repo, relay admin/network owner, Jenkins lab admin. Poll SCM vẫn giữ. | I1 PASS, I2/I3 đạt điều kiện đã duyệt trước khi cho webhook tác động Main CI. Kiểm TLS/auth, fixed lab mapping, no access Main CI/CD và shadow GitHub delivery data. PASS khi delivery/key/SHA khớp queue/build/lab receipt, xử lý redelivery, restart và timeout đúng. | STOP khi có live dispatch lệch đích, mất event/audit, leak hoặc duplicate lab dispatch. Disable webhook/consumer dispatch lab, giữ queue và so với Poll snapshot. Bàn giao correlation table, lag, số duplicate/missing và incident drill. |
| **I5** · Jenkins Main CI bỏ Poll SCM H/2 chỉ khi mở mapping webhook tới Main CI, thêm admission guard theo event key và checkout đúng SHA; github-webhook checkbox tiếp tục tùy thiết kế, không cần dùng trực tiếp. Repo/Jenkins owner và relay operator chịu trách nhiệm. | Chốt cửa sổ change, ngừng dispatch webhook Main và ghi high-water mark. Drain, kiểm Jenkins queue/running builds, đối soát SHA đã accepted/unknown/superseded. Tắt Poll SCM rồi mới bật Main mapping. Chủ repo duyệt chính sách last-main-head (đối chiếu protected current main) hay từng push có thứ tự. Khóa release admission theo repo/ref/SHA ở cổng tin cậy, nếu có overlap/manual thì phải dùng chung cổng. Event SHA và pipeline revision được xác minh riêng. PASS khi một nguồn dispatch, không duplicate và canonical CI/CD/correlation đạt. | STOP khi không chứng minh được overlap hoặc pending/lost ACK, CI lấy nhầm SHA, gate bị bypass, backlog/lag vượt ngưỡng. Chặn webhook Main trước, reconcile queue/build, khôi phục Poll SCM cấu hình đã lưu và xác nhận đúng một nguồn dispatch. Không requeue mù. Bàn giao giờ cutoff, job config before/after, receipts và quyết định từng pending SHA. |
| **I6** · Acceptance packet, evidence ledger của Foundation và runbook trực hệ thống. Operator/sign-off owner cùng Jenkins/GitHub/Kubernetes owners theo quyền đọc và quyền chạy từng ca được duyệt. | Kiểm version/digest/live records, audit retention, stop/recovery của relay và approval, quyền/expiry, rollback plan và tiêu chí thỏa thuận. PASS theo từng Foundation và scope live, đánh giá mục chưa đủ bằng chứng trước ký. | STOP nếu P0 chưa xác minh hoặc không đối chiếu được build/registry/approval/rollout. Giữ trạng thái baseline, không tự rollout. Bàn giao review matrix, IDs/hashes, giới hạn còn lại và quyết định approval riêng. |

**Quyết định cần cho I1** · Chấp thuận riêng controller/agent lab cô lập, nguồn SCM pin commit I0, quyền tạo/configure ba job lab, tài khoản submitter và thử admin ngoài policy, quyền lint/chạy matrix lab và retention của artifact. Nếu nguồn SCM cần push, duyệt tên nhánh/đích và quyền vận chuyển riêng. Quyết định này chỉ khởi động I1.
