import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from tools.final.approval import ApprovalGate, ApprovalStore, SinkRejected, demo_context, mock_sink


RUN = {"job": "lab/f2-approval", "build": 7}
ACTOR = "f2-lab-approver"
POLICY = {"allowed_actors": [ACTOR], "ttl_seconds": 300}
ROOT = Path(__file__).resolve().parents[2]


class Clock:
    now = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def setup(tmp_path):
    store = ApprovalStore(tmp_path / "state.sqlite")
    clock = Clock()
    gate = ApprovalGate(store, clock)
    context = demo_context(RUN)
    return gate, context, clock


def open_request(gate, context):
    receipt = gate.open(context, RUN, POLICY)
    assert receipt["state"] == "PENDING"
    return receipt


def assert_denied(receipt, sink, reason):
    assert receipt["state"] == "DENIED"
    assert receipt["reason"] == reason
    assert receipt.get("sink_attempted", False) is False
    sink.assert_not_called()


def test_approval_binds_evidence_and_writes_one_mock_receipt(setup, tmp_path):
    gate, context, clock = setup
    request = open_request(gate, context)
    path = tmp_path / "mock.jsonl"
    sink = Mock(side_effect=mock_sink(path))

    clock.advance(1)
    receipt = gate.finish(context, RUN, POLICY, ACTOR, "approve", sink)

    assert receipt["state"] == "DISPATCHED"
    assert receipt["request_id"] == request["request_id"]
    assert receipt["actor"] == ACTOR
    assert receipt["decision"] == "approve"
    assert receipt["sink_attempted"] is True
    assert receipt["expires_at"] == "2026-12-02T01:05:00+00:00"
    assert receipt["at"] == "2026-12-02T01:00:01+00:00"
    binding = receipt["binding"]
    assert binding == request["binding"]
    assert binding["source_commit"] == context["descriptor"]["source"]["commit"]
    assert binding["image_digest"] == context["descriptor"]["artifact"]["digest"]
    assert binding["target"] == context["descriptor"]["targets"][1]
    assert binding["jenkins_run"] == RUN
    assert binding["staging_digest"].startswith("sha256:")
    sink.assert_called_once()
    writes = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert writes == [{"operation": "SIMULATED_WRITE", **sink.call_args.args[0]}]
    receipts = gate.store.receipts()
    assert [item["state"] for item in receipts] == ["PENDING", "CLAIMED", "DISPATCHED"]
    assert receipts[-1] == receipt


@pytest.mark.parametrize(("actor", "decision", "seconds", "reason"), [
    (ACTOR, "reject", 0, "REJECTED"),
    (None, "interrupted", 300, "TIMEOUT"),
    (None, "interrupted", 1, "INTERRUPTED"),
    ("jenkins-admin", "approve", 0, "UNAUTHORIZED_ACTOR"),
    (None, "approve", 0, "UNAUTHORIZED_ACTOR"),
    (ACTOR, "approve", 300, "EXPIRED"),
    (ACTOR, "proceed-anyway", 0, "INVALID_DECISION"),
])
def test_denied_decisions_do_not_call_mock_sink(setup, actor, decision, seconds, reason):
    gate, context, clock = setup
    open_request(gate, context)
    clock.advance(seconds)
    sink = Mock()

    receipt = gate.finish(context, RUN, POLICY, actor, decision, sink)

    assert_denied(receipt, sink, reason)
    assert gate.store.receipts()[-1] == receipt


def test_policy_is_checked_again_after_open(setup):
    gate, context, _ = setup
    open_request(gate, context)
    sink = Mock()
    changed = {**POLICY, "allowed_actors": ["another-user"]}
    assert_denied(gate.finish(context, RUN, changed, ACTOR, "approve", sink),
                  sink, "UNAUTHORIZED_ACTOR")


@pytest.mark.parametrize(("path", "value", "reason"), [
    (("descriptor", "artifact", "digest"), "sha256:" + "a" * 64, "DIGEST_DRIFT"),
    (("descriptor", "source", "commit"), "f" * 40, "GIT_SHA_MISMATCH"),
    (("descriptor", "targets", 1, "release_id"), "a-different-release", "RELEASE_ID_MISMATCH"),
    (("target_state", "namespace"), "another-namespace", "WRONG_TARGET"),
    (("target_state", "resource_version"), "2", "TARGET_STATE_DRIFT"),
    (("staging", "smoke", "status"), "FAILURE", "STAGING_SMOKE_NOT_SUCCESS"),
    (("staging", "smoke", "reference"), "another-evidence-record", "STAGING_EVIDENCE_DRIFT"),
])
def test_drift_rechecked_before_dispatch(setup, path, value, reason):
    gate, context, _ = setup
    open_request(gate, context)
    changed = deepcopy(context)
    container = changed
    for part in path[:-1]:
        container = container[part]
    container[path[-1]] = value
    sink = Mock()
    assert_denied(gate.finish(changed, RUN, POLICY, ACTOR, "approve", sink), sink, reason)


@pytest.mark.parametrize(("mode", "reason"), [
    ("missing-smoke", "STAGING_EVIDENCE_INVALID"),
    ("failed-smoke", "STAGING_SMOKE_NOT_SUCCESS"),
    ("rollout-not-ready", "STAGING_EVIDENCE_INVALID"),
    ("previous-smoke-run", "STAGING_EVIDENCE_INVALID"),
    ("invalid-descriptor", "INVALID_DESCRIPTOR"),
])
def test_bad_evidence_cannot_create_request(setup, mode, reason):
    gate, context, _ = setup
    if mode == "missing-smoke":
        del context["staging"]["smoke"]
    elif mode == "failed-smoke":
        context["staging"]["smoke"]["status"] = "FAILURE"
    elif mode == "rollout-not-ready":
        context["staging"]["rollout"]["data"]["ready"] = 0
    elif mode == "previous-smoke-run":
        context["staging"]["smoke"]["jenkins_run"] = {**RUN, "build": 6}
    else:
        del context["descriptor"]["source"]["commit"]
    sink = Mock()
    assert_denied(gate.open(context, RUN, POLICY), sink, reason)
    assert_denied(gate.finish(context, RUN, POLICY, ACTOR, "approve", sink), sink, "NO_REQUEST")


def test_approval_is_bound_to_jenkins_run(setup):
    gate, context, _ = setup
    open_request(gate, context)
    sink = Mock()
    different = {**RUN, "build": RUN["build"] + 1}
    assert_denied(gate.finish(context, different, POLICY, ACTOR, "approve", sink),
                  sink, "NO_REQUEST")


def test_persistent_replay_rejected_even_if_context_changes(setup, tmp_path):
    gate, context, clock = setup
    open_request(gate, context)
    path = tmp_path / "sink.jsonl"
    sink = Mock(side_effect=mock_sink(path))
    assert gate.finish(context, RUN, POLICY, ACTOR, "approve", sink)["state"] == "DISPATCHED"

    restarted = ApprovalGate(ApprovalStore(gate.store.path), clock)
    changed = deepcopy(context)
    changed["descriptor"]["targets"][1]["release_id"] = "other-release"
    assert restarted.open(changed, RUN, POLICY)["reason"] == "DUPLICATE_REQUEST"
    replay_sink = Mock()
    assert_denied(restarted.finish(changed, RUN, POLICY, ACTOR, "approve", replay_sink),
                  replay_sink, "REPLAY")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_concurrent_decision_has_one_durable_claim(setup, tmp_path):
    gate, context, clock = setup
    open_request(gate, context)
    entered, resume = Event(), Event()
    path = tmp_path / "sink.jsonl"

    def delayed_sink(payload):
        entered.set()
        assert resume.wait(5)
        return mock_sink(path)(payload)

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(gate.finish, context, RUN, POLICY, ACTOR, "approve", delayed_sink)
        try:
            assert entered.wait(5)
            restarted = ApprovalGate(ApprovalStore(gate.store.path), clock)
            replay_sink = Mock()
            assert_denied(restarted.finish(context, RUN, POLICY, ACTOR, "approve", replay_sink),
                          replay_sink, "REPLAY")
        finally:
            resume.set()
        assert pending.result()["state"] == "DISPATCHED"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize(("failure", "state"), [("reject", "SINK_REJECTED"), ("bad-ack", "ACK_UNKNOWN")])
def test_sink_error_blocks_automatic_retry(setup, tmp_path, failure, state):
    gate, context, _ = setup
    open_request(gate, context)
    path = tmp_path / "sink.jsonl"
    sink = Mock(side_effect=SinkRejected) if failure == "reject" else Mock(return_value=None)

    receipt = gate.finish(context, RUN, POLICY, ACTOR, "approve", sink)

    assert receipt["state"] == state
    assert receipt["sink_attempted"] is True
    sink.assert_called_once()
    assert not path.exists()
    retry = Mock()
    assert_denied(gate.finish(context, RUN, POLICY, ACTOR, "approve", retry), retry, "REPLAY")


def test_lost_ack_after_simulated_write_is_not_retried(setup, tmp_path):
    gate, context, _ = setup
    open_request(gate, context)
    path = tmp_path / "sink.jsonl"

    def lost_ack(payload):
        mock_sink(path)(payload)
        raise OSError("response lost")

    assert gate.finish(context, RUN, POLICY, ACTOR, "approve", lost_ack)["state"] == "ACK_UNKNOWN"
    retry = Mock()
    assert_denied(gate.finish(context, RUN, POLICY, ACTOR, "approve", retry), retry, "REPLAY")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_cli_cross_process_approval(tmp_path):
    args = ["--db", str(tmp_path / "approval.sqlite"), "--context", str(tmp_path / "context.json"),
            "--sink", str(tmp_path / "mock.jsonl")]
    environment = {**os.environ, "JOB_NAME": RUN["job"], "BUILD_NUMBER": str(RUN["build"]),
                   "F2_INPUT_ACTOR": ACTOR, "F2_INPUT_DECISION": "approve"}

    def run(command):
        return subprocess.run([sys.executable, "-m", "tools.final.approval", command, *args],
                              cwd=ROOT, env=environment, capture_output=True, text=True, check=False)

    assert run("fixture").returncode == 0
    opened = run("open")
    assert opened.returncode == 0, opened.stderr
    dispatched = run("finish")
    assert dispatched.returncode == 0, dispatched.stderr
    assert json.loads(dispatched.stdout)["state"] == "DISPATCHED"
    replay = run("finish")
    assert replay.returncode == 1
    assert json.loads(replay.stdout)["reason"] == "REPLAY"
    assert len((tmp_path / "mock.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    assert json.loads(run("audit").stdout)[-1]["reason"] == "REPLAY"
