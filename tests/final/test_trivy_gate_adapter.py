"""Contract regressions for normalized Trivy evidence."""
import json
from copy import deepcopy

import pytest

from tools.final import release_gate as gate
from tools.final.trivy_gate_adapter import junit_hash, normalize

from test_release_gate import Fixture, NOW, packet, plus


def inputs():
    fixture = Fixture()
    config_digest = json.loads(fixture.manifest)["config"]["digest"]
    report = {
        "SchemaVersion": 2,
        "ArtifactType": "container_image",
        "Trivy": {"Version": "0.77.0"},
        "CreatedAt": plus(-1),
        "Metadata": {"ImageID": config_digest, "ImageConfig": {"os": "linux", "architecture": "amd64"}},
        "Results": [{"Class": "os-pkgs", "Type": "wolfi", "Vulnerabilities": []}],
    }
    bom = {
        "bomFormat": "CycloneDX",
        "metadata": {"component": {"type": "container", "properties": [
            {"name": "aquasecurity:trivy:ImageID", "value": config_digest},
        ]}},
        "components": [{"type": "library", "name": "fixture-package"}],
    }
    return fixture, report, bom


def evaluate(fixture, report, bom):
    build, scan = normalize(
        manifest_bytes=fixture.manifest, raw_report=packet(report), raw_sbom=packet(bom),
        junit=b"<testsuite><testcase name='validate'/></testsuite>", descriptor=fixture.descriptor,
        scanner_version="0.77.0", db={"version": fixture.policy["database_version"], "updated_at": plus(-60)},
    )
    policy = {**fixture.policy, "scanner": scan["scanner"]}
    decision = gate.evaluate(fixture.descriptor, fixture.subject, build, packet(scan), policy, at=NOW)
    return scan, decision


def test_normalized_trivy_positive_and_policy_block():
    fixture, report, bom = inputs()
    scan, decision = evaluate(fixture, report, bom)
    assert decision["outcome"] == "ALLOW"
    assert scan["subject"] == fixture.subject
    rows = report["Results"][0]["Vulnerabilities"]
    rows.extend([
        {"VulnerabilityID": "FIXTURE-A", "Severity": "LOW"},
        {"VulnerabilityID": "FIXTURE-A", "Severity": "HIGH"},
        {"VulnerabilityID": "FIXTURE-B", "Severity": "UNKNOWN"},
    ])
    scan, decision = evaluate(fixture, report, bom)
    assert scan["findings"] == [{"id": "FIXTURE-A", "severity": "HIGH"},
                                {"id": "FIXTURE-B", "severity": "UNKNOWN"}]
    assert decision["outcome"] == "BLOCK"
    assert decision["authorization_expires_at"] is None
    rows[:] = rows[-1:]
    _, decision = evaluate(fixture, report, bom)
    assert decision["outcome"] == "HOLD"
    assert decision["reason_codes"] == ["FINDING_SEVERITY_UNKNOWN"]


def test_reject_unbound_or_insufficient_evidence():
    fixture, report, bom = inputs()
    wrong = deepcopy(report)
    wrong["Metadata"]["ImageID"] = "sha256:" + "0" * 64
    with pytest.raises(gate.Rejected, match="TRIVY_SUBJECT_MISMATCH"):
        evaluate(fixture, wrong, bom)
    wrong = deepcopy(report)
    wrong["Trivy"]["Version"] = "0.0.0"
    with pytest.raises(gate.Rejected, match="TRIVY_METADATA_MISMATCH"):
        evaluate(fixture, wrong, bom)
    wrong = deepcopy(report)
    wrong["Results"] = []
    with pytest.raises(gate.Rejected, match="TRIVY_OS_COVERAGE_MISSING"):
        evaluate(fixture, wrong, bom)
    bom["metadata"]["component"]["properties"] = []
    with pytest.raises(gate.Rejected, match="SBOM_SUBJECT_MISMATCH"):
        evaluate(fixture, report, bom)


@pytest.mark.parametrize("contents", [
    "<testcase><skipped/></testcase>", "<testcase><failure/></testcase>",
    "<testcase><error/></testcase>", "",
])
def test_junit_requires_successful_case(contents):
    junit = f"<testsuite>{contents}</testsuite>".encode()
    with pytest.raises(gate.Rejected, match="JUNIT_NOT_SUCCESS"):
        junit_hash(junit)

