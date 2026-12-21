import hashlib
import hmac
import json
from uuid import uuid4

import pytest

from tools.final.webhook_native_bridge import BridgeConfig, process
from tools.final.webhook_queue import WebhookQueue
from tools.final.webhook_receiver import Rejected


SECRET = b"native-bridge-fixture"
REPO = "example/project"
MAIN = "refs/heads/main"


@pytest.fixture
def bridge(tmp_path):
    queue = WebhookQueue(tmp_path / "queue.sqlite")
    forwarded = []

    def send(raw, signature, event, delivery):
        forwarded.append((raw, signature, event, delivery))
        return 200

    def submit(payload, event="push", delivery=None, sender=send, signature=None):
        if delivery is None:
            delivery = str(uuid4())
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if signature is None:
            signature = "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
        return process(queue, BridgeConfig(REPO), SECRET, raw, signature=signature,
                       event_type=event, delivery=delivery, send=sender)

    return queue, forwarded, submit


def push(ref=MAIN):
    return {"repository": {"full_name": REPO}, "ref": ref, "after": "a" * 40, "deleted": False}


def test_filters_other_branches_and_forwards_each_main_commit_once(bridge):
    queue, forwarded, submit = bridge
    assert submit(push("refs/heads/topic"))["result"] == "IGNORED"
    delivery = str(uuid4())
    packet = push()
    assert submit(packet, delivery=delivery)["result"] == "FORWARDED"
    assert submit(packet, delivery=delivery)["result"] == "DUPLICATE_DELIVERY"
    assert submit(packet)["result"] == "DUPLICATE_COMMIT"
    assert len(forwarded) == 1
    assert forwarded[0][0] == json.dumps(packet).encode()
    assert forwarded[0][2:] == ("push", delivery)
    assert queue.inspect()["events"][0]["state"] == "DISPATCHED"


@pytest.mark.parametrize(("payload", "signature", "status"), [
    (b"{", None, 400),
    (push(), "", 401),
    (push(), "sha256=" + "0" * 64, 401),
])
def test_invalid_delivery_never_reaches_jenkins(bridge, payload, signature, status):
    queue, forwarded, submit = bridge
    with pytest.raises(Rejected) as caught:
        submit(payload, signature=signature)
    assert caught.value.status == status
    assert forwarded == []
    assert queue.inspect()["deliveries"] == []


def test_missing_jenkins_ack_requires_reconciliation_without_resending(bridge):
    queue, forwarded, submit = bridge

    def timeout(*args):
        forwarded.append(args)
        raise TimeoutError

    delivery = str(uuid4())
    with pytest.raises(Rejected, match="JENKINS_ACK_UNKNOWN"):
        submit(push(), delivery=delivery, sender=timeout)
    with pytest.raises(Rejected, match="JENKINS_ACK_UNSETTLED"):
        submit(push(), delivery=delivery)
    assert len(forwarded) == 1
    assert queue.inspect()["events"][0]["state"] == "ACK_UNKNOWN"


def test_pr_and_main_push_receive_distinct_keys(bridge):
    _, forwarded, submit = bridge
    repo = {"full_name": REPO}
    pr = {
        "repository": repo, "number": 4, "action": "opened",
        "pull_request": {
            "number": 4, "state": "open", "draft": False,
            "base": {"ref": "main", "sha": "b" * 40, "repo": repo},
            "head": {"ref": "topic", "sha": "a" * 40, "repo": repo},
        },
    }
    assert submit(pr, "pull_request")["result"] == "FORWARDED"
    assert submit(pr, "pull_request")["result"] == "DUPLICATE_PR_REVISION"
    assert submit(push())["result"] == "FORWARDED"
    assert [event[2] for event in forwarded] == ["pull_request", "push"]


def test_repository_ping_is_forwarded_without_a_release_event(bridge):
    queue, forwarded, submit = bridge
    assert submit({"repository": {"full_name": REPO}, "hook_id": 1}, "ping")["result"] == "FORWARDED_PING"
    assert forwarded[0][2] == "ping"
    assert queue.inspect()["events"] == []
