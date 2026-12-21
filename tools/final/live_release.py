"""Build and verify evidence for the trusted Main CI/CD pipeline."""
import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tools.final import approval, release_evidence as evidence


ROOT = Path("logs/foundation-live")
CI_JOB = "Main-CI/devops-ci-pipeline"
IMAGE = "ghcr.io/namle1602/devops-flask-app"
LAB_IMAGE = "localhost/foundation-b1/flask"
LAB_MANIFEST = "sha256:523cf20e67adbe4361d1ea710dcd679473bfe09dba93ae13c7ddd16d8ffe4fdf"
LAB_IMPORT_INDEX = (
    "docker.io/library/import-2026-12-20@sha256:"
    "95c289d37a5604237a716e901afa592c2756435ffe30d33a43ae819526414c5c"
)
MANIFESTS = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
RELEASE_LABEL = "devops.example.com/release-id"


def now():
    return datetime.now(timezone.utc)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def put(name, document):
    with (ROOT / name).open("x", encoding="utf-8") as output:
        json.dump(document, output, sort_keys=True, indent=2)
        output.write("\n")


def get(name):
    return evidence.read_json(ROOT / name)


def release_repository(env):
    if env.get("FOUNDATION_B1_LAB") != "true":
        return IMAGE
    require((env.get("STAGING_NS"), env.get("PRODUCTION_NS"))
            == ("foundation-b1-staging", "foundation-b1-target"),
            "A local lab image requires the two fixed lab namespaces")
    return LAB_IMAGE


def resolved_image_id(artifact, namespace, observed):
    # The checksum-verified lab archive index has exactly one entry, LAB_MANIFEST.
    # CRI may return that index alias even when the Pod spec pins its manifest.
    if (namespace in ("foundation-b1-staging", "foundation-b1-target")
            and artifact["repository"] == LAB_IMAGE and artifact["digest"] == LAB_MANIFEST
            and observed == LAB_IMPORT_INDEX):
        return f"{LAB_IMAGE}@{LAB_MANIFEST}"
    return observed


def registry_manifest(raw, expected_digest):
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    require(digest == expected_digest, "Registry readback differs from publisher digest")
    manifest = json.loads(raw)
    media = manifest.get("mediaType")
    require(media in MANIFESTS and manifest.get("schemaVersion") == 2
            and isinstance(manifest.get("layers"), list), "Expected a single image manifest")
    return {"digest": digest, "media_type": media}


def deployment(ns):
    return kubectl_json(ns, "get", "deployment", "flask-deployment")


def kubectl_json(ns, *args):
    return json.loads(subprocess.check_output(
        ["kubectl", "--namespace", ns, *args, "-o", "json"], timeout=30,
    ))


def template_image(template):
    [primary] = [c["image"] for c in template["spec"]["containers"] if c["name"] == "flask-app"]
    return primary


def rollout(descriptor, target, deploy, pods):
    ns = target["namespace"]
    image = f"{descriptor['artifact']['repository']}@{descriptor['artifact']['digest']}"
    template = deploy["spec"]["template"]
    require(deploy["metadata"]["namespace"] == ns and template_image(template) == image
            and template["metadata"]["annotations"][RELEASE_LABEL] == target["release_id"],
            "Deployment identity mismatch")
    status = deploy["status"]
    rows = []
    for pod in pods:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        require(pod["metadata"]["annotations"][RELEASE_LABEL] == target["release_id"]
                and template_image(pod) == image, "Pod release or image differs")
        [container] = [c for c in pod["status"]["containerStatuses"] if c["name"] == "flask-app"]
        image_id = resolved_image_id(descriptor["artifact"], ns, container["imageID"])
        rows.append({"uid": pod["metadata"]["uid"], "image_id": image_id,
                     "ready": container.get("ready") is True and any(
                         c.get("type") == "Ready" and c.get("status") == "True"
                         for c in pod["status"].get("conditions", []))})
    result = {**target, "image": image, "generation": deploy["metadata"]["generation"],
              "observed_generation": status.get("observedGeneration", 0),
              "desired": deploy["spec"]["replicas"], "ready": status.get("readyReplicas", 0),
              "updated": status.get("updatedReplicas", 0), "available": status.get("availableReplicas", 0),
              "pods": sorted(rows, key=lambda pod: pod["uid"])}
    evidence.check_rollout(target, result, {image}, image,
                           lambda ok, code, detail: require(ok, f"{code}: {detail}"))
    return result


def observe(environment):
    descriptor = get("descriptor.json")
    target = next(t for t in descriptor["targets"] if t["environment"] == environment)
    ns = target["namespace"]
    return rollout(descriptor, target, deployment(ns),
                   kubectl_json(ns, "get", "pods", "-l", "app=flask-app")["items"])


def observe_staging():
    data = observe("staging")
    verified_rollout = {"schema_version": 1, "event_id": "staging", "event_type": "rollout_observation",
                        "evidence": {"reference": "staging.json", "source": "Kubernetes API",
                                     "kind": "saved_output", "scope": "runtime_snapshot"}, "data": data}
    pod_data = subprocess.check_output(
        ["kubectl", "-n", data["namespace"], "exec", "deployment/flask-deployment", "--", "python", "-c",
         """import json, sys, urllib.request
base = f'http://flask-service.{sys.argv[1]}.svc.cluster.local'
with urllib.request.urlopen(base + '/health', timeout=15) as r:
    assert r.status == 200 and json.load(r).get('status') == 'healthy'
with urllib.request.urlopen(base + '/api/info', timeout=15) as r:
    assert r.status == 200
    print(json.dumps(json.load(r)))
""", data["namespace"]], timeout=40,
    )
    info = json.loads(pod_data)
    descriptor = get("descriptor.json")
    require(info.get("application") == "devops-release-tracker" and info.get("environment") == "staging"
            and str(info.get("version")) == descriptor["version"]
            and info.get("commit") == descriptor["source"]["commit"], "Staging application identity mismatch")
    require(data == observe("staging"), "Staging changed during smoke test")
    return {"rollout": verified_rollout,
            "smoke": {"status": "SUCCESS", "jenkins_run": descriptor["cd"], "commit": info["commit"],
                      "image_digest": descriptor["artifact"]["digest"], "release_id": data["release_id"],
                      "reference": "staging.json"}}


def target_state():
    ns = os.environ["PRODUCTION_NS"]
    deploy = deployment(ns)
    metadata, template = deploy["metadata"], deploy["spec"]["template"]
    require(metadata["namespace"] == ns, "Wrong Production namespace")
    state = {"uid": metadata["uid"], "resource_version": metadata["resourceVersion"],
             "environment": "production", "namespace": ns,
             "release_id": template["metadata"].get("annotations", {}).get(RELEASE_LABEL, ""),
             "image_digest": template_image(template).partition("@")[2]}
    if not state["image_digest"]:
        pods = kubectl_json(ns, "get", "pods", "-l", "app=flask-app")["items"]
        digests = {
            c["imageID"].partition("@")[2]
            for pod in pods if not pod["metadata"].get("deletionTimestamp")
            for c in pod["status"].get("containerStatuses", [])
            if c["name"] == "flask-app" and c["ready"]
        }
        require(len(digests) == 1 and all(digests), "Could not identify the active Production digest")
        state["image_digest"], = digests
    return state, template


def policy():
    actors = [actor.strip() for actor in os.environ.get("DEVOPS_PRODUCTION_APPROVERS", "").split(",")]
    result = {"allowed_actors": actors, "ttl_seconds": 300}
    approval.validate_policy(result)
    return result


def guarded_patch(state, old_template, desired_template):
    return [
        {"op": "test", "path": "/metadata/uid", "value": state["uid"]},
        {"op": "test", "path": "/metadata/resourceVersion", "value": state["resource_version"]},
        {"op": "test", "path": "/spec/template", "value": old_template},
        {"op": "replace", "path": "/spec/template", "value": desired_template},
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("registry", "descriptor", "staging", "submitters", "open", "decide", "deny",
                                         "deploy", "observe-production"))
    step = parser.parse_args().step
    try:
        run(step)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Foundation release stopped: {error}\n")


def run(step):
    env = os.environ
    if step == "registry":
        expected = (ROOT / "publisher-digest.txt").read_text().strip()
        observed = registry_manifest((ROOT / "registry-manifest.json").read_bytes(), expected)
        put("ci-evidence.json", {"schema_version": 1,
                                "ci": {"job": env["JOB_NAME"], "build": int(env["BUILD_NUMBER"])},
                                "commit": env["SOURCE_COMMIT"], "repository": IMAGE,
                                "tag": env["IMAGE_TAG"], **observed})
        print(observed["media_type"])
    elif step == "descriptor":
        descriptor = {
            "schema_version": 1, "version": env["IMAGE_TAG"],
            "source": {"repository": "namle1602/devops-project", "ref": "refs/heads/main",
                       "commit": env["CI_COMMIT"]},
            "ci": {"job": CI_JOB, "build": int(env["IMAGE_TAG"])},
            "cd": {"job": env["JOB_NAME"], "build": int(env["BUILD_NUMBER"])},
            "artifact": {"repository": release_repository(env), "tag": env["IMAGE_TAG"], "digest": env["IMAGE_DIGEST"],
                         "media_type": env["IMAGE_MEDIA_TYPE"]},
            "targets": [{"environment": name.lower(), "namespace": env[name + "_NS"],
                         "release_id": env[name + "_RELEASE_ID"]} for name in ("STAGING", "PRODUCTION")],
        }
        evidence.validate("descriptor", descriptor)
        require(descriptor["artifact"]["media_type"] in MANIFESTS, "Multi-platform release must be reviewed")
        put("descriptor.json", descriptor)
    elif step == "staging":
        put(env.get("FOUNDATION_STAGING_FILE", "staging.json"), observe_staging())
    elif step == "observe-production":
        put("production-rollout.json", observe("production"))
    elif step == "submitters":
        print(",".join(policy()["allowed_actors"]))
    elif step in ("open", "decide"):
        approval_step(step)
    elif step == "deny":
        if not (ROOT / "decision.json").exists():
            put("decision.json", {"decision": "EVIDENCE_RECHECK_FAILED",
                                  "actor": env.get("FOUNDATION_ACTOR"), "at": now().isoformat()})
    elif step == "deploy":
        request, decision = get("request.json"), get("decision.json")
        require(decision["decision"] == "APPROVED" and decision["binding"] == request["binding"]
                and decision["actor"] in policy()["allowed_actors"]
                and now() < datetime.fromisoformat(request["expires_at"]), "Approval missing or expired")
        state, old_template = target_state()
        require(state == request["target_state"] and evidence.canonical_digest(old_template) == request["template_hash"],
                "Production target drifted before write")
        raw = subprocess.check_output(["kubectl", "create", "--dry-run=client", "-f",
                                       "production-deployment-rendered.yaml", "-o", "json"], timeout=30)
        desired = json.loads(raw)
        target = request["binding"]["target"]
        require(desired["metadata"]["namespace"] == state["namespace"]
                and desired["metadata"]["name"] == "flask-deployment"
                and desired["spec"]["template"]["metadata"]["annotations"][RELEASE_LABEL] == target["release_id"]
                and template_image(desired["spec"]["template"]) == env["DEPLOY_IMAGE"]
                == f"{release_repository(env)}@{request['binding']['registry_digest']}",
                "Rendered target differs from approval")
        with Path("production-previous-image.txt").open("x", encoding="utf-8") as output:
            output.write(template_image(old_template))
        with Path("production-previous-template.json").open("x", encoding="utf-8") as output:
            json.dump(old_template, output)
        require(now() < datetime.fromisoformat(request["expires_at"]), "Approval expired before write")
        put("write-attempt.json", {"at": now().isoformat(), "actor": decision["actor"], "target": target})
        subprocess.run(["kubectl", "-n", state["namespace"], "patch", "deployment", "flask-deployment",
                        "--type=json", "-p", json.dumps(guarded_patch(state, old_template, desired["spec"]["template"]))],
                       check=True, timeout=30)


def approval_step(step):
    root_request = ROOT / "request.json"
    if step == "decide" and os.environ.get("FOUNDATION_DECISION") != "approve":
        decision = os.environ.get("FOUNDATION_DECISION", "interrupted")
        if decision == "interrupted" and now() >= datetime.fromisoformat(get(root_request.name)["expires_at"]):
            decision = "timeout"
        put("decision.json", {"decision": decision.upper(), "actor": os.environ.get("FOUNDATION_ACTOR") or None,
                              "at": now().isoformat()})
        require(False, "Production approval declined or interrupted")
    descriptor = get("descriptor.json")
    state, template = target_state()
    context = {"descriptor": descriptor, "target_state": state,
               "staging": get("staging.json" if step == "open" else "staging-final.json")}
    if step == "open":
        allowed = policy()
        binding = approval.release_binding(context, descriptor["cd"])
        approval.check_staging(context, descriptor["cd"], binding)
        binding["staging_digest"] = evidence.canonical_digest(context["staging"])
        put(root_request.name, {"binding": binding, "target_state": state,
                                "template_hash": evidence.canonical_digest(template), "at": now().isoformat(),
                                "expires_at": (now() + timedelta(seconds=allowed["ttl_seconds"])).isoformat()})
        print(json.dumps(binding, indent=2))
        return
    request = get(root_request.name)
    actor = os.environ["FOUNDATION_ACTOR"]
    try:
        require(actor in policy()["allowed_actors"], "Actor is outside policy")
        require(now() < datetime.fromisoformat(request["expires_at"]), "Approval expired")
        approval.revalidate(context, descriptor["cd"], request["binding"])
        require(evidence.canonical_digest(template) == request["template_hash"], "Production template drift")
    except ValueError:
        put("decision.json", {"decision": "DENIED", "actor": actor, "at": now().isoformat()})
        raise
    put("decision.json", {"decision": "APPROVED", "actor": actor, "at": now().isoformat(),
                          "binding": request["binding"]})


if __name__ == "__main__":
    main()
