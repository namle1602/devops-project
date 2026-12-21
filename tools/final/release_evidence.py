"""Validate and replay release traceability evidence from local JSON files."""
import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from functools import lru_cache
from pathlib import Path

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"
DESCRIPTOR_ID = "urn:devops-project:release-descriptor:v1"
SINGLE_EVENTS = ("ci_run", "cd_run", "registry_observation", "recorder_result")
INDEX_MEDIA_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]+)?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])"
)


class EvidenceError(ValueError):
    """The supplied data cannot be used as a replay input."""


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def reject_non_json_number(value):
    raise EvidenceError(f"Non-JSON number: {value}")


def read_json(path):
    with Path(path).open(encoding="utf-8") as source:
        return json.load(
            source, object_pairs_hook=unique_object,
            parse_constant=reject_non_json_number,
        )


def has_timestamp(value):
    if not isinstance(value, str) or TIMESTAMP.fullmatch(value) is None:
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


@lru_cache(maxsize=1)
def validators():
    from jsonschema import Draft202012Validator, FormatChecker
    from referencing import Registry, Resource

    descriptor = read_json(SCHEMAS / "release-descriptor.v1.schema.json")
    event = read_json(SCHEMAS / "release-event.v1.schema.json")
    registry = Registry().with_resource(DESCRIPTOR_ID, Resource.from_contents(descriptor))
    formats = FormatChecker()

    @formats.checks("date-time")
    def check_timestamp(value):
        return not isinstance(value, str) or has_timestamp(value)

    schemas = {
        "descriptor": descriptor,
        "event": event,
        "origin": {"$ref": f"{DESCRIPTOR_ID}#/$defs/evidence"},
    }
    for schema in schemas.values():
        Draft202012Validator.check_schema(schema)
    return {
        name: Draft202012Validator(schema, registry=registry, format_checker=formats)
        for name, schema in schemas.items()
    }


def validate(kind, data, context=None):
    if kind == "history":
        validate_history(data)
        return
    errors = list(validators()[kind].iter_errors(data))
    if not errors:
        return
    error = min(errors, key=lambda item: (item.json_path, item.validator))
    field = str(error.validator)
    if field == "required":
        missing = sorted(set(error.validator_value) - error.instance.keys())
        field += f": {', '.join(missing)}"
    raise EvidenceError(f"{context or kind} {error.json_path}: {field}")


def validate_history(history):
    if (
        not isinstance(history, dict)
        or type(history.get("schema_version")) is not int
        or history["schema_version"] != 1
        or not isinstance(history.get("releases"), list)
        or any(not isinstance(row, dict) for row in history["releases"])
    ):
        raise EvidenceError("Expected release-history schema_version=1 with a list of records")


def require_unique(values, label):
    duplicates = sorted(key for key, count in Counter(values).items() if count > 1)
    if duplicates:
        raise EvidenceError(f"Duplicate {label}: {', '.join(map(str, duplicates))}")


def target_key(data):
    return data["environment"], data["namespace"]


def prepare(bundle, history):
    if not isinstance(bundle, dict) or bundle.keys() != {"descriptor", "events", "history_evidence"}:
        raise EvidenceError("Replay input requires descriptor, events and history_evidence")
    descriptor = bundle["descriptor"]
    validate("descriptor", descriptor)
    validate("origin", bundle["history_evidence"], "history_evidence")
    validate_history(history)
    events = bundle["events"]
    if not isinstance(events, list):
        raise EvidenceError("Replay events must be a list")
    for position, event in enumerate(events):
        validate("event", event, f"events[{position}]")
    events = sorted(events, key=lambda item: item["event_id"])
    require_unique((event["event_id"] for event in events), "event ID")

    targets = descriptor["targets"]
    require_unique(map(target_key, targets), "descriptor target")
    require_unique((target["release_id"] for target in targets), "descriptor release ID")
    singleton = {}
    rollouts = {}
    for event in events:
        kind, data = event["event_type"], event["data"]
        slots, key = (rollouts, target_key(data)) if kind == "rollout_observation" else (singleton, kind)
        if key in slots:
            raise EvidenceError(f"Duplicate release event for {kind}: {key}")
        slots[key] = data
    missing = sorted(set(SINGLE_EVENTS) - singleton.keys())
    if missing:
        raise EvidenceError(f"Missing required events: {', '.join(missing)}")
    if rollouts.keys() != set(map(target_key, targets)):
        raise EvidenceError("Rollout environment/namespace must match descriptor targets")
    return events, singleton, rollouts


def check_artifact(expected, observed, require):
    for field in ("repository", "tag", "digest", "media_type", "platform_manifest"):
        require(
            observed.get(field) == expected.get(field),
            "REGISTRY_MISMATCH", f"Registry {field} differs from the descriptor",
        )
    digest = observed["digest"]
    platform = observed.get("platform_manifest")
    is_index = observed["media_type"] in INDEX_MEDIA_TYPES
    if is_index and platform is None:
        require(False, "PLATFORM_PROVENANCE_REQUIRED", "Registry index needs a selected platform manifest")
        return None
    if platform is None:
        return digest
    source_ok = (
        platform["source"] == "image_index_entry" and platform["digest"] != digest
        if is_index else
        platform["source"] == "image_config" and platform["digest"] == digest
    )
    require(source_ok, "PLATFORM_PROVENANCE_MISMATCH", "Platform evidence disagrees with the registry descriptor")
    return platform["digest"]


def check_rollout(target, rollout, expected_images, pod_image_id, require):
    label = f"{target['environment']}/{target['namespace']}"
    require(rollout["release_id"] == target["release_id"], "RELEASE_ID_MISMATCH", label)
    require(rollout["image"] in expected_images, "ROLLOUT_IMAGE_MISMATCH", label)
    desired = rollout["desired"]
    require(
        rollout["generation"] == rollout["observed_generation"]
        and all(rollout[field] == desired for field in ("ready", "updated", "available")),
        "ROLLOUT_NOT_CONVERGED", label,
    )
    pods = rollout["pods"]
    uids = {pod["uid"] for pod in pods}
    require(
        len(pods) == len(uids) == desired and all(pod["ready"] for pod in pods),
        "POD_COUNT_OR_READINESS_MISMATCH", label,
    )
    for pod in sorted(pods, key=lambda item: item["uid"]):
        image_id = pod["image_id"].removeprefix("docker-pullable://")
        require(
            pod_image_id is not None and image_id == pod_image_id,
            "POD_DIGEST_MISMATCH", f"{label} Pod {pod['uid']}",
        )
    if "endpoint_pod_uids" in rollout:
        require(set(rollout["endpoint_pod_uids"]) == uids, "ENDPOINT_UID_MISMATCH", label)


def check_history(descriptor, recorder, history, expected_images, require):
    release_id = recorder["release_id"]
    records = [row for row in history["releases"] if row.get("release_id") == release_id]
    require(len(records) == 1, "HISTORY_RECORD_COUNT", f"Expected one record for {release_id}")
    if len(records) != 1:
        return
    record = records[0]
    comparisons = {
        "version": str(record.get("version")) == descriptor["version"],
        "commit": record.get("commit") == descriptor["source"]["commit"],
        "image": record.get("image") in expected_images,
        "environment": record.get("environment") == recorder["environment"],
        "status": record.get("status") == "success",
        "cd_build": type(record.get("cd_build")) is int and record["cd_build"] == recorder["cd_build"],
        "deployed_at": has_timestamp(record.get("deployed_at")),
    }
    for field, matched in comparisons.items():
        require(matched, "HISTORY_FIELD_MISMATCH", f"Release-history {field} is missing or inconsistent")


def canonical_digest(data):
    encoded = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def replay(bundle, history):
    """Check a declared release against supplied observations without making external calls."""
    events, singleton, rollouts = prepare(bundle, history)
    descriptor = bundle["descriptor"]
    ci = singleton["ci_run"]
    cd = singleton["cd_run"]
    recorder = singleton["recorder_result"]
    issues = []

    def require(condition, code, detail):
        if not condition:
            issues.append({"code": code, "detail": detail})

    for name, run in (("ci", ci), ("cd", cd)):
        run_identity = {field: run[field] for field in ("job", "build")}
        require(run_identity == descriptor[name], "RUN_MISMATCH", name)
        require(run["commit"] == descriptor["source"]["commit"], "COMMIT_MISMATCH", name)
    require(cd["upstream"] == descriptor["ci"], "UPSTREAM_MISMATCH", "CD upstream is not the declared CI run")
    require(cd["image_tag"] == descriptor["artifact"]["tag"], "TAG_MISMATCH", "CD image tag differs")

    statuses = {
        "ci_build": ci["status"],
        "cd_jenkins_build": cd["jenkins_status"],
        "release_operation": cd["release_status"],
        "recorder_stage": recorder["stage_status"],
        "evidence_recording": recorder["recording_status"],
    }
    for name, status in statuses.items():
        require(status == "SUCCESS", "STATUS_NOT_SUCCESS", f"{name}={status}")

    artifact = descriptor["artifact"]
    digest = check_artifact(artifact, singleton["registry_observation"], require)
    repository = artifact["repository"]
    pod_image_id = f"{repository}@{digest}" if digest is not None else None
    expected_images = [f"{repository}:{artifact['tag']}", f"{repository}@{artifact['digest']}"]
    if pod_image_id is not None:
        expected_images.append(pod_image_id)
    targets = {target_key(target): target for target in descriptor["targets"]}
    for key in sorted(targets):
        check_rollout(targets[key], rollouts[key], expected_images, pod_image_id, require)

    target = targets.get(target_key(recorder))
    require(target is not None, "RECORDER_TARGET_MISMATCH", "Recorder environment/namespace is not a declared target")
    if target is not None:
        require(recorder["release_id"] == target["release_id"], "RELEASE_ID_MISMATCH", "Recorder release ID differs")
    require(recorder["cd_build"] == descriptor["cd"]["build"], "RECORDER_BUILD_MISMATCH", "Recorder CD build differs")
    check_history(descriptor, recorder, history, expected_images, require)

    return {
        "result": "FAIL" if issues else "PASS",
        "scope": "local_replay",
        "input_digest": canonical_digest({**bundle, "events": events, "history": history}),
        "ci": descriptor["ci"],
        "cd": descriptor["cd"],
        "commit": descriptor["source"]["commit"],
        "version": descriptor["version"],
        "declared_registry_digest": artifact["digest"],
        "expected_pod_image_id": pod_image_id,
        "targets": [targets[key] for key in sorted(targets)],
        "statuses": statuses,
        "evidence": [{"event_id": event["event_id"], **event["evidence"]} for event in events],
        "history_evidence": bundle["history_evidence"],
        "issues": issues,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validation = commands.add_parser("validate", help="check a single local document")
    validation.add_argument("kind", choices=("descriptor", "event", "history"))
    validation.add_argument("path", type=Path)
    verification = commands.add_parser("replay", help="join a release bundle and schema 1 history")
    verification.add_argument("bundle", type=Path)
    verification.add_argument("history", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            validate(args.kind, read_json(args.path))
            result = {"result": "PASS", "scope": "local_validation", "kind": args.kind}
        else:
            result = replay(read_json(args.bundle), read_json(args.history))
    except (ValueError, OSError) as error:
        result = {
            "result": "FAIL", "scope": "local_" + ("validation" if args.command == "validate" else "replay"),
            "issues": [{"code": "INVALID_INPUT", "detail": str(error)}],
        }
    print(json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True))
    return 0 if result["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
