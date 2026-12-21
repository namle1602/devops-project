"""Quarantine and sink doubles for local release-gate replay."""
import json
import sqlite3
from contextlib import closing

from tools.final import release_evidence as evidence
from tools.final.release_gate import (
    BOUNDARIES, OFFLINE_SCOPE, QUARANTINE, SINK, date, fresh_allow, hash_bytes, require, verify_readback,
)


class MockQuarantine:
    def __init__(self):
        self.attempts = []
        self.objects = {}

    def publish(self, decision, descriptor, manifest, platform, *, at, registry_output=None):
        if not fresh_allow(decision, at):
            return None
        binding = decision["binding"]
        subject = binding["subject"]
        key = evidence.canonical_digest({"descriptor": descriptor, "quarantine": QUARANTINE})
        require(binding["descriptor_hash"] == evidence.canonical_digest(descriptor)
                and subject["repository"] != QUARANTINE
                and subject["manifest"] == hash_bytes(manifest)
                and subject["platform"] == hash_bytes(platform), "INVALID_PUBLISH_BINDING")
        if key not in self.objects:
            target, selected = registry_output if registry_output else (manifest, platform)
            self.attempts.append(key)
            self.objects[key] = (
                {**subject, "repository": QUARANTINE, "manifest": hash_bytes(target),
                 "platform": hash_bytes(selected)}, target, selected, at, binding["descriptor_hash"],
            )
        return key

    def readback(self, key):
        subject, manifest, platform, at, descriptor_hash = self.objects[key]
        return {"subject": subject.copy(), "manifest_bytes": manifest, "platform_bytes": platform,
                "verifier": "fixture-registry-reader", "observed_at": at, "descriptor_hash": descriptor_hash}


class MockSink:
    def __init__(self):
        self.attempts = []
        self.receipts = {}

    def send(self, authorization, *, lose_ack=False):
        key = authorization["key"]
        self.attempts.append(key)
        receipt = self.receipts.setdefault(key, {
            "key": key, "sink": SINK, "subject": authorization["subject"].copy(),
            "authorization_hash": evidence.canonical_digest(authorization),
            "receipt_id": f"fixture-receipt-{len(self.receipts) + 1}",
        })
        if lose_ack:
            raise TimeoutError("fixture loses response after submission")
        return receipt.copy()


class DispatchReplay:
    def __init__(self, path, *, scope=OFFLINE_SCOPE):
        self.path = path
        self.scope = scope
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS submissions (
                key TEXT PRIMARY KEY, authorization TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT
            )""")

    def dispatch(self, authorization, descriptor, readback, send, *, at):
        if authorization is None:
            return {"state": "HOLD", "reason": "NO_AUTHORIZATION"}
        _, _, sink = BOUNDARIES[self.scope]
        verify_readback(readback, descriptor, scope=self.scope)
        require(authorization["sink"] == sink and authorization["subject"] == readback["subject"]
                and authorization["descriptor_hash"] == readback["descriptor_hash"], "DISPATCH_BINDING_MISMATCH")
        key = evidence.canonical_digest({"source": descriptor["source"], "ci": descriptor["ci"], "sink": sink})
        require(authorization["key"] == key, "DISPATCH_KEY_MISMATCH")
        if not date(authorization["at"]) <= date(at) < date(authorization["expires_at"]):
            return {"state": "HOLD", "reason": "AUTHORIZATION_EXPIRED"}
        bound = evidence.canonical_digest(authorization)
        with closing(sqlite3.connect(self.path)) as db, db:
            reserved = db.execute(
                "INSERT OR IGNORE INTO submissions VALUES (?, ?, 'CLAIMED', NULL)", (key, bound),
            ).rowcount
            if not reserved:
                previous, state, raw = db.execute(
                    "SELECT authorization, state, receipt FROM submissions WHERE key=?", (key,),
                ).fetchone()
                if state == "DISPATCHED" and previous == bound:
                    return {"state": state, "receipt": json.loads(raw)}
                return {"state": "HOLD", "reason": "ACK_UNKNOWN" if state != "DISPATCHED" else "KEY_ALREADY_USED"}
        try:
            receipt = send(authorization)
            valid = (isinstance(receipt, dict) and receipt.get("key") == key and receipt.get("sink") == sink
                     and receipt.get("subject") == readback["subject"] and receipt.get("authorization_hash") == bound
                     and isinstance(receipt.get("receipt_id"), str) and bool(receipt["receipt_id"].strip()))
        except Exception:
            valid = False
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE submissions SET state=?, receipt=? WHERE key=?",
                       ("DISPATCHED" if valid else "ACK_UNKNOWN", json.dumps(receipt) if valid else None, key))
        return {"state": "DISPATCHED", "receipt": receipt} if valid else {"state": "HOLD", "reason": "ACK_UNKNOWN"}
