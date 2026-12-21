#!/bin/sh
# Installed root-owned on dedicated UC01 nodes; credentials enter only in the assigned Jenkins stage.
set -eu
set +x
umask 077
runtime=/opt/uc01-production
python="$runtime/venv/bin/python"
PYTHONPATH=$runtime/current
export PYTHONPATH
job=Release-Gate/uc01-publish
registry=ghcr.io/namle1602/devops-flask-app
jenkins=http://127.0.0.1:8080
evidence="$PWD/uc01/evidence"
candidate="$PWD/uc01/image.tar"
test "${JOB_NAME:-}" = "$job"
case "${UC01_CI_BUILD:-}" in ''|*[!0-9]*|0*) exit 1;; esac
case "${BUILD_NUMBER:-}" in ''|*[!0-9]*|0*) exit 1;; esac
printf '%s' "${UC01_CI_COMMIT:-}" | grep -Eq '^[0-9a-f]{40}$'
mkdir -p "$evidence"

case "$1" in
fetch)
    auth=$(mktemp)
    trap 'rm -f "$auth"' EXIT HUP INT TERM
    printf '%s' "$UC01_API_USER" | grep -Eq '^[A-Za-z0-9_.-]+$'
    printf '%s' "$UC01_API_TOKEN" | grep -Eq '^[A-Za-z0-9]+$'
    printf 'user = "%s:%s"\n' "$UC01_API_USER" "$UC01_API_TOKEN" > "$auth"
    unset UC01_API_TOKEN
    api="$jenkins/job/Main-CI/job/devops-ci-pipeline/$UC01_CI_BUILD"
    remaining=30
    while true; do
        curl --config "$auth" --noproxy '*' -fsS --max-time 15 "$api/api/json?tree=result,number" > "$evidence/ci-run.json"
        result=$("$python" -c 'import json,sys; r=json.load(open(sys.argv[1])); assert r["number"]==int(sys.argv[2]);print(r["result"])' "$evidence/ci-run.json" "$UC01_CI_BUILD")
        if [ "$result" = SUCCESS ]; then break; fi
        [ "$result" = None ] && [ "$remaining" -gt 0 ] || exit 1
        remaining=$((remaining-1))
        sleep 2
    done
    curl --config "$auth" --noproxy '*' -fsS --max-time 120 --output "$candidate" "$api/artifact/logs/uc01/image.tar"
    curl --config "$auth" --noproxy '*' -fsS --max-time 15 --output "$evidence/junit.xml" "$api/artifact/logs/uc01/junit.xml"
    ;;
scan)
    layout=$(mktemp -d)
    hold_reason=INVALID_OCI_EVIDENCE
    cleanup_scan() {
        status=$?
        if [ "$status" -ne 0 ]; then
            "$python" -c 'from pathlib import Path; from tools.final.production_gate import put, now; import sys; put(Path(sys.argv[1])/"scanner-hold.json",{"outcome":"HOLD","reason":sys.argv[2],"at":now()})' "$evidence" "$hold_reason"
        fi
        rm -rf -- "$layout"
        exit "$status"
    }
    trap cleanup_scan EXIT
    trap 'exit 1' HUP INT TERM
    skopeo copy --preserve-digests "oci-archive:$candidate" "oci:$layout:release" >/dev/null
    skopeo inspect --raw "oci:$layout:release" > "$evidence/manifest.json"
    "$python" - "$layout" "$evidence" <<'PY'
import hashlib,json,re,sys
from pathlib import Path
root, dst = map(Path,sys.argv[1:])
manifest = json.loads((dst/"manifest.json").read_bytes())
digest = manifest["config"]["digest"]
assert re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
config = (root/"blobs/sha256"/digest[7:]).read_bytes()
assert "sha256:"+hashlib.sha256(config).hexdigest()==digest
(dst/"image-config.json").write_bytes(config)
PY
    hold_reason=DATABASE_UNAVAILABLE_OR_STALE
    cache=$("$python" -m tools.final.production_db /var/lib/uc01-production/db "$evidence")
    hold_reason=SCANNER_FAILED_OR_UNAVAILABLE
    "$runtime/bin/trivy" -c "" image --offline-scan --skip-db-update --skip-java-db-update --no-progress \
        --input "$layout" --cache-dir "$cache" --timeout 100s --scanners vuln --format json --output "$evidence/vuln.json"
    "$runtime/bin/trivy" -c "" image --offline-scan --skip-db-update --skip-java-db-update --no-progress \
        --input "$layout" --cache-dir "$cache" --timeout 100s --format cyclonedx --output "$evidence/sbom.json"
    hold_reason=DATABASE_CACHE_INTEGRITY_MISMATCH
    "$python" -c 'from pathlib import Path; import sys,json; from tools.final.production_db import sha_file; p=Path(sys.argv[1]); d=json.loads((Path(sys.argv[2])/"database.json").read_bytes()); assert sha_file(p/"db/trivy.db")==d["data_hash"] and sha_file(p/"db/metadata.json")==d["metadata_hash"]' "$cache" "$evidence"
    ;;
assess)
    "$python" -m tools.final.production_gate assess --root "$evidence"
    ;;
check-publish)
    "$python" -m tools.final.production_gate check-publish --root "$evidence"
    ;;
publish)
    "$python" -m tools.final.production_gate check-publish --root "$evidence"
    layout=$(mktemp -d)
    auth=$(mktemp)
    trap 'rm -rf -- "$layout"; rm -f "$auth"' EXIT HUP INT TERM
    skopeo copy --preserve-digests "oci-archive:$candidate" "oci:$layout:release" >/dev/null
    skopeo inspect --raw "oci:$layout:release" > "$layout/approved-manifest.json"
    cmp "$layout/approved-manifest.json" "$evidence/manifest.json"
    # A failed/uncertain registry write keeps this claim for reconciliation.
    mkdir "/var/lib/uc01-production/publish-claims/$UC01_CI_BUILD"
    printf '%s\n' "$BUILD_NUMBER" > "/var/lib/uc01-production/publish-claims/$UC01_CI_BUILD/gate-build"
    printf '{}' > "$auth"
    printf '%s' "$UC01_GHCR_TOKEN" | skopeo login --authfile "$auth" --username "$UC01_GHCR_USER" --password-stdin ghcr.io
    unset UC01_GHCR_TOKEN
    skopeo copy --preserve-digests --dest-authfile "$auth" --digestfile "$evidence/image-digest.txt" \
        "oci:$layout:release" "docker://$registry:$UC01_CI_BUILD"
    ;;
readback)
    digest=$(cat "$evidence/image-digest.txt")
    printf '%s' "$digest" | grep -Eq '^sha256:[0-9a-f]{64}$'
    skopeo inspect --raw --no-creds "docker://$registry@$digest" > "$evidence/registry-manifest.json"
    cmp "$evidence/manifest.json" "$evidence/registry-manifest.json"
    "$python" - "$evidence" <<'PY'
import hashlib,json,sys
from datetime import datetime,timezone
from pathlib import Path
e=Path(sys.argv[1])
raw=(e/"registry-manifest.json").read_bytes()
assert "sha256:"+hashlib.sha256(raw).hexdigest()==(e/"image-digest.txt").read_text().strip()
(e/"image-media.txt").write_text(json.loads(raw)["mediaType"]+"\n")
(e/"registry-readback.json").write_text(json.dumps({"at":datetime.now(timezone.utc).isoformat()})+"\n")
PY
    ;;
issue)
    "$python" -m tools.final.production_gate issue --root "$evidence"
    ;;
*) exit 1 ;;
esac
