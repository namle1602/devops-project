"""Loopback GitHub webhook receiver for the F3 lab."""
import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from tools.final.release_evidence import reject_non_json_number, unique_object
from tools.final.webhook_queue import DeliveryConflict, PullRequest, Push, WebhookConfig, WebhookQueue


ROUTE = "/webhook/github"
CONFIG = Path("lab/webhook/config.example.yaml")
DATABASE = Path("logs/f3/queue.sqlite")
CONTROL_FIELDS = {"job", "job_name", "target_job", "endpoint", "jenkins_url", "command"}
PR_ACTIONS = ("opened", "reopened", "synchronize", "ready_for_review", "edited")


class Rejected(ValueError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def valid_commit(sha):
    return isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) and sha != "0" * 40


def named_repository(repository, name):
    return isinstance(repository, dict) and repository.get("full_name") == name


def parse_pull_request(data, config, delivery, *, allow_closed=False):
    action = data.get("action")
    closed = allow_closed and action == "closed"
    if action not in PR_ACTIONS and not closed:
        raise Rejected(422, "PR_ACTION_NOT_ALLOWED")
    number, pr = data.get("number"), data.get("pull_request")
    if (type(number) is not int or not 0 < number <= (1 << 63) - 1
            or not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] != number):
        raise Rejected(400, "PR_IDENTITY_INVALID")
    if pr.get("state") != ("closed" if closed else "open") or (not closed and pr.get("draft") is not False):
        raise Rejected(422, "PR_NOT_ELIGIBLE")
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise Rejected(400, "PR_IDENTITY_INVALID")
    if not all(named_repository(side.get("repo"), config.repository) for side in (base, head)):
        raise Rejected(422, "PR_REPOSITORY_NOT_ALLOWED")
    branch = base.get("ref")
    if not isinstance(branch, str) or f"refs/heads/{branch}" != config.ref:
        raise Rejected(422, "REF_NOT_ALLOWED")
    if action == "edited":
        changes = data.get("changes")
        previous_base = changes.get("base") if isinstance(changes, dict) else None
        previous_ref = previous_base.get("ref") if isinstance(previous_base, dict) else None
        previous_branch = previous_ref.get("from") if isinstance(previous_ref, dict) else None
        if not isinstance(previous_branch, str) or not previous_branch or previous_branch == branch:
            raise Rejected(422, "PR_ACTION_NOT_ALLOWED")
    if not all(valid_commit(side.get("sha")) for side in (head, base)):
        raise Rejected(422, "COMMIT_NOT_ALLOWED")
    return PullRequest(delivery, config.repository, config.ref, head["sha"], number, base["sha"], action)


def verified_payload(config, secret, raw, *, signature, delivery):
    if len(raw) > config.max_body_bytes:
        raise Rejected(413, "BODY_TOO_LARGE")
    if not signature or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        raise Rejected(401, "SIGNATURE_INVALID")
    expected = "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise Rejected(401, "SIGNATURE_INVALID")
    try:
        identifier = str(UUID(delivery))
        if identifier != delivery.lower():
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise Rejected(400, "DELIVERY_INVALID") from None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_non_json_number)
    except (ValueError, RecursionError):
        raise Rejected(400, "PAYLOAD_INVALID") from None
    if not isinstance(data, dict):
        raise Rejected(400, "PAYLOAD_INVALID")
    if data.keys() & CONTROL_FIELDS:
        raise Rejected(422, "DISPATCH_OVERRIDE")
    if not named_repository(data.get("repository"), config.repository):
        raise Rejected(422, "REPOSITORY_NOT_ALLOWED")
    return identifier, data


def receive(queue, config, secret, raw, *, signature, event_type, delivery):
    identifier, data = verified_payload(config, secret, raw, signature=signature, delivery=delivery)
    if event_type != "push" and not (event_type == "pull_request" and config.pr_mock_job):
        raise Rejected(422, "EVENT_NOT_ALLOWED")
    if event_type == "pull_request":
        event = parse_pull_request(data, config, identifier)
    else:
        if "pull_request" in data:
            raise Rejected(422, "EVENT_NOT_ALLOWED")
        if data.get("ref") != config.ref:
            raise Rejected(422, "REF_NOT_ALLOWED")
        commit = data.get("after")
        if not valid_commit(commit) or data.get("deleted", False) is not False:
            raise Rejected(422, "COMMIT_NOT_ALLOWED")
        event = Push(identifier, config.repository, config.ref, commit)
    job = config.job_for(event)
    if job is None:
        raise Rejected(422, "EVENT_NOT_ALLOWED")
    try:
        action = queue.enqueue(event, hashlib.sha256(raw).hexdigest(), job)
    except DeliveryConflict:
        raise Rejected(409, "DELIVERY_CONFLICT") from None
    except sqlite3.Error:
        raise Rejected(503, "QUEUE_UNAVAILABLE") from None
    return {"result": action, "delivery_id": identifier, "key": event.key}


def make_handler(queue, config, secret, *, path=ROUTE, process=receive):
    if not isinstance(secret, bytes) or not secret:
        raise ValueError("A webhook secret is required")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def one_header(self, name):
            values = self.headers.get_all(name, [])
            if len(values) > 1:
                raise Rejected(400, "DUPLICATE_HEADER")
            return values[0] if values else None

        def read_body(self):
            length = self.one_header("Content-Length")
            if length is None:
                raise Rejected(411, "LENGTH_REQUIRED")
            if not re.fullmatch(r"[0-9]+", length):
                raise Rejected(400, "LENGTH_INVALID")
            if len(length) > 10 or int(length) > config.max_body_bytes:
                raise Rejected(413, "BODY_TOO_LARGE")
            if (self.headers.get("Transfer-Encoding")
                    or self.one_header("Content-Encoding") not in (None, "identity")
                    or self.headers.get_content_type() != "application/json"):
                raise Rejected(415, "ENCODING_OR_TYPE_UNSUPPORTED")
            try:
                raw = self.rfile.read(int(length))
            except TimeoutError:
                raise Rejected(408, "BODY_TIMEOUT") from None
            if len(raw) != int(length):
                raise Rejected(400, "BODY_INCOMPLETE")
            return raw

        def do_POST(self):
            if self.path != path:
                self.reply(404, {"error": "ROUTE_NOT_FOUND"})
                return
            try:
                result = process(
                    queue, config, secret, self.read_body(),
                    signature=self.one_header("X-Hub-Signature-256"),
                    event_type=self.one_header("X-GitHub-Event"),
                    delivery=self.one_header("X-GitHub-Delivery"),
                )
            except Rejected as error:
                self.reply(error.status, {"error": error.code})
            else:
                self.reply(202 if result["result"] == "ENQUEUED" else 200, result)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--port", type=int, default=8763)
    args = parser.parse_args(argv)
    secret = os.environ.get("F3_WEBHOOK_SECRET", "").encode("utf-8")
    if not secret:
        parser.error("Set F3_WEBHOOK_SECRET in the local process")
    config = WebhookConfig.load(args.config)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    queue = WebhookQueue(args.db)
    with ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(queue, config, secret)) as server:
        print(f"F3 loopback receiver listening on port {server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
