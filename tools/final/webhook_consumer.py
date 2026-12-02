"""Consume a local F3 queue and dispatch a mock Jenkins job."""
import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from tools.final.webhook_queue import PullRequest, WebhookConfig, WebhookQueue
from tools.final.webhook_receiver import CONFIG, DATABASE


class BeforeDispatchUnavailable(Exception):
    """The adapter established that no submission was attempted."""


@dataclass(frozen=True)
class BuildReceipt:
    key: str
    delivery_id: str
    commit: str
    job: str
    mock_build: str
    pull_request: dict | None = None

    def fields(self):
        data = asdict(self)
        if self.pull_request is None:
            del data["pull_request"]
        return data


def pr_receipt(event):
    if isinstance(event, PullRequest):
        return {**event.metadata(), "repository": event.repository, "base_ref": event.ref}
    return None


class MockSink:
    """Persist synthetic build receipts independently of the input queue."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS builds (key TEXT PRIMARY KEY, receipt TEXT NOT NULL)"
            )

    def __call__(self, claim):
        event = claim.event
        receipt = BuildReceipt(claim.key, event.delivery_id, event.commit, claim.job,
                               "mock-" + claim.key.removeprefix("sha256:"), pr_receipt(event))
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "INSERT INTO builds VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (claim.key, json.dumps(receipt.fields())),
            )
            row = connection.execute(
                "SELECT receipt FROM builds WHERE key = ?", (claim.key,),
            ).fetchone()
            return BuildReceipt(**json.loads(row[0]))


def valid_ack(claim, receipt):
    return (
        isinstance(receipt, BuildReceipt)
        and receipt.key == claim.key
        and receipt.delivery_id == claim.event.delivery_id
        and receipt.commit == claim.event.commit
        and receipt.job == claim.job
        and receipt.pull_request == pr_receipt(claim.event)
        and isinstance(receipt.mock_build, str)
        and receipt.mock_build.startswith("mock-")
        and len(receipt.mock_build) > len("mock-")
    )


def consume_once(queue, config, sink):
    claim = queue.claim()
    if claim is None:
        return {"state": "IDLE"}
    event = claim.event
    details = {"key": claim.key, "delivery_id": event.delivery_id,
               "commit": event.commit, "job": claim.job, "attempt": claim.attempt}
    if event.key != claim.key or config.job_for(event) != claim.job:
        queue.settle(claim, "FAILED", "MAPPING_CHANGED")
        return {**details, "state": "FAILED", "reason": "MAPPING_CHANGED"}

    delay, receipt = 0, None
    try:
        ack = sink(claim)
    except BeforeDispatchUnavailable:
        if claim.attempt < config.max_attempts:
            state, action, delay = "READY", "RETRY_SCHEDULED", config.retry_delay_seconds
        else:
            state, action = "FAILED", "RETRY_LIMIT"
    except TimeoutError:
        state, action = "ACK_UNKNOWN", "SINK_TIMEOUT"
    except Exception:
        state, action = "ACK_UNKNOWN", "SINK_ERROR"
    else:
        if valid_ack(claim, ack):
            state, action, receipt = "DISPATCHED", "MOCK_ACK", ack.fields()
        else:
            state, action = "ACK_UNKNOWN", "INVALID_ACK"

    queue.settle(claim, state, action, retry_delay=delay, receipt=receipt)
    return {**details, "state": state, "reason": action, "receipt": receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("once", "inspect"))
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--mock-db", type=Path, default=Path("logs/f3/mock-builds.sqlite"))
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error("Start the receiver before operating its queue")
    queue = WebhookQueue(args.db)
    if args.command == "inspect":
        print(json.dumps(queue.inspect(), indent=2, sort_keys=True))
        return 0
    if args.db.resolve() == args.mock_db.resolve():
        parser.error("Use separate files for the queue and mock sink")
    args.mock_db.parent.mkdir(parents=True, exist_ok=True)
    result = consume_once(queue, WebhookConfig.load(args.config), MockSink(args.mock_db))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["state"] in ("IDLE", "DISPATCHED", "READY") else 1


if __name__ == "__main__":
    raise SystemExit(main())
