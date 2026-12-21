"""Bind a static Trivy scan and CycloneDX SBOM to a verified OCI subject."""
import argparse
import json
from pathlib import Path
from xml.etree.ElementTree import fromstring

from tools.final import release_gate as gate


SEVERITIES = ("LOW", "MEDIUM", "UNKNOWN", "HIGH", "CRITICAL")


def junit_hash(raw):
    gate.require(len(raw) <= 1024 * 1024 and b"<!DOCTYPE" not in raw.upper()
                 and b"<!ENTITY" not in raw.upper(), "JUNIT_INVALID")
    root = fromstring(raw)
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    gate.require(root.tag in ("testsuites", "testsuite") and suites and
                 any(case.find("skipped") is None for suite in suites for case in suite.findall("testcase")) and
                 not list(root.iter("failure")) and
                 not list(root.iter("error")), "JUNIT_NOT_SUCCESS")
    return gate.hash_bytes(raw)


def normalize(*, manifest_bytes, raw_report, raw_sbom, junit, descriptor, scanner_version, db):
    """Require the runner to supply the actual preserved subject and DB observation.

    The caller must bind these inputs to an isolated scanner invocation. Output
    normalization alone does not authenticate an independently supplied report.
    """
    manifest = gate.read_report(manifest_bytes)
    report = gate.read_report(raw_report)
    bom = gate.read_report(raw_sbom)
    gate.require(report["SchemaVersion"] == 2 and report["ArtifactType"] == "container_image"
                 and report["Trivy"]["Version"] == scanner_version, "TRIVY_METADATA_MISMATCH")
    config = report["Metadata"]["ImageConfig"]
    subject = gate.descriptor_subject(descriptor, config["os"], config["architecture"])
    manifest_sha = gate.hash_bytes(manifest_bytes)
    gate.require(manifest["mediaType"] == descriptor["artifact"]["media_type"]
                 and manifest_sha == subject["manifest"] == subject["platform"]
                 and manifest["config"]["digest"] == report["Metadata"]["ImageID"],
                 "TRIVY_SUBJECT_MISMATCH")
    component = bom["metadata"]["component"]
    image_ids = [item["value"] for item in component.get("properties", [])
                 if item.get("name") == "aquasecurity:trivy:ImageID"]
    gate.require(image_ids == [manifest["config"]["digest"]], "SBOM_SUBJECT_MISMATCH")
    gate.require(bom["bomFormat"] == "CycloneDX" and component["type"] == "container"
                 and isinstance(bom["components"], list) and bool(bom["components"]), "SBOM_INVALID")

    findings = {}
    results = report.get("Results")
    gate.require(isinstance(results, list) and any(
        row.get("Class") == "os-pkgs" and row.get("Type") for row in results
    ), "TRIVY_OS_COVERAGE_MISSING")
    for row in results:
        values = row.get("Vulnerabilities", [])
        gate.require(isinstance(values, list), "TRIVY_FINDINGS_INVALID")
        for item in values:
            name, severity = item["VulnerabilityID"], item["Severity"]
            gate.require(isinstance(name, str) and name.strip() and severity in SEVERITIES,
                         "TRIVY_FINDING_INVALID")
            previous = findings.get(name, severity)
            findings[name] = max(previous, severity, key=SEVERITIES.index)

    hashes = {"junit_hash": junit_hash(junit), "sbom_hash": gate.hash_bytes(raw_sbom)}
    source = descriptor["source"]["commit"]
    build = {"ci": descriptor["ci"], "source_sha": source, "subject": subject,
             "junit_status": "SUCCESS", "hashes": hashes}
    normalized = {"schema_version": 1, "source_sha": source, "subject": subject,
                  "scanner": {"identity": "trivy-isolated-static", "version": scanner_version},
                  "database": db, "scanned_at": report["CreatedAt"], "build": hashes,
                  "findings": [{"id": name, "severity": findings[name]} for name in sorted(findings)]}
    gate.validate("report", normalized)
    return build, normalized


def replay(batch, descriptor_path, at):
    """Replay a checked evidence bundle for analysis, without issue or dispatch authority."""
    descriptor = gate.read_report(descriptor_path.read_bytes())
    ci = gate.read_report((batch / "ci-evidence-v42.json").read_bytes())
    gate.require(ci["ci"] == descriptor["ci"] and ci["commit"] == descriptor["source"]["commit"]
                 and all(ci[key] == descriptor["artifact"][key]
                         for key in ("repository", "tag", "digest", "media_type")),
                 "CI_PROVENANCE_MISMATCH")
    db_meta = gate.read_report((batch / "cache/db/metadata.json").read_bytes())
    db_pin = gate.hash_bytes((batch / "db-manifest.json").read_bytes())
    policy = gate.read_report((batch / "policy-test-only.json").read_bytes())
    gate.require(db_pin == policy["database_version"], "DATABASE_VERSION_MISMATCH")
    build, report = normalize(
        manifest_bytes=(batch / "raw-manifest.json").read_bytes(),
        raw_report=(batch / "report/vuln.json").read_bytes(),
        raw_sbom=(batch / "report/sbom.json").read_bytes(),
        junit=(batch / "junit-v42.xml").read_bytes(),
        descriptor=descriptor,
        scanner_version=policy["scanner"]["version"],
        db={"version": db_pin, "updated_at": db_meta["UpdatedAt"]},
    )
    raw = json.dumps(report, sort_keys=True, indent=2).encode()
    return gate.evaluate(descriptor, build["subject"], build, raw, policy, at=at)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay the UC01-B2 static evidence bundle offline.")
    parser.add_argument("batch", type=Path)
    parser.add_argument("descriptor", type=Path)
    parser.add_argument("--at", required=True, help="UTC assessment instant for this evidence replay")
    args = parser.parse_args()
    print(json.dumps(replay(args.batch, args.descriptor, args.at), sort_keys=True, indent=2))
