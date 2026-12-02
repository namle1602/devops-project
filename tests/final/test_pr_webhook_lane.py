import hashlib
import hmac
import http.client
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock
from uuid import UUID

import pytest

from tools.final.webhook_consumer import BeforeDispatchUnavailable, MockSink, consume_once
from tools.final.webhook_lab import sample_parameters, write_pr_receipt
from tools.final.webhook_queue import PR_LAB_JOB, WebhookConfig, WebhookQueue
from tools.final.webhook_receiver import ROUTE, Rejected, make_handler, receive


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
SECRET = b"synthetic-pr-lane-test-key"
DELIVERY = str(UUID(int=1))
SECOND = str(UUID(int=2))


def sign(raw):
    return "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()


@pytest.fixture
def setup(tmp_path):
    config = WebhookConfig.load(ROOT / "lab/webhook/i1.example.yaml")
    raw = (FIXTURES / "i1-pull-request.json").read_bytes()
    return WebhookQueue(tmp_path / "queue.sqlite"), config, json.loads(raw)


def submit(setup, *, event="pull_request", delivery=DELIVERY, signature=None, data=None):
    queue, config, original = setup
    raw = json.dumps(original if data is None else data).encode()
    return receive(queue, config, SECRET, raw, signature=sign(raw) if signature is None else signature,
                   event_type=event, delivery=delivery)


@pytest.mark.parametrize("action", ["opened", "reopened", "synchronize", "ready_for_review", "edited"])
def test_eligible_pr_actions_dispatch_to_receipt_only(setup, tmp_path, action):
    queue, config, payload = setup
    payload["action"] = action
    if action == "edited":
        payload["changes"] = {"base": {"ref": {"from": "other-base"}}}
    reply = submit(setup)
    assert reply["result"] == "ENQUEUED"
    restarted = WebhookQueue(queue.path)
    sink = Mock(wraps=MockSink(tmp_path / "sink.sqlite"))
    result = consume_once(restarted, config, sink)
    assert result["state"] == "DISPATCHED"
    assert result["job"] == result["receipt"]["job"] == PR_LAB_JOB
    assert result["receipt"]["commit"] == payload["pull_request"]["head"]["sha"]
    assert result["receipt"]["pull_request"] == {
        "number": 999, "action": action, "base_sha": "b" * 40,
        "repository": config.repository, "base_ref": config.ref,
    }
    assert result["receipt"]["key"] == reply["key"]
    sink.assert_called_once()


@pytest.mark.parametrize(("path", "value", "error"), [
    ("repository.full_name", "other/repo", "REPOSITORY_NOT_ALLOWED"),
    ("pull_request.base.repo.full_name", "other/repo", "PR_REPOSITORY_NOT_ALLOWED"),
    ("pull_request.head.repo", None, "PR_REPOSITORY_NOT_ALLOWED"),
    ("pull_request.head.repo.full_name", "fork/devops-project", "PR_REPOSITORY_NOT_ALLOWED"),
    ("pull_request.base.ref", "refs/heads/main", "REF_NOT_ALLOWED"),
    ("pull_request.head.sha", "0" * 40, "COMMIT_NOT_ALLOWED"),
    ("pull_request.base.sha", "broken", "COMMIT_NOT_ALLOWED"),
    ("pull_request.number", 1, "PR_IDENTITY_INVALID"),
    ("number", 1 << 63, "PR_IDENTITY_INVALID"),
    ("pull_request.draft", True, "PR_NOT_ELIGIBLE"),
    ("pull_request.state", "closed", "PR_NOT_ELIGIBLE"),
    ("action", "closed", "PR_ACTION_NOT_ALLOWED"),
    ("action", "edited", "PR_ACTION_NOT_ALLOWED"),
    ("action", [], "PR_ACTION_NOT_ALLOWED"),
    ("job", "CI/devops-ci-pipeline", "DISPATCH_OVERRIDE"),
])
def test_invalid_pr_never_creates_dispatch(setup, path, value, error):
    queue, config, payload = setup
    *parents, key = path.split(".")
    item = payload
    for part in parents:
        item = item[part]
    item[key] = value
    with pytest.raises(Rejected, match=error):
        submit(setup)
    assert queue.inspect() == {"events": [], "deliveries": [], "audit": []}
    sink = Mock()
    assert consume_once(queue, config, sink)["state"] == "IDLE"
    sink.assert_not_called()


@pytest.mark.parametrize(("overrides", "error"), [
    ({"signature": "-"}, "SIGNATURE_INVALID"),
    ({"delivery": "bad"}, "DELIVERY_INVALID"),
    ({"event": "pull_request_review"}, "EVENT_NOT_ALLOWED"),
])
def test_rejects_bad_pr_headers(setup, overrides, error):
    with pytest.raises(Rejected, match=error):
        submit(setup, **overrides)
    assert setup[0].inspect()["events"] == []


def test_push_pr_isolation_and_revision_dedupe(setup, tmp_path):
    queue, config, pr = setup
    push = json.loads((FIXTURES / "f3-push.json").read_bytes())
    assert push["after"] == pr["pull_request"]["head"]["sha"]
    assert submit(setup, event="push", data=push)["result"] == "ENQUEUED"
    with pytest.raises(Rejected, match="DELIVERY_CONFLICT"):
        submit(setup)
    pr_reply = submit(setup, delivery=SECOND)
    assert submit(setup, delivery=SECOND)["result"] == "DUPLICATE_DELIVERY"
    pr["action"] = "reopened"
    alias = submit(setup, delivery=str(UUID(int=3)))
    assert alias["result"] == "DUPLICATE_PR_REVISION" and alias["key"] == pr_reply["key"]
    pr["pull_request"]["base"]["sha"] = "c" * 40
    assert submit(setup, delivery=str(UUID(int=4)))["result"] == "ENQUEUED"
    sink = Mock(wraps=MockSink(tmp_path / "sink.sqlite"))
    results = [consume_once(queue, config, sink) for _ in range(3)]
    assert sorted(result["job"] for result in results) == sorted([config.mock_job, PR_LAB_JOB, PR_LAB_JOB])
    assert len({result["key"] for result in results}) == 3
    assert all(result["state"] == "DISPATCHED" for result in results)
    assert consume_once(queue, config, sink)["state"] == "IDLE"
    assert sink.call_count == 3


def test_push_shape_cannot_be_relabelled_as_pr_or_reverse(setup):
    push = json.loads((FIXTURES / "f3-push.json").read_bytes())
    with pytest.raises(Rejected, match="PR_ACTION_NOT_ALLOWED"):
        submit(setup, data=push)
    setup[2].update(ref=push["ref"], after=push["after"])
    with pytest.raises(Rejected, match="EVENT_NOT_ALLOWED"):
        submit(setup, event="push")
    assert setup[0].inspect()["events"] == []


def test_pr_replay_after_ambiguous_sink_ack_is_held(setup, tmp_path):
    queue, config, _ = setup
    submit(setup)
    sink = Mock(wraps=MockSink(tmp_path / "sink.sqlite"))

    def lose_ack(claim):
        sink(claim)
        raise TimeoutError

    result = consume_once(queue, config, lose_ack)
    assert result["state"] == "ACK_UNKNOWN"
    assert submit(setup, delivery=SECOND)["result"] == "DUPLICATE_PR_REVISION"
    assert consume_once(WebhookQueue(queue.path), config, sink)["state"] == "IDLE"
    sink.assert_called_once()


def test_pr_retry_and_mapping_are_checked_after_restart(setup, tmp_path):
    queue, config, pr = setup
    queue.clock = lambda: 1000
    submit(setup)
    no_submission = Mock(side_effect=BeforeDispatchUnavailable)
    assert consume_once(queue, config, no_submission)["state"] == "READY"
    restarted = WebhookQueue(queue.path, lambda: 1000 + config.retry_delay_seconds)
    sink = Mock(wraps=MockSink(tmp_path / "sink.sqlite"))
    assert consume_once(restarted, config, sink)["state"] == "DISPATCHED"
    pr["pull_request"]["head"]["sha"] = "d" * 40
    submit(setup, delivery=SECOND)
    assert consume_once(restarted, replace(config, pr_mock_job=config.mock_job), sink)["reason"] == "MAPPING_CHANGED"
    sink.assert_called_once()


def test_old_push_queue_preserved_when_pr_table_added(setup, tmp_path):
    queue, config, _ = setup
    with sqlite3.connect(queue.path) as db:
        db.execute("DROP TABLE pull_requests")
    push = json.loads((FIXTURES / "f3-push.json").read_bytes())
    submit(setup, event="push", data=push)
    restarted = WebhookQueue(queue.path)
    submit((restarted, config, setup[2]), delivery=SECOND)
    sink = MockSink(tmp_path / "sink.sqlite")
    receipts = [consume_once(restarted, config, sink)["receipt"] for _ in range(2)]
    assert len([receipt for receipt in receipts if "pull_request" in receipt]) == 1
    assert {receipt["job"] for receipt in receipts} == {PR_LAB_JOB, config.mock_job}


def test_concurrent_aliases_leave_one_pr_dispatch(setup, tmp_path):
    queue, config, _ = setup
    with ThreadPoolExecutor(max_workers=6) as executor:
        replies = list(executor.map(lambda i: submit(setup, delivery=str(UUID(int=i))), range(1, 7)))
    assert sorted(reply["result"] for reply in replies) == ["DUPLICATE_PR_REVISION"] * 5 + ["ENQUEUED"]
    sink = Mock(wraps=MockSink(tmp_path / "sink.sqlite"))
    assert consume_once(queue, config, sink)["state"] == "DISPATCHED"
    assert consume_once(queue, config, sink)["state"] == "IDLE"
    sink.assert_called_once()


def test_http_pr_route_and_receipt_hold_same_key(setup, tmp_path):
    queue, config, payload = setup
    raw = json.dumps(payload).encode()
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(queue, config, SECRET)) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        try:
            conn.request("POST", ROUTE, raw, {"Content-Type": "application/json", "X-GitHub-Event": "pull_request",
                                            "X-GitHub-Delivery": DELIVERY, "X-Hub-Signature-256": sign(raw)})
            response = conn.getresponse()
            reply = json.load(response)
            assert response.status == 202
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)
    receipt = consume_once(queue, config, MockSink(tmp_path / "sink.sqlite"))["receipt"]
    assert receipt["key"] == reply["key"]


def test_pr_lab_parameters_produce_receipt_without_validation_status(setup, tmp_path):
    _, config, _ = setup
    job, params = sample_parameters("pull_request")
    path = tmp_path / "receipt.json"
    env = {**params, "JOB_NAME": job, "BUILD_NUMBER": "7"}
    with pytest.raises(ValueError, match="fixed lab job"):
        write_pr_receipt(config, {**env, "JOB_NAME": config.mock_job}, path)
    with pytest.raises(ValueError, match="fixed lab job"):
        write_pr_receipt(config, {**env, "BASE_SHA": "a" * 40}, path)
    assert not path.exists()
    write_pr_receipt(config, env, path)
    receipt = json.loads(path.read_bytes())
    assert receipt["validation"] == "NOT_RUN"
    assert receipt["event_key"] == params["EVENT_KEY"] and receipt["head_sha"] == params["HEAD_SHA"]
    assert receipt["jenkins_run"] == {"job": PR_LAB_JOB, "build": 7}
