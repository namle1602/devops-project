import hashlib
import hmac
import http.client
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock
from uuid import UUID

import pytest

from tools.final.webhook_consumer import BeforeDispatchUnavailable, MockSink, consume_once
from tools.final.webhook_queue import WebhookConfig, WebhookQueue
from tools.final.webhook_receiver import ROUTE, Rejected, make_handler, receive


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
SECRET = b"generated-for-local-webhook-tests"
DELIVERY = "12345678-000a-4000-8000-000000000001"
SECOND = "12345678-000a-4000-8000-000000000002"


class Clock:
    now = 1700000000

    def __call__(self):
        return self.now


@pytest.fixture
def setup(tmp_path):
    clock = Clock()
    queue = WebhookQueue(tmp_path / "queue.sqlite", clock)
    config = WebhookConfig.load(ROOT / "lab/webhook/config.example.yaml")
    raw = (FIXTURES / "f3-push.json").read_bytes()
    return queue, config, raw, clock


def signed(raw):
    return "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()


def receive_push(setup, **overrides):
    queue, config, raw, _ = setup
    raw = overrides.pop("raw", raw)
    fields = {"signature": signed(raw), "event_type": "push", "delivery": DELIVERY}
    fields.update(overrides)
    return receive(queue, config, SECRET, raw, **fields)


def test_signed_push_survives_restart_and_correlates_receipt(setup, tmp_path):
    queue, config, raw, clock = setup
    reply = receive_push(setup)
    assert reply["result"] == "ENQUEUED"

    restarted = WebhookQueue(queue.path, clock)
    sink = Mock(wraps=MockSink(tmp_path / "builds.sqlite"))
    result = consume_once(restarted, config, sink)
    commit = json.loads(raw)["after"]
    f1 = json.loads((FIXTURES / "v36-release.json").read_text())["descriptor"]
    assert commit == f1["source"]["commit"]
    assert result["state"] == "DISPATCHED"
    assert result["receipt"] == {
        "key": reply["key"], "delivery_id": DELIVERY, "commit": commit,
        "job": config.mock_job, "mock_build": "mock-" + reply["key"][7:],
    }
    assert consume_once(restarted, config, sink)["state"] == "IDLE"
    sink.assert_called_once()
    snapshot = restarted.inspect()
    assert snapshot["events"][0]["receipt"] == result["receipt"]
    assert [a["action"] for a in snapshot["audit"]] == ["ENQUEUED", "CLAIMED", "MOCK_ACK"]


@pytest.mark.parametrize(("override", "code"), [
    ({"signature": None}, "SIGNATURE_INVALID"),
    ({"signature": "sha256=" + "0" * 64}, "SIGNATURE_INVALID"),
    ({"event_type": "pull_request"}, "EVENT_NOT_ALLOWED"),
    ({"delivery": "not-a-uuid"}, "DELIVERY_INVALID"),
    ({"delivery": "12345678000a40008000000000000001"}, "DELIVERY_INVALID"),
])
def test_reject_invalid_headers_and_do_not_dispatch(setup, override, code):
    queue, config, _, _ = setup
    with pytest.raises(Rejected, match=code):
        receive_push(setup, **override)
    sink = Mock()
    assert consume_once(queue, config, sink)["state"] == "IDLE"
    sink.assert_not_called()


@pytest.mark.parametrize(("payload", "code"), [
    ({"repository": {"full_name": "other/project"}}, "REPOSITORY_NOT_ALLOWED"),
    ({"ref": "refs/heads/feature"}, "REF_NOT_ALLOWED"),
    ({"after": "0" * 40, "deleted": True}, "COMMIT_NOT_ALLOWED"),
    ({"after": "short"}, "COMMIT_NOT_ALLOWED"),
    ({"job": "arbitrary-destination"}, "DISPATCH_OVERRIDE"),
    ({"endpoint": "example.invalid"}, "DISPATCH_OVERRIDE"),
])
def test_reject_out_of_scope_payload(setup, payload, code):
    queue, config, raw, _ = setup
    with pytest.raises(Rejected, match=code):
        receive_push(setup, raw=json.dumps({**json.loads(raw), **payload}).encode())
    sink = Mock()
    assert consume_once(queue, config, sink)["state"] == "IDLE"
    sink.assert_not_called()


@pytest.mark.parametrize(("raw", "code"), [
    (b"{", "PAYLOAD_INVALID"),
    (b"[]", "PAYLOAD_INVALID"),
    (b'{"ref":"x","ref":"y"}', "PAYLOAD_INVALID"),
    (b"\xff", "PAYLOAD_INVALID"),
    (b"x" * 65537, "BODY_TOO_LARGE"),
], ids=["broken", "array", "duplicate-key", "bad-utf8", "oversized"])
def test_bounded_json_validation(setup, raw, code):
    with pytest.raises(Rejected, match=code):
        receive_push(setup, raw=raw)
    assert setup[0].inspect()["events"] == []


def test_signature_uses_byte_exact_body(setup):
    with pytest.raises(Rejected, match="SIGNATURE_INVALID"):
        receive_push(setup, raw=setup[2] + b"\n", signature=signed(setup[2]))
    assert setup[0].inspect()["events"] == []


def test_redelivery_and_same_commit_under_new_id(setup, tmp_path):
    queue, config, _, clock = setup
    original = receive_push(setup)
    sink = Mock(wraps=MockSink(tmp_path / "builds.sqlite"))
    assert consume_once(queue, config, sink)["state"] == "DISPATCHED"

    restarted = WebhookQueue(queue.path, clock)
    replay_setup = (restarted, *setup[1:])
    assert receive_push(replay_setup, delivery=DELIVERY.upper())["result"] == "DUPLICATE_DELIVERY"
    alias = receive_push(replay_setup, delivery=SECOND)
    assert alias == {"result": "DUPLICATE_COMMIT", "delivery_id": SECOND, "key": original["key"]}
    assert len(restarted.inspect()["deliveries"]) == 2
    assert consume_once(restarted, config, sink)["state"] == "IDLE"
    sink.assert_called_once()


def test_delivery_cannot_be_rebound_to_another_commit(setup):
    receive_push(setup)
    different = {**json.loads(setup[2]), "after": "a" * 40}
    with pytest.raises(Rejected, match="DELIVERY_CONFLICT") as error:
        receive_push(setup, raw=json.dumps(different).encode())
    assert error.value.status == 409
    assert len(setup[0].inspect()["events"]) == 1


def test_extra_payload_data_cannot_select_job_or_be_persisted(setup, tmp_path):
    body = json.loads(setup[2])
    body["repository"]["job"] = "ignored-untrusted-data"
    body["sender"] = {"login": "marker-not-to-store"}
    receive_push(setup, raw=json.dumps(body).encode())
    outcome = consume_once(setup[0], setup[1], MockSink(tmp_path / "builds.sqlite"))
    assert outcome["receipt"]["job"] == setup[1].mock_job
    snapshot = json.dumps(setup[0].inspect())
    assert "ignored-untrusted-data" not in snapshot
    assert "marker-not-to-store" not in snapshot
    assert SECRET.decode() not in snapshot


def test_consumer_unavailable_leaves_event_queued_until_restart(setup):
    queue, config, _, clock = setup
    receive_push(setup)
    restarted = WebhookQueue(queue.path, clock)
    item = restarted.inspect()["events"][0]
    assert (item["state"], item["attempts"]) == ("READY", 0)
    assert restarted.inspect()["events"][0]["delivery_id"] == DELIVERY


def test_retry_is_bounded_and_only_for_proven_no_submission(setup):
    queue, config, _, clock = setup
    receive_push(setup)
    unavailable = Mock(side_effect=BeforeDispatchUnavailable)
    for attempt in range(1, config.max_attempts):
        result = consume_once(queue, config, unavailable)
        assert result["reason"] == "RETRY_SCHEDULED"
        assert result["attempt"] == attempt
        assert consume_once(queue, config, unavailable)["state"] == "IDLE"
        clock.now += config.retry_delay_seconds
        queue = WebhookQueue(queue.path, clock)
    assert consume_once(queue, config, unavailable)["reason"] == "RETRY_LIMIT"
    assert consume_once(queue, config, unavailable)["state"] == "IDLE"
    assert unavailable.call_count == config.max_attempts


def test_retry_recovers_after_adapter_returns(setup, tmp_path):
    queue, config, _, clock = setup
    intake = receive_push(setup)
    disconnected = Mock(side_effect=BeforeDispatchUnavailable)
    assert consume_once(queue, config, disconnected)["reason"] == "RETRY_SCHEDULED"
    clock.now += config.retry_delay_seconds
    restarted = WebhookQueue(queue.path, clock)
    sink = Mock(wraps=MockSink(tmp_path / "builds.sqlite"))
    result = consume_once(restarted, config, sink)
    assert result["state"] == "DISPATCHED"
    assert result["attempt"] == 2
    assert result["receipt"]["key"] == intake["key"]
    assert result["receipt"]["delivery_id"] == DELIVERY
    disconnected.assert_called_once()
    sink.assert_called_once()


@pytest.mark.parametrize(("side_effect", "reason"), [
    (TimeoutError, "SINK_TIMEOUT"),
    (lambda _: None, "INVALID_ACK"),
    (OSError, "SINK_ERROR"),
])
def test_unknown_ack_does_not_retry_after_restart(setup, side_effect, reason):
    queue, config, _, clock = setup
    receive_push(setup)
    sink = Mock(side_effect=side_effect)
    outcome = consume_once(queue, config, sink)
    assert (outcome["state"], outcome["reason"]) == ("ACK_UNKNOWN", reason)
    restarted = WebhookQueue(queue.path, clock)
    assert consume_once(restarted, config, sink)["state"] == "IDLE"
    sink.assert_called_once()


def test_lost_ack_after_mock_acceptance_is_held(setup, tmp_path):
    queue, config, _, clock = setup
    receive_push(setup)
    path = tmp_path / "builds.sqlite"

    def loses_ack(claim):
        MockSink(path)(claim)
        raise TimeoutError

    assert consume_once(queue, config, loses_ack)["state"] == "ACK_UNKNOWN"
    retry = Mock()
    assert consume_once(WebhookQueue(queue.path, clock), config, retry)["state"] == "IDLE"
    retry.assert_not_called()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM builds").fetchone()[0] == 1


def test_restart_during_claim_preserves_claim_for_reconciliation(setup):
    queue, config, _, clock = setup
    receive_push(setup)
    assert queue.claim() is not None
    restarted = WebhookQueue(queue.path, clock)
    sink = Mock()
    assert consume_once(restarted, config, sink)["state"] == "IDLE"
    item = restarted.inspect()["events"][0]
    assert (item["state"], item["attempts"]) == ("CLAIMED", 1)
    sink.assert_not_called()


def test_mapping_changes_stop_dispatch(setup):
    queue, config, _, _ = setup
    receive_push(setup)
    sink = Mock()
    assert consume_once(queue, replace(config, mock_job="different"), sink)["reason"] == "MAPPING_CHANGED"
    sink.assert_not_called()


def test_concurrent_deliveries_only_create_one_event(setup):
    identifiers = [str(UUID(int=i)) for i in range(1, 5)] * 2
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda identifier: receive_push(setup, delivery=identifier), identifiers))
    assert sum(item["result"] == "ENQUEUED" for item in outcomes) == 1
    assert len(setup[0].inspect()["deliveries"]) == 4


def test_concurrent_consumers_call_one_sink_only(setup, tmp_path):
    queue, config, _, _ = setup
    receive_push(setup)
    entered, release = Event(), Event()
    sink = MockSink(tmp_path / "builds.sqlite")

    def delayed(claim):
        entered.set()
        assert release.wait(5)
        return sink(claim)

    with ThreadPoolExecutor(max_workers=1) as pool:
        started = pool.submit(consume_once, queue, config, delayed)
        try:
            assert entered.wait(5)
            other = Mock()
            assert consume_once(queue, config, other)["state"] == "IDLE"
            other.assert_not_called()
        finally:
            release.set()
        assert started.result()["state"] == "DISPATCHED"


@pytest.fixture
def http_request(setup):
    queue, config, raw, _ = setup
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(queue, config, SECRET)) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def request(headers=None, path=ROUTE):
                actual = {"Content-Type": "application/json", "X-Hub-Signature-256": signed(raw),
                          "X-GitHub-Event": "push", "X-GitHub-Delivery": DELIVERY}
                actual.update(headers or {})
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    connection.request("POST", path, body=raw, headers=actual)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()
            yield request
        finally:
            server.shutdown()
            thread.join(5)


def test_http_receiver_accepts_only_durable_events(setup, http_request):
    assert http_request(path="/other")[0] == 404
    assert http_request({"Content-Length": "65537"}) == (413, {"error": "BODY_TOO_LARGE"})
    assert http_request({"X-Hub-Signature-256": "invalid"}) == (401, {"error": "SIGNATURE_INVALID"})
    queue = setup[0]
    assert queue.inspect()["events"] == []
    status, reply = http_request()
    assert status == 202
    assert WebhookQueue(queue.path).inspect()["events"][0]["key"] == reply["key"]
    assert http_request()[0] == 200


def test_http_queue_failure_rolls_back_and_is_not_acknowledged(setup, http_request):
    queue = setup[0]
    with sqlite3.connect(queue.path) as connection:
        connection.execute("""
            CREATE TRIGGER simulate_failure BEFORE INSERT ON audit
            BEGIN SELECT RAISE(ABORT, 'test audit failure'); END;
        """)
    assert http_request() == (503, {"error": "QUEUE_UNAVAILABLE"})
    assert queue.inspect() == {"events": [], "deliveries": [], "audit": []}
