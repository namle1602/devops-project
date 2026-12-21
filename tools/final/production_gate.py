"""Issue and verify UC01 production permits in the protected gate runtime."""
import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile

from tools.final import release_evidence as evidence
from tools.final import release_gate as gate
from tools.final.trivy_gate_adapter import normalize
from jsonschema import ValidationError
from xml.etree.ElementTree import ParseError

CI_JOB = "Main-CI/devops-ci-pipeline"
GATE_JOB = "Release-Gate/uc01-publish"
REPOSITORY, VERIFIER, CD_JOB = gate.BOUNDARIES[gate.PRODUCTION_SCOPE]
LOCAL_SUBJECT = "oci.local/uc01/candidate"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CONFIG_ROOT = Path("/etc/uc01-production")
POLICY_LIMIT = 16 * 1024
PERMIT_LIMIT = 64 * 1024
OPENSSL = "/usr/bin/openssl" if os.name != "nt" else "openssl"


def now():
    return datetime.now(timezone.utc).isoformat()


def packet(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read(path, limit=PERMIT_LIMIT):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    gate.require(len(raw) <= limit, "EVIDENCE_TOO_LARGE")
    return raw


def document(path, limit=PERMIT_LIMIT):
    return gate.read_report(read(path, limit))


def put(path, value):
    with path.open("xb") as stream:
        stream.write(packet(value) + b"\n")


def policy_for(config, db):
    approved = document(config / "policy.json", POLICY_LIMIT)
    policy = {**approved["policy"], "database_version": db["version"]}
    gate.validate("policy", policy)
    gate.require(policy["status"] == "OWNER_APPROVED" and policy["max_database_age_seconds"] == 86400
                 and policy["blocked_severities"] == ["HIGH", "CRITICAL"]
                 and approved["approval"]["finding_aggregation"] == "trivy-v2-max-severity-per-vulnerability-id-v1",
                 "PRODUCTION_POLICY_MISMATCH")
    return policy


def configured_waivers(config):
    path = config / "waivers.json"
    if not path.exists():
        return []
    waivers = document(path, POLICY_LIMIT)
    gate.require(isinstance(waivers, list), "PRODUCTION_WAIVERS_INVALID")
    for waiver in waivers:
        gate.validate("waiver", waiver)
    return waivers


def load_inputs(root, config, ci_build, commit):
    gate.require(ci_build > 0 and SHA.fullmatch(commit) is not None, "CI_LINEAGE_INVALID")
    manifest_bytes = read(root / "manifest.json")
    m = gate.read_report(manifest_bytes)
    config_bytes = read(root / "image-config.json")
    gate.require(gate.hash_bytes(config_bytes) == m["config"]["digest"], "OCI_CONFIG_MISMATCH")
    image_config = gate.read_report(config_bytes)
    image_env = [item for item in image_config["config"]["Env"] if item.startswith("COMMIT_SHA=")]
    gate.require(image_env == [f"COMMIT_SHA={commit}"]
                 and (image_config.get("os"), image_config.get("architecture")) == ("linux", "amd64"),
                 "OCI_SOURCE_OR_PLATFORM_MISMATCH")
    data = document(root / "database.json")
    approved = document(config / "policy.json", POLICY_LIMIT)
    gate.require(data["repository"] in approved["database_sources"]
                 and DIGEST.fullmatch(data["version"]) is not None
                 and DIGEST.fullmatch(data["data_hash"]) is not None
                 and gate.hash_bytes(read(root / "db-manifest.json")) == data["version"],
                 "DATABASE_PROVENANCE_INVALID")
    db = {"version": data["version"], "updated_at": data["updated_at"]}
    policy = policy_for(config, db)
    artifact = {"repository": LOCAL_SUBJECT, "tag": str(ci_build), "digest": gate.hash_bytes(manifest_bytes),
                "media_type": m["mediaType"]}
    descriptor = {"schema_version": 1, "version": str(ci_build),
                  "source": {"repository": "namle1602/devops-project", "ref": "refs/heads/main", "commit": commit},
                  "ci": {"job": CI_JOB, "build": ci_build}, "cd": {"job": CD_JOB, "build": 1}, "artifact": artifact,
                  "targets": [{"environment": "production", "namespace": "devops-project",
                               "release_id": "pending-production-dispatch"}]}
    raw_scan = read(root / "vuln.json", 32 * 1024 * 1024)
    junit = read(root / "junit.xml", 1024 * 1024)
    sbom = read(root / "sbom.json", 32 * 1024 * 1024)
    build, normalized = normalize(manifest_bytes=manifest_bytes, raw_report=raw_scan, raw_sbom=sbom,
                                  junit=junit, descriptor=descriptor,
                                  scanner_version=policy["scanner"]["version"], db=db)
    return descriptor, policy, build, packet(normalized), gate.hash_bytes(raw_scan), data


def assess(root, config, ci_build, commit):
    try:
        descriptor, policy, build, scan, _, _ = load_inputs(root, config, ci_build, commit)
        decision = gate.evaluate(descriptor, build["subject"], build, scan, policy, configured_waivers(config), at=now(),
                                 scope=gate.PRODUCTION_SCOPE)
    except (gate.Rejected, ValueError, OSError, KeyError, TypeError, ParseError, ValidationError) as failure:
        code = str(failure) if isinstance(failure, gate.Rejected) else "INVALID_PRODUCTION_EVIDENCE"
        decision = {"schema_version": 1, "scope": gate.PRODUCTION_SCOPE, "at": now(), "outcome": "HOLD",
                    "reason_codes": [code], "binding": None, "scan": None, "finding_ids": [], "waivers": [],
                    "authorization_expires_at": None}
    else:
        put(root / "normalized.json", gate.read_report(scan))
    put(root / "decision.json", decision)
    return decision


def signature(payload, key, expected=None):
    with tempfile.TemporaryDirectory(prefix="uc01-permit-") as protected:
        p = Path(protected)
        (p / "message").write_bytes(packet(payload))
        operation = "-sign" if expected is None else "-verify"
        flags = [] if expected is None else ["-pubin", "-sigfile", str(p / "signature")]
        if expected is not None:
            (p / "signature").write_bytes(expected)
        result = subprocess.run([OPENSSL, "pkeyutl", operation, "-rawin", "-inkey", str(key),
                                 "-in", str(p / "message"), *flags], capture_output=True, timeout=10)
        gate.require(result.returncode == 0, "PERMIT_SIGNATURE_INVALID")
        return result.stdout


def confirm(root, config, ci_build, commit):
    descriptor, policy, build, scan, raw_hash, db = load_inputs(root, config, ci_build, commit)
    decision = document(root / "decision.json")
    expected = gate.evaluate(descriptor, build["subject"], build, scan, policy, configured_waivers(config),
                             at=decision["at"],
                             scope=gate.PRODUCTION_SCOPE)
    gate.require(expected == decision and gate.fresh_allow(decision, now()), "PRODUCTION_GATE_DENIED")
    return descriptor, policy, build, scan, raw_hash, db, decision


def issue(root, config, ci_build, commit, gate_build):
    descriptor, policy, build, scan, raw_hash, db, decision = confirm(root, config, ci_build, commit)
    at = now()
    raw = read(root / "registry-manifest.json")
    gate.require(raw == read(root / "manifest.json"), "REGISTRY_DIGEST_DRIFT_RESCAN_REQUIRED")
    readback = {"subject": {**build["subject"], "repository": REPOSITORY},
                "verifier": VERIFIER, "observed_at": document(root / "registry-readback.json")["at"],
                "descriptor_hash": evidence.canonical_digest(descriptor),
                "manifest_bytes": raw, "platform_bytes": raw}
    authorization = gate.authorize(decision, descriptor, readback, at=at)
    gate.require(authorization is not None and gate_build > 0, "PRODUCTION_AUTHORIZATION_DENIED")
    payload = {"schema_version": 1, "scope": gate.PRODUCTION_SCOPE, "authorization": authorization,
               "policy_hash": evidence.canonical_digest(policy), "policy_version": policy["version"],
               "raw_scan_hash": raw_hash, "normalized_scan_hash": decision["scan"]["report_hash"],
               "build_hashes": build["hashes"], "database": db,
               "ci": descriptor["ci"], "source": commit, "image_tag": str(ci_build),
               "media_type": descriptor["artifact"]["media_type"], "gate": {"job": GATE_JOB, "build": gate_build},
               "outcome": decision["outcome"], "reason_codes": decision["reason_codes"]}
    permit = {"payload": payload, "signature": base64.b64encode(signature(payload, config / "signing-key.pem")).decode()}
    put(root / "permit.json", permit)
    return permit


def verify(encoded, config, *, tag, commit, digest, media, gate_build, job, at):
    gate.require(len(encoded) <= PERMIT_LIMIT, "PERMIT_INVALID")
    envelope = gate.read_report(base64.b64decode(encoded, validate=True))
    payload = envelope["payload"]
    signature(payload, config / "verification-key.pem", base64.b64decode(envelope["signature"], validate=True))
    auth = payload["authorization"]
    subject = auth["subject"]
    policy = policy_for(config, payload["database"])
    gate.require(payload["schema_version"] == 1 and payload["scope"] == gate.PRODUCTION_SCOPE
                 and payload["outcome"] in gate.PERMITTED and payload["policy_hash"] == evidence.canonical_digest(policy)
                 and payload["policy_version"] == policy["version"]
                 and gate.date(auth["at"]) <= gate.date(at) < gate.date(auth["expires_at"])
                 and (gate.date(at) - gate.date(payload["database"]["updated_at"])).total_seconds()
                     <= policy["max_database_age_seconds"], "PERMIT_POLICY_OR_FRESHNESS_MISMATCH")
    gate.require(job == auth["sink"] == CD_JOB and payload["gate"] == {"job": GATE_JOB, "build": gate_build}
                 and SHA.fullmatch(commit) is not None and DIGEST.fullmatch(digest) is not None
                 and payload["ci"] == {"job": CI_JOB, "build": int(tag)}
                 and payload["image_tag"] == tag and payload["source"] == commit and payload["media_type"] == media
                 and subject == {"repository": REPOSITORY, "manifest": digest, "platform": digest, "os": "linux",
                                 "architecture": "amd64"}, "PERMIT_RELEASE_BINDING_MISMATCH")
    return payload


def bind_cd(payload, ledger, cd_build, *, register):
    gate.require(cd_build > 0, "CD_BUILD_INVALID")
    key = payload["authorization"]["key"]
    with sqlite3.connect(ledger, timeout=5) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS claims ("
                           "release TEXT PRIMARY KEY, permit TEXT NOT NULL, cd_build INTEGER NOT NULL)")
        bound = (evidence.canonical_digest(payload), cd_build)
        if register:
            connection.execute("INSERT OR IGNORE INTO claims VALUES (?, ?, ?)", (key, *bound))
        row = connection.execute("SELECT permit, cd_build FROM claims WHERE release = ?", (key,)).fetchone()
        gate.require(row == bound, "PERMIT_ALREADY_CLAIMED_OR_UNREGISTERED")


def verify_registry_availability(payload):
    digest = payload["authorization"]["subject"]["manifest"]
    raw = subprocess.check_output(["/usr/bin/skopeo", "inspect", "--raw", "--no-creds",
                                   f"docker://{REPOSITORY}@{digest}"], timeout=20)
    gate.require(len(raw) <= PERMIT_LIMIT and gate.hash_bytes(raw) == digest
                 and gate.read_report(raw)["mediaType"] == payload["media_type"],
                 "CD_REGISTRY_MANIFEST_MISMATCH")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("assess", "check-publish", "issue", "verify"))
    cli.add_argument("--root", type=Path)
    cli.add_argument("--claim", action="store_true")
    args = cli.parse_args()
    if args.command == "verify":
        payload = verify(os.environ["UC01_PERMIT"], CONFIG_ROOT, tag=os.environ["IMAGE_TAG"],
                         commit=os.environ["CI_COMMIT"], digest=os.environ["IMAGE_DIGEST"],
                         media=os.environ["IMAGE_MEDIA_TYPE"], gate_build=int(os.environ["UC01_GATE_BUILD"]),
                         job=os.environ["JOB_NAME"], at=now())
        if args.claim:
            verify_registry_availability(payload)
        bind_cd(payload, Path("/var/lib/production-release-agent/work/uc01-state/claims.sqlite"),
                int(os.environ["BUILD_NUMBER"]), register=args.claim)
        print("PRODUCTION_GATE_PERMIT_VERIFIED")
        return
    build = int(os.environ["UC01_CI_BUILD"])
    commit = os.environ["UC01_CI_COMMIT"]
    if args.command == "assess":
        result = assess(args.root, CONFIG_ROOT, build, commit)
        print(result["outcome"], ",".join(result["reason_codes"]))
        if result["outcome"] not in gate.PERMITTED:
            raise SystemExit(2)
    elif args.command == "check-publish":
        confirm(args.root, CONFIG_ROOT, build, commit)
    else:
        permit = issue(args.root, CONFIG_ROOT, build, commit, int(os.environ["BUILD_NUMBER"]))
        print(base64.b64encode(packet(permit)).decode())


if __name__ == "__main__":
    main()
