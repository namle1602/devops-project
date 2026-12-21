"""Validate and deduplicate repository deliveries before forwarding to Jenkins."""
import argparse
import hashlib
import http.client
import json
import sqlite3
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path

from tools.final.release_evidence import canonical_digest
from tools.final.webhook_queue import DeliveryConflict, PullRequest, Push, WebhookQueue
from tools.final.webhook_receiver import (
    PR_ACTIONS, Rejected, make_handler, parse_pull_request, valid_commit, verified_payload,
)


ROUTE = "/github-webhook/"


@dataclass(frozen=True)
class BridgeConfig:
    repository: str
    ref: str = "refs/heads/main"
    max_body_bytes: int = 1024 * 1024


class PullRequestLifecycle(PullRequest):
    @property
    def key(self):
        # Reopening the same revision after closing it is a distinct transition.
        return canonical_digest({"pull_request_revision": super().key, "delivery": self.delivery_id})


def event_for(data, event_type, identifier, config):
    if event_type == "push":
        ref = data.get("ref")
        deleted = data.get("deleted")
        commit = data.get("after")
        if (not isinstance(ref, str) or not ref.startswith(("refs/heads/", "refs/tags/"))
                or type(deleted) is not bool or "pull_request" in data):
            raise Rejected(400, "PUSH_INVALID")
        if deleted and commit == "0" * 40:
            return None
        if not valid_commit(commit) or deleted:
            raise Rejected(400, "PUSH_INVALID")
        return Push(identifier, config.repository, ref, commit) if ref == config.ref else None
    if event_type == "pull_request":
        action = data.get("action")
        if not isinstance(action, str):
            raise Rejected(400, "PR_ACTION_INVALID")
        if not isinstance(data.get("pull_request"), dict):
            raise Rejected(400, "PR_IDENTITY_INVALID")
        if action not in (*PR_ACTIONS, "closed") or (data["pull_request"].get("draft") is True and action != "closed"):
            return None
        try:
            event = parse_pull_request(data, config, identifier, allow_closed=True)
        except Rejected as error:
            if action == "edited" and error.code == "PR_ACTION_NOT_ALLOWED":
                return None
            raise
        if action in ("reopened", "closed"):
            return PullRequestLifecycle(identifier, event.repository, event.ref,
                                        event.commit, event.number, event.base_sha, action)
        return event
    raise Rejected(422, "EVENT_NOT_ALLOWED")


def forward(host, raw, signature, event_type, delivery):
    connection = http.client.HTTPConnection(host, 8080, timeout=4)
    try:
        connection.request("POST", ROUTE, body=raw, headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature,
            "X-GitHub-Event": event_type,
            "X-GitHub-Delivery": delivery,
        })
        return connection.getresponse().status
    finally:
        connection.close()


def process(queue, config, secret, raw, *, signature, event_type, delivery, send):
    identifier, data = verified_payload(config, secret, raw, signature=signature, delivery=delivery)
    try:
        if event_type == "ping":
            if type(data.get("hook_id")) is not int:
                raise Rejected(400, "PING_INVALID")
            if not 200 <= send(raw, signature, event_type, identifier) < 300:
                raise Rejected(502, "JENKINS_PING_FAILED")
            return {"result": "FORWARDED_PING", "delivery_id": identifier}

        event = event_for(data, event_type, identifier, config)
        if event is None:
            return {"result": "IGNORED", "delivery_id": identifier}

        outcome = queue.enqueue(event, hashlib.sha256(raw).hexdigest(), ROUTE)
        if outcome in ("ENQUEUED", "DUPLICATE_DELIVERY"):
            claim = queue.claim(event.key)
            if claim is not None:
                try:
                    status = send(raw, signature, event_type, identifier)
                except (OSError, http.client.HTTPException):
                    queue.settle(claim, "ACK_UNKNOWN", "NATIVE_ACK_UNKNOWN")
                    raise Rejected(503, "JENKINS_ACK_UNKNOWN") from None
                if not 200 <= status < 300:
                    queue.settle(claim, "ACK_UNKNOWN", "NATIVE_ACK_UNKNOWN",
                                 receipt={"http_status": status})
                    raise Rejected(502, "JENKINS_ACK_UNKNOWN")
                queue.settle(claim, "DISPATCHED", "NATIVE_ACK",
                             receipt={"http_status": status, "delivery_id": identifier})
                return {"result": "FORWARDED", "delivery_id": identifier, "key": event.key}
        if queue.state_for(event.key) != "DISPATCHED":
            raise Rejected(503, "JENKINS_ACK_UNSETTLED")
        return {"result": outcome, "delivery_id": identifier, "key": event.key}
    except DeliveryConflict:
        raise Rejected(409, "DELIVERY_CONFLICT") from None
    except sqlite3.Error:
        raise Rejected(503, "QUEUE_UNAVAILABLE") from None
    except (OSError, http.client.HTTPException):
        raise Rejected(502, "JENKINS_UNAVAILABLE") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--jenkins-private-host", required=True)
    parser.add_argument("--port", type=int, default=18763)
    args = parser.parse_args(argv)
    secret = args.secret_file.read_bytes().strip()

    def relay(queue, config, secret, raw, **headers):
        def send(raw, signature, event, delivery):
            return forward(args.jenkins_private_host, raw, signature, event, delivery)

        return process(queue, config, secret, raw, send=send, **headers)

    queue = WebhookQueue(args.database)
    handler = make_handler(queue, BridgeConfig(args.repository), secret, path=ROUTE, process=relay)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
