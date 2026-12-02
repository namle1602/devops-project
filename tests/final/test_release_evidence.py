import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from tools.final import release_evidence as evidence


FIXTURES = Path(__file__).with_name("fixtures")
SCRIPT = Path(evidence.__file__)
V36_DIGEST = "sha256:94456874c6b2af09d9f2db170071225e27becea8f39b894a00922400b20c9e7a"
INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"


@pytest.fixture
def bundle():
    return evidence.read_json(FIXTURES / "v36-release.json")


@pytest.fixture
def history():
    return evidence.read_json(FIXTURES / "release-history-v1.json")


def event_data(bundle, event_type):
    return next(event["data"] for event in bundle["events"] if event["event_type"] == event_type)


def assert_issue(report, code):
    assert report["result"] == "FAIL"
    assert code in {issue["code"] for issue in report["issues"]}


def run_cli(arguments, tmp_path, seed="1"):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        cwd=tmp_path,
        env={**os.environ, "PYTHONHASHSEED": seed},
        check=False, capture_output=True, text=True,
    )


def test_replay_v36(bundle, history):
    report = evidence.replay(bundle, history)

    assert report["result"] == "PASS"
    assert report["scope"] == "local_replay"
    assert report["ci"] == {"job": "CI/devops-ci-pipeline", "build": 36}
    assert report["cd"] == {"job": "CD/devops-cd-pipeline", "build": 28}
    assert {item["release_id"] for item in report["targets"]} == {
        "cd-devops-cd-pipeline-28", "cd-devops-cd-pipeline-28-production",
    }
    assert report["expected_pod_image_id"].endswith(f"@{V36_DIGEST}")
    assert report["statuses"] == {
        "ci_build": "SUCCESS",
        "cd_jenkins_build": "SUCCESS",
        "release_operation": "SUCCESS",
        "recorder_stage": "SUCCESS",
        "evidence_recording": "SUCCESS",
    }
    assert {observation["scope"] for observation in report["evidence"]} == {
        "historical_execution", "registry_observation", "runtime_snapshot",
    }
    assert report["issues"] == []
    assert "platform_manifest" not in bundle["descriptor"]["artifact"]


def test_history_schema_one_preserves_legacy_records(bundle, history):
    history["releases"].append({"version": "32", "deployed_at": None})
    evidence.validate("history", history)
    assert evidence.replay(bundle, history)["result"] == "PASS"
    assert evidence.replay(bundle, {"schema_version": 1, "releases": []})["result"] == "FAIL"


@pytest.mark.parametrize("version", [0, 2, "1", True])
def test_unsupported_history_schema(version):
    with pytest.raises(evidence.EvidenceError, match="schema_version=1"):
        evidence.validate("history", {"schema_version": version, "releases": []})


@pytest.mark.parametrize(
    ("event_type", "field", "value", "code"),
    [
        ("ci_run", "commit", "a" * 40, "COMMIT_MISMATCH"),
        ("cd_run", "upstream", {"job": "CI/devops-ci-pipeline", "build": 35}, "UPSTREAM_MISMATCH"),
        ("registry_observation", "digest", "sha256:" + "a" * 64, "REGISTRY_MISMATCH"),
    ],
)
def test_mismatched_chain_fails(bundle, history, event_type, field, value, code):
    event_data(bundle, event_type)[field] = value
    assert_issue(evidence.replay(bundle, history), code)


@pytest.mark.parametrize(("field", "value"), [("namespace", "wrong-staging"), ("environment", "lab")])
def test_wrong_rollout_target_rejected(bundle, history, field, value):
    event_data(bundle, "rollout_observation")[field] = value
    with pytest.raises(evidence.EvidenceError, match="environment/namespace"):
        evidence.replay(bundle, history)


def test_release_id_mismatch(bundle, history):
    event_data(bundle, "rollout_observation")["release_id"] = "other-release"
    assert_issue(evidence.replay(bundle, history), "RELEASE_ID_MISMATCH")


def test_missing_required_event(bundle, history):
    bundle["events"] = [item for item in bundle["events"] if item["event_type"] != "recorder_result"]
    with pytest.raises(evidence.EvidenceError, match="Missing required events: recorder_result"):
        evidence.replay(bundle, history)


def test_missing_required_event_provenance(bundle, history):
    del bundle["events"][0]["evidence"]
    with pytest.raises(evidence.EvidenceError, match=r"required: evidence"):
        evidence.replay(bundle, history)


@pytest.mark.parametrize("rename", [False, True])
def test_duplicate_release_events(bundle, history, rename):
    duplicate = deepcopy(bundle["events"][1])
    if rename:
        duplicate["event_id"] = "second-cd-run-event"
    bundle["events"].append(duplicate)
    with pytest.raises(evidence.EvidenceError, match="Duplicate (event ID|release event)"):
        evidence.replay(bundle, history)


def test_duplicate_release_records(bundle, history):
    history["releases"].append(deepcopy(history["releases"][0]))
    assert_issue(evidence.replay(bundle, history), "HISTORY_RECORD_COUNT")


def test_wrong_pod_digest(bundle, history):
    rollout = event_data(bundle, "rollout_observation")
    rollout["pods"][0]["image_id"] = rollout["image"].rsplit(":", 1)[0] + "@sha256:" + "f" * 64
    assert_issue(evidence.replay(bundle, history), "POD_DIGEST_MISMATCH")


def test_endpoint_uid_disagrees_with_pods(bundle, history):
    production = next(item["data"] for item in bundle["events"] if item["event_id"] == "v36-production")
    production["endpoint_pod_uids"][0] = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert_issue(evidence.replay(bundle, history), "ENDPOINT_UID_MISMATCH")


def test_index_without_platform_evidence_fails(bundle, history):
    for artifact in (bundle["descriptor"]["artifact"], event_data(bundle, "registry_observation")):
        artifact["media_type"] = INDEX_MEDIA_TYPE
    report = evidence.replay(bundle, history)
    assert_issue(report, "PLATFORM_PROVENANCE_REQUIRED")
    assert report["expected_pod_image_id"] is None


def test_platform_digest_without_explicit_provenance_rejected(bundle, history):
    bundle["descriptor"]["artifact"]["platform_manifest"] = {
        "digest": V36_DIGEST, "os": "linux", "architecture": "amd64", "source": "image_config",
    }
    with pytest.raises(evidence.EvidenceError, match=r"platform_manifest: required: evidence"):
        evidence.replay(bundle, history)


def test_index_uses_proven_child_digest_for_pods(bundle, history):
    platform = {
        "digest": V36_DIGEST, "os": "linux", "architecture": "amd64",
        "source": "image_index_entry",
        "evidence": {
            "reference": "synthetic-index-child", "source": "pytest",
            "kind": "local_fixture", "scope": "synthetic_fixture",
        },
    }
    for artifact in (bundle["descriptor"]["artifact"], event_data(bundle, "registry_observation")):
        artifact.update(media_type=INDEX_MEDIA_TYPE, digest="sha256:" + "b" * 64, platform_manifest=platform)
    registry = next(item for item in bundle["events"] if item["event_type"] == "registry_observation")
    registry["evidence"] = platform["evidence"]

    report = evidence.replay(bundle, history)
    assert report["result"] == "PASS"
    assert report["declared_registry_digest"] != V36_DIGEST
    assert report["expected_pod_image_id"].endswith(f"@{V36_DIGEST}")

    platform["source"] = "image_config"
    assert_issue(evidence.replay(bundle, history), "PLATFORM_PROVENANCE_MISMATCH")


def test_recorder_failure_remains_visible_when_cd_is_success(bundle, history):
    recorder = event_data(bundle, "recorder_result")
    recorder.update(stage_status="UNSTABLE", recording_status="FAILURE")

    report = evidence.replay(bundle, history)

    assert_issue(report, "STATUS_NOT_SUCCESS")
    assert report["statuses"]["cd_jenkins_build"] == "SUCCESS"
    assert report["statuses"]["release_operation"] == "SUCCESS"
    assert report["statuses"]["recorder_stage"] == "UNSTABLE"
    assert report["statuses"]["evidence_recording"] == "FAILURE"


def test_replay_cli_deterministic_from_different_working_directory(bundle, tmp_path):
    initial_args = ["replay", str(FIXTURES / "v36-release.json"), str(FIXTURES / "release-history-v1.json")]
    first = run_cli(initial_args, tmp_path, "1")
    bundle["events"].reverse()
    reordered = tmp_path / "reordered.json"
    reordered.write_text(json.dumps(bundle), encoding="utf-8")
    again = run_cli(["replay", str(reordered), initial_args[-1]], tmp_path, "2")

    assert first.returncode == again.returncode == 0, first.stderr + again.stderr
    assert first.stdout == again.stdout
    assert json.loads(first.stdout)["result"] == "PASS"


def test_cli_returns_failure_for_invalid_json(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text('{"schema_version":1,"schema_version":2,"releases":[]}', encoding="utf-8")
    result = run_cli(["validate", "history", str(path)], tmp_path)
    assert result.returncode == 1
    assert "Duplicate JSON key: schema_version" in json.loads(result.stdout)["issues"][0]["detail"]
