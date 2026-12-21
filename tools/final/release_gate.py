"""Offline, TEST_ONLY release-gate evaluation. No network or job dispatch."""
import hashlib
import json
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from referencing import Registry, Resource

from tools.final import release_evidence as evidence


SCHEMA = Path(__file__).resolve().parents[2] / "schemas/gate-decision.v1.schema.json"
QUARANTINE = "registry.example.invalid/uc01/quarantine"
SINK = "uc01-offline-sink"
OFFLINE_SCOPE = "OFFLINE_TEST_ONLY"
LAB_SCOPE = "ISOLATED_LAB_TEST_ONLY"
PRODUCTION_SCOPE = "PRODUCTION_ENFORCEMENT"
BOUNDARIES = {
    OFFLINE_SCOPE: (QUARANTINE, "fixture-registry-reader", SINK),
    LAB_SCOPE: ("127.0.0.1:19551/uc01-quarantine/fixture", "uc01-verifier", "uc01-lab-sink"),
    PRODUCTION_SCOPE: ("ghcr.io/namle1602/devops-flask-app", "uc01-production-verifier",
                       "Production-Release/devops-cd-pipeline"),
}
PERMITTED = ("ALLOW", "ALLOW_WITH_EXCEPTION")
SCAN_ERRORS = ("SCAN_BUDGET_EXCEEDED", "SCANNER_UNAVAILABLE", "SCANNER_PERMANENT_ERROR")


class Rejected(ValueError):
    pass


class ScannerUnavailable(Exception):
    """Transient failure reported by the fixture scanner adapter."""


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def hash_bytes(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=1)
def schemas():
    gate = evidence.read_json(SCHEMA)
    descriptor = evidence.read_json(evidence.SCHEMAS / "release-descriptor.v1.schema.json")
    Draft202012Validator.check_schema(gate)
    registry = Registry().with_resources(
        (doc["$id"], Resource.from_contents(doc)) for doc in (gate, descriptor)
    )
    return gate, registry


def validate(kind, instance):
    gate, registry = schemas()
    schema = gate if kind == "decision" else {"$ref": f"{gate['$id']}#/$defs/{kind}"}
    Draft202012Validator(schema, registry=registry, format_checker=FormatChecker()).validate(instance)


def date(value):
    require(evidence.has_timestamp(value), "INVALID_TIMESTAMP")
    return datetime.fromisoformat(value)


def descriptor_subject(descriptor, os_name, architecture):
    evidence.validate("descriptor", descriptor)
    artifact = descriptor["artifact"]
    platform = evidence.check_artifact(artifact, artifact, require_artifact)
    selected = artifact.get("platform_manifest")
    if selected:
        require((os_name, architecture) == (selected["os"], selected["architecture"]), "PLATFORM_MISMATCH")
    return {
        "repository": artifact["repository"], "manifest": artifact["digest"],
        "platform": platform, "os": os_name, "architecture": architecture,
    }


def require_artifact(condition, code, detail):
    require(condition, code)


def read_report(raw):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=evidence.unique_object,
                          parse_constant=evidence.reject_non_json_number)
    except (ValueError, RecursionError):
        raise Rejected("MALFORMED_SCAN_JSON") from None


def collect_scan(scanner, retry, clock, *, proposed_seconds=120):
    """Local adapter protocol. Clock is monotonic; caller controls fixture retry delay."""
    deadline = clock() + proposed_seconds
    for attempt in range(2):
        if clock() >= deadline:
            return None, "SCAN_BUDGET_EXCEEDED"
        try:
            raw = scanner()
        except ScannerUnavailable:
            if clock() >= deadline:
                return None, "SCAN_BUDGET_EXCEEDED"
            if attempt == 0:
                retry()
                continue
            return None, "SCANNER_UNAVAILABLE"
        except (ValueError, OSError):
            return None, "SCANNER_PERMANENT_ERROR"
        if clock() >= deadline:
            return None, "SCAN_BUDGET_EXCEEDED"
        return raw, None


def evaluate(descriptor, subject, build, raw_report, policy, waivers=(), *, at, error=None, remote=None,
             scope=OFFLINE_SCOPE):
    """Evaluate immutable input evidence at a supplied clock instant."""
    now = date(at)
    decision = {
        "schema_version": 1, "scope": scope, "at": at,
        "outcome": "HOLD", "reason_codes": [], "binding": None, "scan": None,
        "finding_ids": [], "waivers": [], "authorization_expires_at": None,
    }
    try:
        validate("policy", policy)
        require(policy["status"] == ("OWNER_APPROVED" if scope == PRODUCTION_SCOPE else "TEST_ONLY"),
                "POLICY_SCOPE_MISMATCH")
        validate("subject", subject)
        validate("build", build["hashes"])
        original = descriptor_subject(descriptor, subject["os"], subject["architecture"])
        if remote is None:
            require(subject == original, "ARTIFACT_MISMATCH")
        else:
            verify_readback(remote, descriptor, scope=scope)
            require(subject == remote["subject"], "ARTIFACT_MISMATCH")
        require(build["ci"] == descriptor["ci"] and build["source_sha"] == descriptor["source"]["commit"]
                and build["junit_status"] == "SUCCESS" and build["subject"] == original,
                "BUILD_EVIDENCE_MISMATCH")
        decision["binding"] = {
            "source_sha": descriptor["source"]["commit"], "subject": subject,
            "descriptor_hash": evidence.canonical_digest(descriptor), "ci": descriptor["ci"],
            "target": BOUNDARIES[scope][2], "policy_version": policy["version"],
            "policy_hash": evidence.canonical_digest(policy), "build": build["hashes"],
        }
        require(error is None, error if error in SCAN_ERRORS else "SCAN_ERROR")
        require(isinstance(raw_report, bytes), "SCAN_MISSING")
        report = read_report(raw_report)
        validate("report", report)
        decision["scan"] = {
            "report_hash": hash_bytes(raw_report), "scanner": report["scanner"],
            "database": report["database"], "scanned_at": report["scanned_at"],
        }
        require(report["subject"] == subject and report["source_sha"] == decision["binding"]["source_sha"],
                "ARTIFACT_MISMATCH")
        require(report["build"] == build["hashes"], "BUILD_EVIDENCE_MISMATCH")
        require(report["scanner"] == policy["scanner"], "SCANNER_MISMATCH")
        require(report["database"]["version"] == policy["database_version"], "DATABASE_VERSION_MISMATCH")
        updated = date(report["database"]["updated_at"])
        scanned = date(report["scanned_at"])
        require(updated <= scanned <= now, "SCAN_CLOCK_INVALID")
        require(now - updated <= timedelta(seconds=policy["max_database_age_seconds"]), "DATABASE_STALE")
        require(now - scanned <= timedelta(seconds=policy["max_scan_age_seconds"]), "SCAN_STALE")
        findings = report["findings"]
        ids = sorted(item["id"] for item in findings)
        require(len(ids) == len(set(ids)), "DUPLICATE_FINDING")
        decision["finding_ids"] = ids
        blocked = sorted(item["id"] for item in findings if item["severity"] in policy["blocked_severities"])
        accepted = select_waivers(blocked, waivers, decision["binding"], policy, now)
        if len(accepted) != len(blocked):
            decision.update(outcome="BLOCK", reason_codes=["POLICY_FINDING"])
        else:
            require(all(item["severity"] != "UNKNOWN" for item in findings), "FINDING_SEVERITY_UNKNOWN")
            expiry = min(now + timedelta(seconds=policy["authorization_seconds"]),
                         updated + timedelta(seconds=policy["max_database_age_seconds"]),
                         scanned + timedelta(seconds=policy["max_scan_age_seconds"]),
                         *(date(w["expires_at"]) for w in accepted))
            require(expiry > now, "EVIDENCE_EXPIRING")
            decision.update(outcome="ALLOW_WITH_EXCEPTION" if accepted else "ALLOW",
                            reason_codes=["SCOPED_WAIVER" if accepted else "POLICY_CLEAR"],
                            waivers=accepted, authorization_expires_at=expiry.isoformat())
    except Rejected as fault:
        decision["reason_codes"] = [str(fault)]
    except (ValidationError, evidence.EvidenceError, TypeError, ValueError, KeyError, AttributeError):
        decision["reason_codes"] = ["INVALID_EVIDENCE"]
    validate("decision", decision)
    # Keep decisions stable if the caller later mutates its input documents.
    return json.loads(json.dumps(decision))


def select_waivers(blocked, waivers, binding, policy, now):
    eligible = {}
    for waiver in waivers:
        try:
            validate("waiver", waiver)
            expiry = date(waiver["expires_at"])
        except (ValidationError, Rejected):
            continue
        if (waiver["finding"] in blocked and waiver["approver"] in policy["waiver_approvers"]
                and waiver["source_sha"] == binding["source_sha"] and waiver["subject"] == binding["subject"]
                and waiver["target"] == binding["target"] and waiver["policy_hash"] == binding["policy_hash"]
                and expiry > now):
            previous = eligible.get(waiver["finding"])
            if previous is None or evidence.canonical_digest(waiver) < evidence.canonical_digest(previous):
                eligible[waiver["finding"]] = waiver
    return [eligible[finding] for finding in sorted(eligible)]


def verify_readback(readback, descriptor, *, scope=OFFLINE_SCOPE):
    date(readback["observed_at"])
    subject = readback["subject"]
    validate("subject", subject)
    repository, verifier, _ = BOUNDARIES[scope]
    require(subject["repository"] == repository and readback["verifier"] == verifier,
            "INVALID_READBACK")
    require(readback["descriptor_hash"] == evidence.canonical_digest(descriptor), "INVALID_READBACK")
    require(hash_bytes(readback["manifest_bytes"]) == subject["manifest"], "INVALID_READBACK")
    require(hash_bytes(readback["platform_bytes"]) == subject["platform"], "INVALID_READBACK")
    if subject["platform"] != subject["manifest"]:
        index = read_report(readback["manifest_bytes"])
        entries = [entry for entry in index.get("manifests", [])
                   if entry.get("platform", {}).get("os") == subject["os"]
                   and entry.get("platform", {}).get("architecture") == subject["architecture"]]
        require(len(entries) == 1 and entries[0]["digest"] == subject["platform"], "INVALID_READBACK")
    manifest = read_report(readback["platform_bytes"])
    require(manifest.get("schemaVersion") == 2 and isinstance(manifest.get("config"), dict)
            and isinstance(manifest.get("layers"), list), "INVALID_READBACK")


def fresh_allow(decision, at):
    validate("decision", decision)
    return (decision["outcome"] in PERMITTED
            and date(decision["at"]) <= date(at) < date(decision["authorization_expires_at"]))


def authorize(initial, descriptor, readback, *, at, rescanned=None):
    """Bind a verified registry observation to a fresh evaluator decision in the same scope."""
    scope = initial["scope"]
    _, _, sink = BOUNDARIES[scope]
    verify_readback(readback, descriptor, scope=scope)
    if not fresh_allow(initial, at):
        return None
    old = initial["binding"]
    require(old["descriptor_hash"] == readback["descriptor_hash"] and old["target"] == sink,
            "INVALID_READBACK")
    observed = date(readback["observed_at"])
    require(date(initial["at"]) <= observed <= date(at), "READBACK_CLOCK_INVALID")
    local = old["subject"]
    remote = readback["subject"]
    require((local["os"], local["architecture"]) == (remote["os"], remote["architecture"]),
            "PLATFORM_MISMATCH")
    effective = initial
    if (remote["manifest"], remote["platform"]) != (local["manifest"], local["platform"]):
        if rescanned is None or not fresh_allow(rescanned, at):
            return None
        expected = {**old, "subject": remote}
        require(rescanned["scope"] == scope and rescanned["binding"] == expected
                and date(rescanned["at"]) >= date(initial["at"])
                and date(rescanned["scan"]["scanned_at"]) >= observed,
                "RESCAN_BINDING_MISMATCH")
        effective = rescanned
    key = evidence.canonical_digest({"source": descriptor["source"], "ci": descriptor["ci"], "sink": sink})
    return {
        "key": key, "subject": remote.copy(), "sink": sink, "descriptor_hash": old["descriptor_hash"],
        "decision_hash": evidence.canonical_digest(effective), "at": at,
        "expires_at": effective["authorization_expires_at"],
    }
