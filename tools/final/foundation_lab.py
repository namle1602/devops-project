"""Produce and replay synthetic Foundation evidence in the isolated Jenkins lab."""
import argparse
import json
import os
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from tools.final import approval, release_evidence as evidence
from tools.final.webhook_queue import Push


REPOSITORY = "namle1602/devops-project"
REF = "refs/heads/main"
IMAGE_REPOSITORY = "registry.invalid/foundation-lab/app"
DRIFT_SCENARIOS = ("drift", "digest-drift", "release-drift")


def correlated_push(delivery, commit, key):
    if str(UUID(delivery)) != delivery:
        raise ValueError("Invalid lab delivery UUID")
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or commit == "0" * 40:
        raise ValueError("Invalid lab commit")
    push = Push(delivery, REPOSITORY, REF, commit)
    if key != push.key:
        raise ValueError("Lab event key does not match the source identity")
    return push


def origin(reference):
    return {
        "reference": reference, "source": "Foundation lab simulation",
        "scope": "synthetic_fixture", "kind": "local_fixture",
    }


def event(kind, reference, data):
    return {
        "schema_version": 1, "event_id": reference, "event_type": kind,
        "evidence": origin(reference), "data": data,
    }


def rollout(target, artifact):
    image = f"{artifact['repository']}@{artifact['digest']}"
    uid = str(uuid5(NAMESPACE_URL, target["release_id"]))
    return event("rollout_observation", target["release_id"], {
        **target, "image": image, "generation": 1, "observed_generation": 1,
        "desired": 1, "ready": 1, "updated": 1, "available": 1,
        "pods": [{"uid": uid, "image_id": image, "ready": True}],
        "endpoint_pod_uids": [uid],
    })


def prepare(push, ci, cd, *, smoke_passes=True):
    """Execute the synthetic build/registry/Staging adapters after CI acceptance."""
    ci_key = approval.request_key(ci)
    cd_key = approval.request_key(cd)
    # The simulated registry stores only this constructed subject, with no image push.
    subject = {"kind": "synthetic-build", "commit": push.commit, "ci": ci}
    artifact = {
        "repository": IMAGE_REPOSITORY, "tag": str(ci["build"]),
        "digest": evidence.canonical_digest(subject),
        "media_type": "application/vnd.oci.image.manifest.v1+json",
    }
    targets = [
        {"environment": name, "namespace": f"foundation-lab-{name}",
         "release_id": f"lab-{name}-{cd_key[7:31]}"}
        for name in ("staging", "production")
    ]
    descriptor = {
        "schema_version": 1, "version": artifact["tag"],
        "source": {"repository": push.repository, "ref": push.ref, "commit": push.commit},
        "ci": ci, "cd": cd, "artifact": artifact, "targets": targets,
    }
    evidence.validate("descriptor", descriptor)
    staging, production = targets
    context = {
        "descriptor": descriptor,
        "staging": {
            "rollout": rollout(staging, artifact),
            "smoke": {
                "status": "SUCCESS" if smoke_passes else "FAILURE", "jenkins_run": cd,
                "commit": push.commit, "image_digest": artifact["digest"],
                "release_id": staging["release_id"], "reference": "lab-staging-smoke",
            },
        },
        "target_state": {
            **production, "release_id": "lab-prior-release",
            "uid": "lab-prior-target-uid", "resource_version": "1",
            "image_digest": "sha256:" + "0" * 64,
        },
    }
    return context, [
        event("ci_run", "ci-" + ci_key[7:], {**ci, "commit": push.commit, "status": "SUCCESS"}),
        event("registry_observation", "lab-registry", artifact),
    ]


def finalize(context, ci_events, receipt, *, recorder_ok=True):
    """Observe the simulated Production release and recorder after an approved write."""
    descriptor = context["descriptor"]
    cd = descriptor["cd"]
    if receipt.get("state") != "DISPATCHED" or receipt.get("sink_attempted") is not True:
        raise ValueError("Expected a dispatched mock approval receipt")
    binding = approval.release_binding(context, cd)
    binding["staging_digest"] = evidence.canonical_digest(context["staging"])
    if (receipt.get("request_id") != approval.request_key(cd)
            or receipt.get("binding") != binding):
        raise ValueError("Mock approval receipt differs from the observed release")

    artifact = descriptor["artifact"]
    production = next(target for target in descriptor["targets"]
                      if target["environment"] == "production")
    commit = descriptor["source"]["commit"]
    bundle = {
        "descriptor": descriptor, "history_evidence": origin("lab-release-history"),
        "events": [
            *ci_events, context["staging"]["rollout"], rollout(production, artifact),
            event("cd_run", "lab-cd", {
                **cd, "commit": commit, "upstream": descriptor["ci"], "image_tag": artifact["tag"],
                "jenkins_status": "SUCCESS", "release_status": "SUCCESS",
            }),
            event("recorder_result", "lab-recorder", {
                **production, "cd_build": cd["build"],
                "stage_status": "SUCCESS" if recorder_ok else "UNSTABLE",
                "recording_status": "SUCCESS" if recorder_ok else "FAILURE",
            }),
        ],
    }
    history = {"schema_version": 1, "releases": []}
    if recorder_ok:
        history["releases"].append({
            "version": descriptor["version"], "commit": commit,
            "image": f"{artifact['repository']}@{artifact['digest']}",
            "environment": "production", "status": "success", "cd_build": cd["build"],
            "release_id": production["release_id"], "deployed_at": datetime.now(timezone.utc).isoformat(),
        })
    return bundle, history


def recorder_failure_only(result):
    production = next(target for target in result["targets"] if target["environment"] == "production")
    return sorted((issue["code"], issue["detail"]) for issue in result["issues"]) == [
        ("HISTORY_RECORD_COUNT", f"Expected one record for {production['release_id']}"),
        ("STATUS_NOT_SUCCESS", "evidence_recording=FAILURE"),
        ("STATUS_NOT_SUCCESS", "recorder_stage=UNSTABLE"),
    ]


def write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2)
        output.write("\n")


def check_replay(state):
    store = approval.ApprovalStore(state / "approval.sqlite")
    [receipt] = [item for item in store.receipts() if item["state"] == "DISPATCHED"]
    sink = state / "mock-sink.jsonl"
    before = sink.read_bytes()
    context = evidence.read_json(state / "context.json")
    policy = evidence.read_json(Path("lab/jenkins/approval-policy.example.json"))
    replay = approval.ApprovalGate(store).finish(
        context, context["descriptor"]["cd"], policy, receipt["actor"], "approve", approval.mock_sink(sink),
    )
    if replay["reason"] != "REPLAY" or replay["sink_attempted"] or sink.read_bytes() != before:
        raise ValueError("Approval replay reached the mock writer")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "drift", "finalize", "check-replay"))
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    state = args.state
    scenario = os.environ.get("LAB_SCENARIO", "normal")
    try:
        if scenario not in ("normal", "smoke-fail", "recorder-unstable", "replay", *DRIFT_SCENARIOS):
            raise ValueError("Unknown lab scenario")
        if args.command == "prepare":
            push = correlated_push(os.environ["DELIVERY_ID"], os.environ["COMMIT_SHA"], os.environ["EVENT_KEY"])
            run = {"job": os.environ["JOB_NAME"], "build": int(os.environ["BUILD_NUMBER"])}
            context, ci_events = prepare(push, run, run, smoke_passes=scenario != "smoke-fail")
            state.mkdir(parents=True)
            write_json(state / "trigger.json", {**asdict(push), "event_key": push.key, "jenkins_run": run})
            write_json(state / "ci-events.json", ci_events)
            write_json(state / "context.json", context)
        elif args.command == "drift":
            if scenario not in DRIFT_SCENARIOS:
                raise ValueError("Drift is restricted to the lab drift scenario")
            context = evidence.read_json(state / "context.json")
            if scenario == "digest-drift":
                context["descriptor"]["artifact"]["digest"] = "sha256:" + "f" * 64
            elif scenario == "release-drift":
                production = next(target for target in context["descriptor"]["targets"]
                                  if target["environment"] == "production")
                production["release_id"] += "-drift"
            else:
                context["target_state"]["resource_version"] = "2"
            (state / "context.json").write_text(json.dumps(context), encoding="utf-8")
        elif args.command == "check-replay":
            if scenario != "replay":
                raise ValueError("Replay check is restricted to the lab replay scenario")
            check_replay(state)
        else:
            context = evidence.read_json(state / "context.json")
            receipts = approval.ApprovalStore(state / "approval.sqlite").receipts()
            if not receipts:
                raise ValueError("Missing lab approval audit")
            bundle, history = finalize(context, evidence.read_json(state / "ci-events.json"),
                                       receipts[-1], recorder_ok=scenario != "recorder-unstable")
            write_json(state / "release.json", bundle)
            write_json(state / "history.json", history)
            result = evidence.replay(bundle, history)
            write_json(state / "replay.json", result)
            if result["result"] != "PASS":
                return 2 if scenario == "recorder-unstable" and recorder_failure_only(result) else 1
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"Foundation lab error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
