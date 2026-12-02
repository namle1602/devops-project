import hashlib
import hmac
import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools.final import approval, foundation_lab as lab, release_evidence as evidence
from tools.final.webhook_consumer import MockSink, consume_once
from tools.final.webhook_queue import WebhookConfig, WebhookQueue
from tools.final.webhook_receiver import receive


ROOT = Path(__file__).resolve().parents[2]
RAW = (ROOT / "tests/final/fixtures/f3-push.json").read_bytes()
SECRET = b"foundation-synthetic-test-key"
SIGNATURE = "sha256=" + hmac.new(SECRET, RAW, hashlib.sha256).hexdigest()
DELIVERY = "12345678-000a-4000-8000-000000000001"
ACTOR = "f2-lab-approver"
POLICY = evidence.read_json(ROOT / "lab/jenkins/approval-policy.example.json")
CI = {"job": "lab/f3-webhook-sink", "build": 7}
CD = {"job": "lab/foundation-integration", "build": 12}


@pytest.fixture
def queued(tmp_path):
    config = WebhookConfig.load(ROOT / "lab/webhook/config.example.yaml")
    queue = WebhookQueue(tmp_path / "webhook.sqlite")

    def enqueue():
        return receive(queue, config, SECRET, RAW, signature=SIGNATURE,
                       event_type="push", delivery=DELIVERY)

    return queue, config, enqueue


@pytest.fixture
def integrated(queued, tmp_path):
    queue, config, enqueue = queued
    reply = enqueue()
    assert reply["result"] == "ENQUEUED"
    # Receiver ACK is only a delivery receipt. Taking the queue through the consumer
    # still gives no claim about tests, registry content, or a release.
    assert set(reply) == {"result", "delivery_id", "key"}
    sink = Mock(wraps=MockSink(tmp_path / "ci.sqlite"))
    result = consume_once(WebhookQueue(queue.path), config, sink)
    assert result["state"] == "DISPATCHED"
    receipt = result["receipt"]
    assert set(receipt) == {"key", "delivery_id", "commit", "job", "mock_build"}
    assert receipt["job"] == CI["job"]
    assert receipt["commit"] == json.loads(RAW)["after"]
    assert reply["key"] == receipt["key"]
    push = lab.correlated_push(receipt["delivery_id"], receipt["commit"], receipt["key"])
    context, ci_events = lab.prepare(push, CI, CD)
    return context, ci_events, receipt, sink


def test_combined_success_duplicate_and_run_bound_approval(integrated, queued, tmp_path):
    context, ci_events, webhook, ci_sink = integrated
    queue, config, enqueue = queued
    assert enqueue()["result"] == "DUPLICATE_DELIVERY"
    assert consume_once(WebhookQueue(queue.path), config, ci_sink)["state"] == "IDLE"
    ci_sink.assert_called_once()

    store = approval.ApprovalStore(tmp_path / "promotion.sqlite")
    gate = approval.ApprovalGate(store)
    opened = gate.open(context, CD, POLICY)
    binding = opened["binding"]
    assert binding["source_commit"] == webhook["commit"]
    assert binding["jenkins_run"] == CD
    assert binding["descriptor_digest"] == evidence.canonical_digest(context["descriptor"])
    sink = Mock(wraps=approval.mock_sink(tmp_path / "writes.jsonl"))

    receipt = gate.finish(context, CD, POLICY, ACTOR, "approve", sink)
    assert receipt["state"] == "DISPATCHED"
    assert receipt["binding"] == binding
    restarted = approval.ApprovalGate(approval.ApprovalStore(store.path))
    assert restarted.finish(context, CD, POLICY, ACTOR, "approve", sink)["reason"] == "REPLAY"
    sink.assert_called_once()
    assert len((tmp_path / "writes.jsonl").read_text().splitlines()) == 1

    bundle, history = lab.finalize(context, ci_events, receipt)
    report = evidence.replay(bundle, history)
    assert report["result"] == "PASS"
    assert report["ci"] == CI and report["cd"] == CD
    assert report["commit"] == webhook["commit"] == history["releases"][0]["commit"]
    assert report["declared_registry_digest"] == binding["image_digest"]
    assert history["releases"][0]["release_id"] == binding["target"]["release_id"]


@pytest.mark.parametrize(("mode", "expected"), [
    ("wrong-smoke-sha", "STAGING_EVIDENCE_INVALID"), ("reject", "REJECTED"),
    ("unauthorized", "UNAUTHORIZED_ACTOR"), ("timeout", "TIMEOUT"),
    ("drift", "TARGET_STATE_DRIFT"),
])
def test_combined_invalid_evidence_and_approval_prevent_sink(integrated, tmp_path, mode, expected):
    context, ci_events, _, _ = integrated
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    gate = approval.ApprovalGate(approval.ApprovalStore(tmp_path / "promotion.sqlite"), lambda: now)
    sink = Mock()
    if mode == "wrong-smoke-sha":
        context["staging"]["smoke"]["commit"] = "c" * 40
        receipt = gate.open(context, CD, POLICY)
    else:
        assert gate.open(context, CD, POLICY)["state"] == "PENDING"
        actor, decision = ACTOR, "approve"
        if mode == "reject":
            decision = "reject"
        elif mode == "unauthorized":
            actor = "lab-admin-outside-policy"
        elif mode == "timeout":
            now += timedelta(seconds=POLICY["ttl_seconds"])
            actor, decision = None, "interrupted"
        else:
            context["target_state"]["resource_version"] = "2"
        receipt = gate.finish(context, CD, POLICY, actor, decision, sink)
    assert receipt["state"] == "DENIED" and receipt["reason"] == expected
    sink.assert_not_called()
    with pytest.raises(ValueError, match="Expected a dispatched"):
        lab.finalize(context, ci_events, receipt)


def test_combined_recorder_unstable_is_visible_with_build_success(integrated, tmp_path):
    context, ci_events, _, _ = integrated
    gate = approval.ApprovalGate(approval.ApprovalStore(tmp_path / "promotion.sqlite"))
    assert gate.open(context, CD, POLICY)["state"] == "PENDING"
    receipt = gate.finish(context, CD, POLICY, ACTOR, "approve",
                          approval.mock_sink(tmp_path / "writes.jsonl"))
    bundle, history = lab.finalize(context, ci_events, receipt, recorder_ok=False)
    report = evidence.replay(bundle, history)
    assert report["result"] == "FAIL"
    assert report["statuses"] == {
        "ci_build": "SUCCESS", "cd_jenkins_build": "SUCCESS", "release_operation": "SUCCESS",
        "recorder_stage": "UNSTABLE", "evidence_recording": "FAILURE",
    }
    assert history["releases"] == []
    drift = deepcopy(context)
    drift["descriptor"]["source"]["commit"] = "a" * 40
    with pytest.raises(ValueError, match="differs"):
        lab.finalize(drift, ci_events, receipt)


def test_combined_unknown_webhook_ack_blocks_promotion_path(queued, tmp_path):
    queue, config, enqueue = queued
    enqueue()
    ci_sink = Mock(wraps=MockSink(tmp_path / "ci.sqlite"))

    def lost_ack(claim):
        ci_sink(claim)
        raise TimeoutError

    assert consume_once(queue, config, lost_ack)["state"] == "ACK_UNKNOWN"
    enqueue()
    assert consume_once(WebhookQueue(queue.path), config, ci_sink)["state"] == "IDLE"
    ci_sink.assert_called_once()
    [record] = queue.inspect()["events"]
    assert record["state"] == "ACK_UNKNOWN" and record["receipt"] is None


def test_combined_approval_lost_ack_prevents_repeat_and_finalization(integrated, tmp_path):
    context, ci_events, _, _ = integrated
    store = approval.ApprovalStore(tmp_path / "promotion.sqlite")
    gate = approval.ApprovalGate(store)
    assert gate.open(context, CD, POLICY)["state"] == "PENDING"
    sink = Mock(wraps=approval.mock_sink(tmp_path / "writes.jsonl"))

    def lost_ack(payload):
        sink(payload)
        raise TimeoutError

    receipt = gate.finish(context, CD, POLICY, ACTOR, "approve", lost_ack)
    assert receipt["state"] == "ACK_UNKNOWN"
    reopened = approval.ApprovalGate(approval.ApprovalStore(store.path))
    assert reopened.finish(context, CD, POLICY, ACTOR, "approve", sink)["reason"] == "REPLAY"
    sink.assert_called_once()
    with pytest.raises(ValueError, match="Expected a dispatched"):
        lab.finalize(context, ci_events, receipt)


@pytest.mark.parametrize("scenario", [
    "normal", "recorder-unstable", "replay", "drift", "digest-drift", "release-drift",
])
def test_combined_cli_matches_jenkins_lab_arguments(tmp_path, scenario):
    commit = json.loads(RAW)["after"]
    key = lab.Push(DELIVERY, lab.REPOSITORY, lab.REF, commit).key
    env = {**os.environ, "DELIVERY_ID": DELIVERY, "COMMIT_SHA": commit, "EVENT_KEY": key,
           "LAB_SCENARIO": scenario, "JOB_NAME": CD["job"], "BUILD_NUMBER": str(CD["build"]),
           "F2_INPUT_ACTOR": ACTOR, "F2_INPUT_DECISION": "approve"}

    def cli(module, *args, status=0):
        result = subprocess.run([sys.executable, "-m", "tools.final." + module, *map(str, args)],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
        assert result.returncode == status, result.stdout + result.stderr

    state = tmp_path / "lab"
    env["EVENT_KEY"] = "sha256:" + "0" * 64
    cli("foundation_lab", "prepare", "--state", state, status=1)
    assert not state.exists()
    env["EVENT_KEY"] = key
    cli("foundation_lab", "prepare", "--state", state)
    cli("approval", "open", "--db", state / "approval.sqlite", "--context", state / "context.json")
    drift_reasons = {"drift": "TARGET_STATE_DRIFT", "digest-drift": "DIGEST_DRIFT",
                     "release-drift": "RELEASE_ID_MISMATCH"}
    if scenario in drift_reasons:
        cli("foundation_lab", "drift", "--state", state)
    cli("approval", "finish", "--db", state / "approval.sqlite", "--context", state / "context.json",
        "--sink", state / "mock-sink.jsonl", status=int(scenario in drift_reasons))
    audit = approval.ApprovalStore(state / "approval.sqlite")
    if scenario in drift_reasons:
        assert audit.receipts()[-1]["reason"] == drift_reasons[scenario]
        assert not (state / "mock-sink.jsonl").exists()
        return
    exit_code = 2 if scenario == "recorder-unstable" else 0
    cli("foundation_lab", "finalize", "--state", state, status=exit_code)
    report = evidence.read_json(state / "replay.json")
    assert report["result"] == ("PASS" if exit_code == 0 else "FAIL")
    if scenario == "replay":
        cli("foundation_lab", "check-replay", "--state", state)
        assert audit.receipts()[-1]["reason"] == "REPLAY"
        assert len((state / "mock-sink.jsonl").read_text().splitlines()) == 1
