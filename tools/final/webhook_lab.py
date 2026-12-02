"""Prepare I1 parameters through local webhook dispatch, or write a PR lab receipt."""
import argparse
import hashlib
import hmac
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from tools.final.foundation_lab import write_json
from tools.final.webhook_consumer import MockSink, consume_once
from tools.final.webhook_queue import PR_LAB_JOB, PullRequest, WebhookConfig, WebhookQueue
from tools.final.webhook_receiver import PR_ACTIONS, receive, valid_commit


CONFIG = Path("lab/webhook/i1.example.yaml")
FIXTURES = Path("tests/final/fixtures")


def sample_parameters(event_type):
    config = WebhookConfig.load(CONFIG)
    fixture = "f3-push.json" if event_type == "push" else "i1-pull-request.json"
    raw = (FIXTURES / fixture).read_bytes()
    secret = os.urandom(32)
    signature = "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()
    with TemporaryDirectory() as local:
        queue = WebhookQueue(Path(local) / "queue.sqlite")
        receive(queue, config, secret, raw, signature=signature, event_type=event_type, delivery=str(uuid4()))
        result = consume_once(queue, config, MockSink(Path(local) / "receipts.sqlite"))
    if result["state"] != "DISPATCHED":
        raise ValueError("Local lab dispatch did not settle")
    receipt = result["receipt"]
    fields = {"DELIVERY_ID": receipt["delivery_id"], "EVENT_KEY": receipt["key"]}
    if event_type == "push":
        return result["job"], {**fields, "COMMIT_SHA": receipt["commit"]}
    pr = receipt["pull_request"]
    return result["job"], {**fields, "PR_NUMBER": str(pr["number"]), "PR_ACTION": pr["action"],
                           "HEAD_SHA": receipt["commit"], "BASE_SHA": pr["base_sha"]}


def write_pr_receipt(config, env, path):
    delivery, head, base = (env[name] for name in ("DELIVERY_ID", "HEAD_SHA", "BASE_SHA"))
    number, action = env["PR_NUMBER"], env["PR_ACTION"]
    if (str(UUID(delivery)) != delivery or not valid_commit(head) or not valid_commit(base)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", number) or int(number) > (1 << 63) - 1
            or action not in PR_ACTIONS):
        raise ValueError("Invalid PR receipt fields")
    event = PullRequest(delivery, config.repository, config.ref, head, int(number), base, action)
    if (config.job_for(event) != PR_LAB_JOB or env["JOB_NAME"] != PR_LAB_JOB
            or event.key != env["EVENT_KEY"] or not re.fullmatch(r"[1-9][0-9]*", env["BUILD_NUMBER"])):
        raise ValueError("PR receipt does not match the fixed lab job, run or revision key")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {
        "scope": "synthetic_fixture", "validation": "NOT_RUN",
        "delivery_id": delivery, "event_key": event.key, "head_sha": head, **event.metadata(),
        "repository": event.repository, "base_ref": event.ref,
        "jenkins_run": {"job": PR_LAB_JOB, "build": int(env["BUILD_NUMBER"])},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("push", "pull_request", "receipt"))
    args = parser.parse_args()
    try:
        if args.command == "receipt":
            write_pr_receipt(WebhookConfig.load(CONFIG), os.environ, Path("logs/i1-pr-receipt.json"))
        else:
            job, parameters = sample_parameters(args.command)
            print("Job:", job)
            for name, value in parameters.items():
                print(f"{name}={value}")
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"Webhook lab error: {error}\n")


if __name__ == "__main__":
    main()
