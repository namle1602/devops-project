"""Manual approval state machine with a local simulation sink."""
import argparse
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tools.final import release_evidence as evidence


class Denied(ValueError):
    def __init__(self, reason, detail):
        super().__init__(detail)
        self.reason = reason


class SinkRejected(Exception):
    """The sink rejected the request before recording a mock write."""


def check(condition, reason, detail):
    if not condition:
        raise Denied(reason, detail)


def require_fields(value, fields, reason):
    check(isinstance(value, dict) and value.keys() == set(fields), reason,
          "Expected fields: " + ", ".join(fields))


def validate_policy(policy):
    require_fields(policy, ("allowed_actors", "ttl_seconds"), "INVALID_POLICY")
    actors = policy["allowed_actors"]
    check(isinstance(actors, list) and bool(actors) and all(
        isinstance(actor, str) and re.fullmatch(r"[A-Za-z0-9_.@-]+", actor)
        for actor in actors
    ), "INVALID_POLICY", "Expected explicit Jenkins user IDs")
    ttl = policy["ttl_seconds"]
    check(type(ttl) is int and 1 <= ttl <= 3600,
          "INVALID_POLICY", "TTL must be 1 to 3600 seconds")


def request_key(run):
    require_fields(run, ("job", "build"), "INVALID_RUN")
    check(isinstance(run["job"], str) and bool(run["job"].strip())
          and type(run["build"]) is int and run["build"] > 0,
          "INVALID_RUN", "Expected a Jenkins job and a positive build number")
    return evidence.canonical_digest(run)


def release_binding(context, run):
    require_fields(context, ("descriptor", "staging", "target_state"), "INVALID_CONTEXT")
    descriptor = context["descriptor"]
    try:
        evidence.validate("descriptor", descriptor)
    except evidence.EvidenceError as error:
        raise Denied("INVALID_DESCRIPTOR", str(error)) from error

    targets = {}
    for target in descriptor["targets"]:
        environment = target["environment"]
        check(environment in ("staging", "production") and environment not in targets,
              "INVALID_TARGET", "Expected one Staging and one Production target")
        targets[environment] = target
    check(len(targets) == 2 and targets["staging"]["namespace"] != targets["production"]["namespace"]
          and targets["staging"]["release_id"] != targets["production"]["release_id"],
          "INVALID_TARGET", "Targets need distinct namespaces and release IDs")

    artifact = descriptor["artifact"]
    digest = evidence.check_artifact(artifact, artifact, check)
    state = context["target_state"]
    require_fields(state, ("environment", "namespace", "uid", "resource_version",
                           "release_id", "image_digest"), "INVALID_TARGET_STATE")
    target = targets["production"]
    check(evidence.target_key(state) == evidence.target_key(target),
          "WRONG_TARGET", "Current observation is outside the Production target")
    check(all(isinstance(state[field], str) and state[field].strip()
              for field in ("uid", "resource_version", "release_id"))
          and isinstance(state["image_digest"], str)
          and re.fullmatch(r"sha256:[0-9a-f]{64}", state["image_digest"]),
          "INVALID_TARGET_STATE", "Missing target identity, revision or digest")
    return {
        "jenkins_run": dict(run), "source_commit": descriptor["source"]["commit"],
        "registry_digest": artifact["digest"], "image_digest": digest,
        "image_repository": artifact["repository"], "target": dict(target),
        "target_state_digest": evidence.canonical_digest(state),
        "descriptor_digest": evidence.canonical_digest(descriptor),
    }


def check_staging(context, run, binding):
    staging = context["staging"]
    require_fields(staging, ("rollout", "smoke"), "STAGING_EVIDENCE_INVALID")
    event, smoke = staging["rollout"], staging["smoke"]
    try:
        evidence.validate("event", event)
    except evidence.EvidenceError as error:
        raise Denied("STAGING_EVIDENCE_INVALID", str(error)) from error

    check(event["event_type"] == "rollout_observation", "STAGING_EVIDENCE_INVALID",
          "Expected an F1 rollout event")
    descriptor = context["descriptor"]
    target = next(item for item in descriptor["targets"] if item["environment"] == "staging")
    data = event["data"]
    check(evidence.target_key(data) == evidence.target_key(target),
          "STAGING_EVIDENCE_INVALID", "Rollout target differs from Staging")
    artifact = descriptor["artifact"]
    repository = artifact["repository"]
    expected_image = f"{repository}@{binding['image_digest']}"
    evidence.check_rollout(
        target, data, {f"{repository}:{artifact['tag']}",
                       f"{repository}@{artifact['digest']}", expected_image},
        expected_image, lambda ok, code, detail: check(ok, "STAGING_EVIDENCE_INVALID", f"{code}: {detail}"),
    )
    expected_smoke = {
        "status": "SUCCESS", "jenkins_run": run, "commit": binding["source_commit"],
        "image_digest": binding["image_digest"], "release_id": target["release_id"],
    }
    check(isinstance(smoke, dict) and smoke.get("status") == "SUCCESS",
          "STAGING_SMOKE_NOT_SUCCESS", "Staging smoke is missing or unsuccessful")
    check(all(smoke.get(key) == value for key, value in expected_smoke.items())
          and isinstance(smoke.get("reference"), str) and bool(smoke["reference"].strip()),
          "STAGING_EVIDENCE_INVALID", "Smoke evidence does not bind this run, commit, digest and release")


def revalidate(context, run, initial):
    current = release_binding(context, run)
    check(evidence.target_key(current["target"]) == evidence.target_key(initial["target"]),
          "WRONG_TARGET", "Target changed")
    check(current["target"]["release_id"] == initial["target"]["release_id"],
          "RELEASE_ID_MISMATCH", "Production release ID changed")
    for field, reason in (
        ("source_commit", "GIT_SHA_MISMATCH"),
        ("registry_digest", "DIGEST_DRIFT"),
        ("image_digest", "DIGEST_DRIFT"),
        ("target_state_digest", "TARGET_STATE_DRIFT"),
        ("descriptor_digest", "DESCRIPTOR_DRIFT"),
    ):
        check(current[field] == initial[field], reason, f"{field} changed after request creation")
    check_staging(context, run, current)
    check(evidence.canonical_digest(context["staging"]) == initial["staging_digest"],
          "STAGING_EVIDENCE_DRIFT", "Staging evidence changed after request creation")


class ApprovalStore:
    """SQLite persists decisions and one-shot claims across local processes."""

    def __init__(self, path):
        self.path = path
        with self.transaction() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, "
                "binding TEXT NOT NULL, expires_at TEXT NOT NULL, state TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS audit (sequence INTEGER PRIMARY KEY, receipt TEXT NOT NULL)"
            )

    @contextmanager
    def transaction(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
        finally:
            connection.close()

    def receipts(self):
        with self.transaction() as connection:
            return [
                json.loads(row["receipt"])
                for row in connection.execute("SELECT receipt FROM audit ORDER BY sequence")
            ]


class ApprovalGate:
    def __init__(self, store, clock=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def audit(self, connection, request_id, state, reason, **fields):
        receipt = {"request_id": request_id, "state": state, "reason": reason,
                   "at": self.clock().isoformat(), **fields}
        connection.execute("INSERT INTO audit(receipt) VALUES (?)", (json.dumps(receipt),))
        return receipt

    def open(self, context, run, policy):
        request_id = request_key(run)
        with self.store.transaction() as connection:
            if connection.execute("SELECT 1 FROM requests WHERE id = ?", (request_id,)).fetchone():
                return self.audit(connection, request_id, "DENIED", "DUPLICATE_REQUEST")
            try:
                validate_policy(policy)
                binding = release_binding(context, run)
                check_staging(context, run, binding)
            except Denied as error:
                return self.audit(connection, request_id, "DENIED", error.reason, detail=str(error))

            binding["staging_digest"] = evidence.canonical_digest(context["staging"])
            expires = (self.clock() + timedelta(seconds=policy["ttl_seconds"])).isoformat()
            connection.execute("INSERT INTO requests VALUES (?, ?, ?, 'PENDING')",
                               (request_id, json.dumps(binding), expires))
            return self.audit(connection, request_id, "PENDING", "AWAITING_INPUT",
                              expires_at=expires, binding=binding)

    def _claim(self, connection, request_id, context, run, policy, actor, decision):
        row = connection.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        fields = {"actor": actor, "decision": decision, "sink_attempted": False}
        if row is None:
            return self.audit(connection, request_id, "DENIED", "NO_REQUEST", **fields)
        if row["state"] != "PENDING":
            return self.audit(connection, request_id, "DENIED", "REPLAY",
                              prior_state=row["state"], **fields)

        binding = json.loads(row["binding"])
        fields.update(binding=binding, expires_at=row["expires_at"])
        expires = datetime.fromisoformat(row["expires_at"])
        try:
            if decision == "interrupted":
                reason = "TIMEOUT" if self.clock() >= expires else "INTERRUPTED"
                raise Denied(reason, "Input was interrupted")
            check(decision in ("approve", "reject"), "INVALID_DECISION", "Unknown decision")
            check(self.clock() < expires, "EXPIRED", "Approval window closed")
            validate_policy(policy)
            check(actor in policy["allowed_actors"], "UNAUTHORIZED_ACTOR", "Actor is outside policy")
            check(decision == "approve", "REJECTED", "Operator rejected this request")
            revalidate(context, run, binding)
            check(self.clock() < expires, "EXPIRED", "Approval expired during final validation")
        except Denied as error:
            connection.execute("UPDATE requests SET state = 'DENIED' WHERE id = ?", (request_id,))
            return self.audit(connection, request_id, "DENIED", error.reason, detail=str(error), **fields)

        connection.execute("UPDATE requests SET state = 'CLAIMED' WHERE id = ?", (request_id,))
        return self.audit(connection, request_id, "CLAIMED", "APPROVAL_VALIDATED", **fields)

    def finish(self, context, run, policy, actor, decision, sink):
        request_id = request_key(run)
        with self.store.transaction() as connection:
            claim = self._claim(connection, request_id, context, run, policy, actor, decision)
        if claim["state"] != "CLAIMED":
            return claim

        # The claim is committed before calling the sink. Claimed requests are never retried.
        attempted = self.clock() < datetime.fromisoformat(claim["expires_at"])
        state, reason = "DENIED", "EXPIRED"
        if attempted:
            try:
                ack = sink({"request_id": request_id, "binding": claim["binding"], "actor": actor})
                state = "DISPATCHED" if ack == {"request_id": request_id, "result": "SIMULATED"} else "ACK_UNKNOWN"
            except SinkRejected:
                state = "SINK_REJECTED"
            except Exception:
                state = "ACK_UNKNOWN"
            reason = state
        with self.store.transaction() as connection:
            connection.execute("UPDATE requests SET state = ? WHERE id = ?", (state, request_id))
            return self.audit(connection, request_id, state, reason, actor=actor, decision=decision,
                              binding=claim["binding"], expires_at=claim["expires_at"], sink_attempted=attempted)



def mock_sink(path):
    """Append a simulation receipt to a local file."""
    def write(payload):
        with Path(path).open("a", encoding="utf-8") as output:
            output.write(json.dumps({"operation": "SIMULATED_WRITE", **payload}) + "\n")
        return {"request_id": payload["request_id"], "result": "SIMULATED"}
    return write


def demo_context(run):
    """Build synthetic approval inputs from the existing F1 fixture."""
    root = Path(__file__).resolve().parents[2]
    bundle = evidence.read_json(root / "tests/final/fixtures/v36-release.json")
    descriptor = bundle["descriptor"]
    rollout = next(event for event in bundle["events"]
                   if event["event_type"] == "rollout_observation"
                   and event["data"]["environment"] == "staging")
    rollout["evidence"] = {"reference": "f2-lab-staging", "source": "F1 fixture",
                           "kind": "local_fixture", "scope": "synthetic_fixture"}
    production = next(target for target in descriptor["targets"] if target["environment"] == "production")
    return {
        "descriptor": descriptor,
        "staging": {"rollout": rollout, "smoke": {
            "status": "SUCCESS", "jenkins_run": run, "commit": descriptor["source"]["commit"],
            "image_digest": descriptor["artifact"]["digest"], "release_id": rollout["data"]["release_id"],
            "reference": "f2-synthetic-smoke",
        }},
        "target_state": {**production, "release_id": "f2-lab-prior-release", "uid": "f2-lab-target",
                         "resource_version": "1", "image_digest": "sha256:" + "0" * 64},
    }


def main(argv=None):
    build = os.environ.get("BUILD_NUMBER", "")
    directory = Path("logs/f2-state") / build if re.fullmatch(r"[1-9][0-9]*", build) else Path("logs/f2-state")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("fixture", "submitters", "open", "finish", "audit"))
    parser.add_argument("--db", type=Path, default=directory / "approval.sqlite")
    parser.add_argument("--policy", type=Path, default=Path("lab/jenkins/approval-policy.example.json"))
    parser.add_argument("--context", type=Path, default=directory / "context.json")
    parser.add_argument("--sink", type=Path, default=directory / "mock-sink.jsonl")
    args = parser.parse_args(argv)

    try:
        if args.command == "submitters":
            policy = evidence.read_json(args.policy)
            validate_policy(policy)
            print(",".join(policy["allowed_actors"]))
            return 0
        if args.command == "audit":
            print(json.dumps(ApprovalStore(args.db).receipts(), sort_keys=True, indent=2))
            return 0
        run = {"job": os.environ.get("JOB_NAME"), "build": int(build or "0")}
        request_key(run)
        if args.command == "fixture":
            args.context.parent.mkdir(parents=True, exist_ok=True)
            with args.context.open("x", encoding="utf-8") as output:
                json.dump(demo_context(run), output, indent=2)
            return 0
        gate = ApprovalGate(ApprovalStore(args.db))
        inputs = []
        for path in (args.context, args.policy):
            try:
                inputs.append(evidence.read_json(path))
            except (OSError, ValueError):
                inputs.append(None)
        context, policy = inputs
        if args.command == "open":
            receipt = gate.open(context, run, policy)
        else:
            receipt = gate.finish(context, run, policy, os.environ.get("F2_INPUT_ACTOR"),
                                  os.environ.get("F2_INPUT_DECISION"), mock_sink(args.sink))
        print(json.dumps(receipt, sort_keys=True, indent=2))
        return 0 if receipt["state"] in {"PENDING", "DISPATCHED"} else 1
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"F2 input or audit error: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
