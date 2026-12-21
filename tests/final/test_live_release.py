import hashlib

import pytest

from tools.final import approval, live_release as live


def test_registry_payload_matches_publisher_digest():
    raw = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","layers":[]}'
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    assert live.registry_manifest(raw, digest)["digest"] == digest
    with pytest.raises(ValueError, match="differs"):
        live.registry_manifest(raw, "sha256:" + "0" * 64)
    index = raw.replace(b"manifest.v1", b"index.v1")
    with pytest.raises(ValueError, match="single image manifest"):
        live.registry_manifest(index, "sha256:" + hashlib.sha256(index).hexdigest())


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "ROOT", tmp_path)
    monkeypatch.setenv("DEVOPS_PRODUCTION_APPROVERS", "release-owner")
    monkeypatch.setenv("FOUNDATION_ACTOR", "release-owner")
    monkeypatch.setenv("FOUNDATION_DECISION", "approve")
    run = {"job": "Production-Release/devops-cd-pipeline", "build": 1}
    context = approval.demo_context(run)
    context["descriptor"]["ci"]["job"] = live.CI_JOB
    context["descriptor"]["cd"] = run
    template = {"unchanged": True}
    monkeypatch.setattr(live, "target_state", lambda: (context["target_state"], template))
    live.put("descriptor.json", context["descriptor"])
    live.put("staging.json", context["staging"])
    live.put("staging-final.json", context["staging"])
    live.approval_step("open")
    return context


def test_approval_writes_actor_and_bound_release(gate):
    live.approval_step("decide")
    result = live.get("decision.json")
    assert result["decision"] == "APPROVED"
    assert result["actor"] == "release-owner"
    assert result["binding"] == live.get("request.json")["binding"]
    assert not (live.ROOT / "write-attempt.json").exists()


@pytest.mark.parametrize("case", ["reject", "timeout", "unauthorized", "drift"])
def test_unsafe_decision_cannot_reach_writer(gate, case, monkeypatch):
    if case == "reject":
        monkeypatch.setenv("FOUNDATION_DECISION", "reject")
    if case == "timeout":
        monkeypatch.setattr(live, "now", lambda: live.datetime.fromisoformat(live.get("request.json")["expires_at"]))
        monkeypatch.setenv("FOUNDATION_DECISION", "interrupted")
    if case == "unauthorized":
        monkeypatch.setenv("FOUNDATION_ACTOR", "other")
    if case == "drift":
        gate["target_state"]["resource_version"] = "2"
    with pytest.raises(ValueError):
        live.approval_step("decide")
    with pytest.raises(ValueError, match="Approval missing or expired"):
        live.run("deploy")
    assert not (live.ROOT / "write-attempt.json").exists()


def test_deploy_patch_tests_atomic_preconditions():
    patch = live.guarded_patch({"uid": "uid", "resource_version": "7"}, {"old": 1}, {"new": 2})
    assert [op["op"] for op in patch] == ["test", "test", "test", "replace"]
    assert [op["path"] for op in patch] == [
        "/metadata/uid", "/metadata/resourceVersion", "/spec/template", "/spec/template",
    ]


def test_lab_repository_is_bound_to_fixed_namespaces():
    assert live.release_repository({}) == live.IMAGE
    with pytest.raises(ValueError, match="fixed lab namespaces"):
        live.release_repository({"FOUNDATION_B1_LAB": "true", "PRODUCTION_NS": "devops-project"})
    assert live.release_repository({"FOUNDATION_B1_LAB": "true", "STAGING_NS": "foundation-b1-staging",
                                    "PRODUCTION_NS": "foundation-b1-target"}) == live.LAB_IMAGE


def test_import_index_alias_is_accepted_only_for_the_verified_lab_artifact():
    artifact = {"repository": live.LAB_IMAGE, "digest": live.LAB_MANIFEST}
    raw = live.LAB_IMPORT_INDEX
    assert live.resolved_image_id(artifact, "foundation-b1-target", raw) == (
        f"{live.LAB_IMAGE}@{live.LAB_MANIFEST}"
    )
    assert live.resolved_image_id(artifact, "devops-project", raw) == raw
    assert live.resolved_image_id({**artifact, "digest": "sha256:" + "0" * 64},
                                  "foundation-b1-target", raw) == raw
