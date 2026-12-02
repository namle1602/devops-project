"""Local durable queue for validated GitHub push events."""
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from tools.final.release_evidence import canonical_digest


@dataclass(frozen=True)
class WebhookConfig:
    repository: str
    ref: str
    mock_job: str
    max_body_bytes: int
    max_attempts: int
    retry_delay_seconds: int

    @classmethod
    def load(cls, path):
        with Path(path).open(encoding="utf-8") as source:
            data = yaml.safe_load(source)
        expected = {"repository", "ref", "mock_job", "max_body_bytes",
                    "max_attempts", "retry_delay_seconds"}
        if not isinstance(data, dict) or data.keys() != expected:
            raise ValueError("Invalid webhook configuration fields")
        for name in ("repository", "ref", "mock_job"):
            value = data[name]
            if not isinstance(value, str) or not value.strip() or len(value) > 255:
                raise ValueError(f"Invalid webhook configuration: {name}")
        for name, low, high in (
            ("max_body_bytes", 1, 1048576),
            ("max_attempts", 1, 10),
            ("retry_delay_seconds", 1, 3600),
        ):
            if type(data[name]) is not int or not low <= data[name] <= high:
                raise ValueError(f"Invalid webhook configuration: {name}")
        return cls(**data)


@dataclass(frozen=True)
class Push:
    delivery_id: str
    repository: str
    ref: str
    commit: str

    @property
    def key(self):
        return canonical_digest({"repository": self.repository, "ref": self.ref, "commit": self.commit})


@dataclass(frozen=True)
class Claim:
    key: str
    push: Push
    job: str
    attempt: int


class DeliveryConflict(ValueError):
    """A delivery ID was already bound to a different message."""


class WebhookQueue:
    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with closing(self.connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    key TEXT PRIMARY KEY, delivery_id TEXT NOT NULL,
                    repository TEXT NOT NULL, ref TEXT NOT NULL, commit_sha TEXT NOT NULL,
                    job TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL,
                    next_attempt_at REAL NOT NULL, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, receipt TEXT
                );
                CREATE INDEX IF NOT EXISTS events_claim
                    ON events(state, next_attempt_at, created_at);
                CREATE TABLE IF NOT EXISTS deliveries (
                    delivery_id TEXT PRIMARY KEY, event_key TEXT NOT NULL REFERENCES events(key),
                    body_hash TEXT NOT NULL, received_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit (
                    sequence INTEGER PRIMARY KEY, event_key TEXT NOT NULL,
                    delivery_id TEXT NOT NULL, action TEXT NOT NULL, at REAL NOT NULL
                );
            """)

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def audit(connection, key, delivery_id, action, now):
        connection.execute(
            "INSERT INTO audit(event_key, delivery_id, action, at) VALUES (?, ?, ?, ?)",
            (key, delivery_id, action, now),
        )

    def enqueue(self, push, body_hash, job):
        """Acknowledge only after committing the event, delivery and audit together."""
        now = self.clock()
        key = push.key
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT event_key, body_hash FROM deliveries WHERE delivery_id = ?",
                (push.delivery_id,),
            ).fetchone()
            if existing is not None:
                if (existing["event_key"], existing["body_hash"]) != (key, body_hash):
                    raise DeliveryConflict("Delivery ID already bound")
                self.audit(connection, key, push.delivery_id, "DUPLICATE_DELIVERY", now)
                return "DUPLICATE_DELIVERY"

            inserted = connection.execute(
                """INSERT INTO events(key, delivery_id, repository, ref, commit_sha, job,
                                     state, attempts, next_attempt_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'READY', 0, ?, ?, ?) ON CONFLICT(key) DO NOTHING""",
                (key, push.delivery_id, push.repository, push.ref, push.commit, job, now, now, now),
            ).rowcount
            connection.execute(
                "INSERT INTO deliveries VALUES (?, ?, ?, ?)", (push.delivery_id, key, body_hash, now),
            )
            action = "ENQUEUED" if inserted else "DUPLICATE_COMMIT"
            self.audit(connection, key, push.delivery_id, action, now)
            return action

    def claim(self):
        now = self.clock()
        with self.transaction() as connection:
            row = connection.execute(
                """SELECT * FROM events WHERE state = 'READY' AND next_attempt_at <= ?
                   ORDER BY next_attempt_at, created_at, key LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                return None
            attempt = row["attempts"] + 1
            connection.execute(
                "UPDATE events SET state = 'CLAIMED', attempts = ?, updated_at = ? WHERE key = ?",
                (attempt, now, row["key"]),
            )
            self.audit(connection, row["key"], row["delivery_id"], "CLAIMED", now)
            return Claim(row["key"], Push(row["delivery_id"], row["repository"], row["ref"],
                                          row["commit_sha"]), row["job"], attempt)

    def settle(self, claim, state, action, *, retry_delay=0, receipt=None):
        now = self.clock()
        with self.transaction() as connection:
            updated = connection.execute(
                """UPDATE events SET state = ?, updated_at = ?, next_attempt_at = ?, receipt = ?
                   WHERE key = ? AND state = 'CLAIMED' AND attempts = ?""",
                (state, now, now + retry_delay, json.dumps(receipt) if receipt else None,
                 claim.key, claim.attempt),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Claim is no longer current")
            self.audit(connection, claim.key, claim.push.delivery_id, action, now)

    def inspect(self):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            events = []
            for row in connection.execute("SELECT * FROM events ORDER BY created_at, key"):
                item = dict(row)
                item["receipt"] = json.loads(item["receipt"]) if item["receipt"] else None
                events.append(item)
            deliveries = [dict(row) for row in
                          connection.execute("SELECT * FROM deliveries ORDER BY received_at, delivery_id")]
            audit = [dict(row) for row in connection.execute("SELECT * FROM audit ORDER BY sequence")]
            return {"events": events, "deliveries": deliveries, "audit": audit}
