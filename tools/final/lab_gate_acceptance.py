"""Evaluate and coordinate fixed UC01 lab fixtures using a trusted control host."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time

from tools.final import release_evidence as evidence
from tools.final import release_gate as gate
from tools.final.release_gate_replay import DispatchReplay
from tools.final.trivy_gate_adapter import normalize
from tools.final.lab_registry import MEDIA


JOB = "http://127.0.0.1:18081/job/UC01-Lab/job/sink"
FINDING = "UC01-FIXTURE-HIGH"
CASES = ("positive", "static-block", "policy-block", "transient", "stale", "malformed",
         "wrong-subject", "expired-waiver", "valid-waiver")


def now():
    return datetime.now(timezone.utc).isoformat()


def write(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def api(actor, *args):
    helper = "jenkins-direct" if os.environ.get("UC01_LAB_JENKINS_DIRECT") == "1" else "jenkins-api"
    return subprocess.check_output([f"/opt/uc01-b3/{helper}", actor, *args], timeout=20)


def prepare(root, scan_root, source_descriptor, ci_build, policy_path, at, evidence_dir):
    manifest = (root / "manifest.json").read_bytes()
    junit = (root / "junit.xml").read_bytes()
    if source_descriptor:
        descriptor = json.loads(source_descriptor.read_bytes())
        ci = json.loads((root / "ci-evidence-v42.json").read_bytes())
        gate.require(ci["ci"] == descriptor["ci"] and ci["commit"] == descriptor["source"]["commit"]
                     and all(ci[k] == descriptor["artifact"][k] for k in
                             ("digest", "repository", "tag", "media_type")), "CI_PROVENANCE_MISMATCH")
    else:
        uri = f"http://127.0.0.1:18081/job/UC01-Lab/job/build/{ci_build}"
        ci = json.loads(api("uc01-auditor", "-fsS", uri + "/api/json"))
        provenance = json.loads((root / "provenance.json").read_bytes())
        remote = api("uc01-auditor", "-fsS", uri + "/artifact/out/provenance.json")
        gate.require(ci["result"] == "SUCCESS" and ci["number"] == ci_build
                     and remote == (root / "provenance.json").read_bytes()
                     and provenance["junit_hash"] == gate.hash_bytes(junit)
                     and provenance["manifest"] == provenance["platform_manifest"] == gate.hash_bytes(manifest),
                     "CI_PROVENANCE_MISMATCH")
        descriptor = {
            "schema_version": 1, "version": f"uc01-lab-{ci_build}",
            "source": {"repository": "namle1602/devops-project", "ref": "refs/heads/codex/uc01-gate-offline",
                       "commit": provenance["commit"]},
            "ci": {"job": "UC01-Lab/build", "build": ci_build},
            "cd": {"job": "UC01-Lab/sink", "build": ci_build},
            "artifact": {"repository": "build.example.invalid/uc01/fixture", "tag": f"build-{ci_build}",
                         "digest": gate.hash_bytes(manifest), "media_type": MEDIA},
            "targets": [{"environment": "lab", "namespace": "uc01-lab", "release_id": f"uc01-lab-{ci_build}"}],
        }
    policy = json.loads(policy_path.read_bytes())
    gate.require(policy["status"] == "TEST_ONLY" and policy["max_database_age_seconds"] == 86400,
                 "LAB_POLICY_MISMATCH")
    db = {"version": gate.hash_bytes((evidence_dir / "db-manifest.json").read_bytes()),
          "updated_at": json.loads((evidence_dir / "cache/db/metadata.json").read_bytes())["UpdatedAt"]}
    gate.require(gate.date(db["updated_at"]) <= gate.date(at), "DATABASE_CLOCK_INVALID")
    policy["database_version"] = db["version"]
    build, scan = normalize(manifest_bytes=manifest, raw_report=(scan_root / "vuln.json").read_bytes(),
                            raw_sbom=(scan_root / "sbom.json").read_bytes(), junit=junit,
                            descriptor=descriptor, scanner_version=policy["scanner"]["version"], db=db)
    return descriptor, policy, build, scan


def assess(case, descriptor, policy, build, report, output, *, transient_evidence=None):
    at = now()
    error = None
    waivers = []
    if case in ("policy-block", "expired-waiver", "valid-waiver"):
        report = {**report, "findings": [*report["findings"], {"id": FINDING, "severity": "HIGH"}]}
    if case == "wrong-subject":
        report = {**report, "subject": {**report["subject"], "manifest": "sha256:" + "0" * 64}}
    if case == "stale":
        at = max(gate.date(at), gate.date(report["database"]["updated_at"]) + timedelta(seconds=86401)).isoformat()
    if case == "transient":
        gate.require(transient_evidence is not None, "TRANSIENT_EVIDENCE_MISSING")
        timing = json.loads(transient_evidence.read_bytes())
        error = timing["error"]
        gate.require(error == "SCANNER_UNAVAILABLE" and timing["controlled_timeout"] is True
                     and timing["elapsed_seconds"] <= 120
                     and [attempt["result"] for attempt in timing["attempts"]]
                     == ["transient_timeout", "transient_timeout"],
                     "TRANSIENT_FIXTURE_MISMATCH")
        write(output / "scan-attempts.json", timing)
    if case in ("expired-waiver", "valid-waiver"):
        offset = -1 if case == "expired-waiver" else 180
        waivers = [{"id": f"uc01-lab-{case}", "finding": FINDING, "approver": "fixture-security-owner",
                    "source_sha": descriptor["source"]["commit"], "subject": build["subject"],
                    "target": gate.BOUNDARIES[gate.LAB_SCOPE][2], "policy_hash": evidence.canonical_digest(policy),
                    "expires_at": (gate.date(at) + timedelta(seconds=offset)).isoformat()}]
    raw = b"{fixture malformed" if case == "malformed" else json.dumps(report, sort_keys=True).encode()
    (output / "normalized.json").write_bytes(raw)
    write(output / "waivers.json", waivers)
    return gate.evaluate(descriptor, build["subject"], build, raw, policy, waivers, at=at, error=error,
                         scope=gate.LAB_SCOPE)


def send(output, authorization, *, lose_ack=False):
    authorization_hash = evidence.canonical_digest(authorization)
    write(output / "dispatch-attempt.json", {"at": now(), "authorization_hash": authorization_hash})
    headers = api("uc01-coordinator", "-fsS", "-D", "-", "-o", "/dev/null",
                  "--data-urlencode", "AUTHORIZATION_HASH=" + authorization_hash,
                  "--data-urlencode", "REPLAY_KEY=" + authorization["key"],
                  "--data-urlencode", "MANIFEST=" + authorization["subject"]["manifest"],
                  JOB + "/buildWithParameters").decode()
    match = re.search(r"^location: http://127\.0\.0\.1:18081/queue/item/(\d+)/\s*$", headers,
                      re.IGNORECASE | re.MULTILINE)
    gate.require(re.search(r"^HTTP/1\.[01] 201", headers) is not None and match is not None,
                 "JENKINS_QUEUE_ACK_UNKNOWN")
    queue_id = int(match[1])
    write(output / "enqueue.json", {"queue_id": queue_id, "status": 201})
    for _ in range(30):
        job = json.loads(api("uc01-auditor", "-fsS", JOB + "/api/json?tree=builds%5Bnumber,queueId,result%5D"))
        builds = [run for run in job["builds"] if run["queueId"] == queue_id]
        if builds and builds[0]["result"] is not None:
            break
        time.sleep(1)
    else:
        raise TimeoutError("jenkins sink receipt pending")
    gate.require(len(builds) == 1 and builds[0]["result"] == "SUCCESS", "SINK_BUILD_MISMATCH")
    number = builds[0]["number"]
    receipt = json.loads(api("uc01-auditor", "-fsS", JOB + f"/{number}/artifact/receipt.json"))
    gate.require(receipt == {"job": "UC01-Lab/sink", "build": number, "manifest": authorization["subject"]["manifest"],
                             "authorization_hash": authorization_hash, "replay_key": authorization["key"]},
                 "SINK_RECEIPT_MISMATCH")
    write(output / "receipt.json", receipt)
    if lose_ack:
        raise TimeoutError("controlled lost acknowledgement after Jenkins accepted the request")
    return {"receipt_id": f"UC01-Lab/sink#{number}", "sink": authorization["sink"],
            "authorization_hash": authorization_hash, "key": authorization["key"],
            "subject": authorization["subject"]}


def finish(output, observed_at, journal, *, lose_ack=False, inputs=None):
    inputs = output if inputs is None else inputs
    descriptor = json.loads((inputs / "descriptor.json").read_bytes())
    decision = json.loads((inputs / "decision.json").read_bytes())
    raw = (inputs / "registry-manifest.json").read_bytes()
    repository, verifier, _ = gate.BOUNDARIES[gate.LAB_SCOPE]
    subject = {**decision["binding"]["subject"], "repository": repository,
               "manifest": gate.hash_bytes(raw), "platform": gate.hash_bytes(raw)}
    observation = {"subject": subject, "descriptor_hash": evidence.canonical_digest(descriptor),
                   "manifest_bytes": raw, "platform_bytes": raw, "observed_at": observed_at, "verifier": verifier}
    authorization = gate.authorize(decision, descriptor, observation, at=now())
    gate.require(authorization is not None, "LAB_AUTHORIZATION_DENIED")
    write(output / "authorization.json", authorization)
    coordinator = DispatchReplay(journal, scope=gate.LAB_SCOPE)
    result = coordinator.dispatch(authorization, descriptor, observation,
                                  lambda value: send(output, value, lose_ack=lose_ack), at=now())

    def unexpected_retry(_):
        write(output / "unexpected-replay.json", {"at": now()})
        raise RuntimeError("replay must skip the sender")

    replay = coordinator.dispatch(authorization, descriptor, observation, unexpected_retry, at=now())
    write(output / "dispatch.json", {"first": result, "replay": replay})
    expected = {"state": "HOLD", "reason": "ACK_UNKNOWN"} if lose_ack else None
    gate.require(not (output / "unexpected-replay.json").exists() and result == replay
                 and ((result == expected and (output / "receipt.json").is_file())
                      if lose_ack else result["state"] == "DISPATCHED"), "LAB_DISPATCH_NOT_CONFIRMED")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    p = commands.add_parser("assess")
    p.add_argument("case", choices=CASES)
    p.add_argument("source", type=Path)
    p.add_argument("scan", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--source-descriptor", type=Path)
    p.add_argument("--ci-build", type=int)
    p.add_argument("--transient-evidence", type=Path)
    p.add_argument("--db-evidence", type=Path, default=Path("/var/lib/uc01-b2-scan"))
    p.add_argument("--policy", type=Path, required=True)
    endpoint = commands.add_parser("finish")
    endpoint.add_argument("output", type=Path)
    endpoint.add_argument("observed_at")
    endpoint.add_argument("journal", type=Path)
    endpoint.add_argument("--lose-ack", action="store_true")
    endpoint.add_argument("--sealed-input", type=Path)
    args = cli.parse_args()
    if args.mode == "assess":
        args.output.mkdir(exist_ok=False)
        d, p, b, r = prepare(args.source, args.scan, args.source_descriptor, args.ci_build, args.policy, now(),
                             args.db_evidence)
        for name, data in (("descriptor", d), ("policy", p), ("build", b)):
            write(args.output / (name + ".json"), data)
        result = assess(args.case, d, p, b, r, args.output, transient_evidence=args.transient_evidence)
        write(args.output / "decision.json", result)
        print(json.dumps({"outcome": result["outcome"], "reason": result["reason_codes"],
                          "findings": len(result["finding_ids"])}))
    else:
        finish(args.output, args.observed_at, args.journal, lose_ack=args.lose_ack, inputs=args.sealed_input)
