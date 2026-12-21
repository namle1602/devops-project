import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from tools.final import release_evidence as evidence
from tools.final import release_gate as gate
from tools.final.release_gate_replay import DispatchReplay, MockQuarantine, MockSink


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = evidence.read_json(ROOT / "tests/final/fixtures/uc01-b1.json")
NOW = FIXTURE["clock"]


def plus(seconds):
    return (gate.date(NOW) + timedelta(seconds=seconds)).isoformat()


def packet(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def manifest(extra=None):
    config = packet({"os": "linux", "architecture": "amd64", "rootfs": {"type": "layers", "diff_ids": []}})
    doc = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
           "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                      "digest": gate.hash_bytes(config), "size": len(config)}, "layers": []}
    if extra is not None:
        doc["annotations"] = {"org.opencontainers.image.description": extra}
    return packet(doc)


class Fixture:
    def __init__(self):
        self.manifest = manifest()
        self.descriptor = {
            "schema_version": 1, "version": "fixture-1",
            "source": {"repository": "fixture/benign", "ref": "refs/heads/fixture", "commit": FIXTURE["source_sha"]},
            "ci": {"job": "fixture/ci", "build": 1}, "cd": {"job": "fixture/cd", "build": 1},
            "artifact": {"repository": "build.example.invalid/uc01/benign", "tag": "fixture-1",
                         "digest": gate.hash_bytes(self.manifest),
                         "media_type": "application/vnd.oci.image.manifest.v1+json"},
            "targets": [{"environment": "lab", "namespace": "uc01-fixture", "release_id": "fixture-1"}],
        }
        self.subject = gate.descriptor_subject(self.descriptor, "linux", "amd64")
        self.build = {"ci": self.descriptor["ci"], "source_sha": FIXTURE["source_sha"],
                      "subject": self.subject.copy(),
                      "junit_status": "SUCCESS",
                      "hashes": {"junit_hash": gate.hash_bytes(FIXTURE["junit"].encode()),
                                 "sbom_hash": gate.hash_bytes(packet(FIXTURE["sbom"]))}}
        self.policy = yaml.safe_load((ROOT / "lab/security/policy.example.yaml").read_text())
        self.report = {"schema_version": 1, "subject": self.subject.copy(),
                       "source_sha": FIXTURE["source_sha"], "scanner": self.policy["scanner"].copy(),
                       "database": {"version": self.policy["database_version"], "updated_at": plus(-60)},
                       "scanned_at": plus(-1), "build": self.build["hashes"].copy(), "findings": []}

    def evaluate(self, report=None, *, at=NOW, waivers=(), remote=None, error=None):
        report = self.report if report is None else report
        return gate.evaluate(self.descriptor, remote["subject"] if remote else self.subject,
                             self.build, packet(report) if isinstance(report, dict) else report,
                             self.policy, waivers, at=at, remote=remote, error=error)

    def waiver(self, expires):
        return {"id": "fixture-waiver", "finding": FIXTURE["finding"]["id"],
                "approver": "fixture-security-owner", "source_sha": FIXTURE["source_sha"],
                "subject": self.subject.copy(), "target": gate.SINK,
                "policy_hash": evidence.canonical_digest(self.policy), "expires_at": expires}

    def publish(self, decision, *, changed=False):
        registry = MockQuarantine()
        changed_bytes = manifest("registry representation changed")
        output = (changed_bytes, changed_bytes) if changed else None
        key = registry.publish(decision, self.descriptor, self.manifest, self.manifest, at=NOW,
                               registry_output=output)
        return registry, key


@pytest.fixture
def f():
    return Fixture()


def test_lab_authorization_rejects_offline_readback(f, tmp_path):
    decision = gate.evaluate(f.descriptor, f.subject, f.build, packet(f.report), f.policy,
                             at=NOW, scope=gate.LAB_SCOPE)
    mock_registry, key = f.publish(f.evaluate())
    mock_readback = mock_registry.readback(key)
    with pytest.raises(gate.Rejected, match="INVALID_READBACK"):
        gate.authorize(decision, f.descriptor, mock_readback, at=plus(1))

    repository, verifier, sink = gate.BOUNDARIES[gate.LAB_SCOPE]
    lab_readback = {**mock_readback, "verifier": verifier,
                    "subject": {**mock_readback["subject"], "repository": repository}}
    authorization = gate.authorize(decision, f.descriptor, lab_readback, at=plus(1))
    assert authorization["sink"] == sink
    with pytest.raises(gate.Rejected, match="INVALID_READBACK"):
        DispatchReplay(tmp_path / "offline.sqlite").dispatch(
            authorization, f.descriptor, lab_readback, lambda _: None, at=plus(2))


def test_lab_database_freshness_boundary(f):
    policy = yaml.safe_load((ROOT / "lab/security/policy.lab.yaml").read_text())
    assert policy["status"] == "TEST_ONLY"
    assert policy["blocked_severities"] == ["HIGH", "CRITICAL"]
    policy.update(scanner=f.report["scanner"], database_version=f.report["database"]["version"])
    elapsed = policy["max_database_age_seconds"]
    assert elapsed == 86400
    f.report["database"]["updated_at"] = plus(-elapsed + 1)
    decision = gate.evaluate(f.descriptor, f.subject, f.build, packet(f.report), policy, at=NOW)
    assert decision["outcome"] == "ALLOW"
    assert decision["authorization_expires_at"] == plus(1)
    decision = gate.evaluate(f.descriptor, f.subject, f.build, packet(f.report), policy, at=plus(2))
    assert decision["outcome"] == "HOLD"
    assert decision["reason_codes"] == ["DATABASE_STALE"]


def test_a01_positive_authorization_replay_and_receipt(f, tmp_path):
    initial = f.evaluate()
    assert initial == f.evaluate()
    assert initial["outcome"] == "ALLOW"
    registry, key = f.publish(initial)
    assert registry.publish(initial, f.descriptor, f.manifest, f.manifest, at=NOW) == key
    assert len(registry.attempts) == 1
    remote = registry.readback(key)
    authorization = gate.authorize(initial, f.descriptor, remote, at=plus(1))
    assert authorization["subject"] == remote["subject"]
    sink = MockSink()
    path = tmp_path / "dispatch.sqlite"
    result = DispatchReplay(path).dispatch(authorization, f.descriptor, remote, sink.send, at=plus(2))
    assert result["state"] == "DISPATCHED"
    assert result["receipt"]["authorization_hash"] == evidence.canonical_digest(authorization)
    assert DispatchReplay(path).dispatch(authorization, f.descriptor, remote, sink.send, at=plus(3)) == result
    assert len(sink.attempts) == len(sink.receipts) == 1
    assert DispatchReplay(path).dispatch(authorization, f.descriptor, remote, sink.send,
                                         at=plus(300))["reason"] == "AUTHORIZATION_EXPIRED"


@pytest.mark.parametrize("loss", ["timeout", "bad-receipt"])
def test_a01_ack_unknown_holds_across_reopen(f, tmp_path, loss):
    initial = f.evaluate()
    registry, key = f.publish(initial)
    remote = registry.readback(key)
    auth = gate.authorize(initial, f.descriptor, remote, at=plus(1))
    sink = MockSink()
    path = tmp_path / "dispatch.sqlite"

    def send(identity):
        receipt = sink.send(identity, lose_ack=loss == "timeout")
        return {**receipt, "authorization_hash": "incorrect"}

    expected = {"state": "HOLD", "reason": "ACK_UNKNOWN"}
    assert DispatchReplay(path).dispatch(auth, f.descriptor, remote, send, at=plus(2)) == expected
    assert DispatchReplay(path).dispatch(auth, f.descriptor, remote, sink.send, at=plus(3)) == expected
    assert len(sink.attempts) == len(sink.receipts) == 1


@pytest.mark.parametrize("finding", [False, True])
def test_a01_remote_digest_requires_independent_rescan(f, tmp_path, finding):
    initial = f.evaluate()
    registry, key = f.publish(initial, changed=True)
    remote = registry.readback(key)
    assert remote["subject"]["manifest"] != initial["binding"]["subject"]["manifest"]
    assert gate.authorize(initial, f.descriptor, remote, at=plus(1)) is None
    report = {**f.report, "subject": remote["subject"], "scanned_at": plus(2),
              "findings": [FIXTURE["finding"]] if finding else []}
    rescanned = f.evaluate(report, at=plus(2), remote=remote)
    auth = gate.authorize(initial, f.descriptor, remote, at=plus(3), rescanned=rescanned)
    sink = MockSink()
    result = DispatchReplay(tmp_path / "dispatch.sqlite").dispatch(auth, f.descriptor, remote, sink.send, at=plus(4))
    if finding:
        assert rescanned["outcome"] == "BLOCK"
        assert auth is None and result["state"] == "HOLD"
        assert sink.attempts == []
    else:
        assert rescanned["outcome"] == "ALLOW"
        assert auth["subject"] == remote["subject"] and result["state"] == "DISPATCHED"
        assert len(sink.attempts) == 1
    assert len(registry.attempts) == 1


def test_a01_tampered_readback_or_wrong_platform(f):
    initial = f.evaluate()
    registry, key = f.publish(initial)
    remote = registry.readback(key)
    with pytest.raises(gate.Rejected, match="INVALID_READBACK"):
        gate.authorize(initial, f.descriptor, {**remote, "manifest_bytes": b"{}"}, at=plus(1))
    remote["subject"]["architecture"] = "arm64"
    with pytest.raises(gate.Rejected, match="PLATFORM_MISMATCH"):
        gate.authorize(initial, f.descriptor, remote, at=plus(1))


def test_a02_synthetic_finding_blocks_without_publish_or_dispatch(f, tmp_path):
    f.report["findings"] = [FIXTURE["finding"]]
    blocked = f.evaluate()
    assert blocked["outcome"] == "BLOCK"
    assert blocked["reason_codes"] == ["POLICY_FINDING"]
    assert blocked["finding_ids"] == ["FIXTURE-001"]
    assert blocked["authorization_expires_at"] is None
    registry, key = f.publish(blocked)
    sink = MockSink()
    assert DispatchReplay(tmp_path / "db").dispatch(None, f.descriptor, None, sink.send, at=NOW)["state"] == "HOLD"
    assert key is None and registry.attempts == sink.attempts == []


@pytest.mark.parametrize(("case", "expected", "reason"), [
    ("transient", "HOLD", "SCANNER_UNAVAILABLE"),
    ("stale", "HOLD", "DATABASE_STALE"),
    ("malformed", "HOLD", "MALFORMED_SCAN_JSON"),
    ("wrong-subject", "HOLD", "ARTIFACT_MISMATCH"),
    ("expired-waiver", "BLOCK", "POLICY_FINDING"),
    ("valid-waiver", "ALLOW_WITH_EXCEPTION", "SCOPED_WAIVER"),
])
def test_a03_fail_closed_and_scoped_waiver(f, tmp_path, case, expected, reason):
    report = deepcopy(f.report)
    report["findings"] = [FIXTURE["finding"]]
    waivers = [f.waiver(plus(-1 if case == "expired-waiver" else 60))]
    error = None
    if case == "transient":
        calls = []

        def transient():
            calls.append("scan")
            raise gate.ScannerUnavailable

        report, error = gate.collect_scan(transient, lambda: calls.append("retry"), lambda: 0)
        assert calls == ["scan", "retry", "scan"]
    if case == "stale":
        report["database"]["updated_at"] = plus(-3601)
    if case == "malformed":
        report = b'{"subject":'
    if case == "wrong-subject":
        report["subject"]["platform"] = "sha256:" + "e" * 64
    decision = f.evaluate(report, error=error, waivers=waivers)
    assert decision["outcome"] == expected and decision["reason_codes"] == [reason]
    registry, key = f.publish(decision)
    sink = MockSink()
    replay = DispatchReplay(tmp_path / "db")
    if case != "valid-waiver":
        assert key is None and decision["authorization_expires_at"] is None
        assert replay.dispatch(None, f.descriptor, None, sink.send, at=NOW)["state"] == "HOLD"
        assert registry.attempts == sink.attempts == []
    else:
        remote = registry.readback(key)
        auth = gate.authorize(decision, f.descriptor, remote, at=plus(1))
        assert gate.date(auth["expires_at"]) == gate.date(plus(60))
        assert replay.dispatch(auth, f.descriptor, remote, sink.send, at=plus(2))["state"] == "DISPATCHED"
        assert len(registry.attempts) == len(sink.attempts) == 1


def test_a03_permanent_failure_stops_and_transient_budget_expires():
    def permanent():
        raise OSError("fixture")

    def transient():
        raise gate.ScannerUnavailable

    def no_retry():
        pytest.fail("must not retry")

    assert gate.collect_scan(permanent, no_retry, lambda: 0) == (None, "SCANNER_PERMANENT_ERROR")
    ticks = iter((0, 1, 120))
    assert gate.collect_scan(transient, no_retry, lambda: next(ticks)) == (None, "SCAN_BUDGET_EXCEEDED")


@pytest.mark.parametrize("field", ["target", "source_sha", "policy_hash", "approver"])
def test_waiver_cannot_extend_its_scope(f, field):
    f.report["findings"] = [FIXTURE["finding"]]
    waiver = f.waiver(plus(60))
    waiver[field] = {"target": "different", "source_sha": "e" * 40,
                     "policy_hash": "sha256:" + "c" * 64, "approver": "untrusted"}[field]
    assert f.evaluate(waivers=[waiver])["outcome"] == "BLOCK"


def test_index_readback_binds_the_selected_platform(f):
    initial = f.evaluate()
    selected = manifest("new selected platform")
    index = packet({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                    "manifests": [{"digest": gate.hash_bytes(selected),
                                   "platform": {"os": "linux", "architecture": "amd64"}}]})
    registry = MockQuarantine()
    key = registry.publish(initial, f.descriptor, f.manifest, f.manifest, at=NOW,
                           registry_output=(index, selected))
    remote = registry.readback(key)
    rescanned = f.evaluate({**f.report, "subject": remote["subject"], "scanned_at": plus(1)},
                           at=plus(1), remote=remote)
    auth = gate.authorize(initial, f.descriptor, remote, at=plus(2), rescanned=rescanned)
    assert auth["subject"]["manifest"] == gate.hash_bytes(index)
    assert auth["subject"]["platform"] == gate.hash_bytes(selected)
    wrong = {**remote, "subject": {**remote["subject"], "architecture": "arm64"}}
    with pytest.raises(gate.Rejected, match="INVALID_READBACK"):
        gate.verify_readback(wrong, f.descriptor)


def test_future_readback_blocks_authorization(f):
    initial = f.evaluate()
    registry, key = f.publish(initial)
    remote = registry.readback(key)
    with pytest.raises(gate.Rejected, match="READBACK_CLOCK_INVALID"):
        gate.authorize(initial, f.descriptor, {**remote, "observed_at": plus(60)}, at=plus(1))
