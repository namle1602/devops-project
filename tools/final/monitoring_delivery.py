"""Primary webhook inbox and independent watchdog for finite monitoring sessions."""
import json
import os
from pathlib import Path
import re
from threading import Lock, Thread
import time

from tools.final.monitoring_http import Ledger, secret, serve


SESSION = re.compile(r"[a-zA-Z0-9-]{1,72}")


def primary():
    ledger = Ledger(Path(os.environ["UC02_DATA"]) / "primary.sqlite")

    def route(path, body):
        if path == "/health" and body is None:
            return 200, {"status": "healthy"}
        if path in {"/receipts", "/audit"} and body is None:
            return 200, ledger.rows(path == "/audit")
        if path == "/webhook" and isinstance(body, dict):
            now = time.time()
            for item in body["alerts"]:
                labels = item["labels"]
                if labels.get("uc02") != "true":
                    continue
                phase = item.get("status")
                annotation = item.get("annotations", {})
                proof = (annotation.get("phase") == "recovered"
                         and int(annotation.get("good_samples", "0")) >= 4)
                accepted = phase == "firing" or (phase == "resolved" and proof)
                row = {"session": labels["session"], "incident": labels["incident"],
                       "target": labels["target"], "alert": labels["alertname"], "status": phase,
                       "accepted": accepted, "annotation": annotation}
                key = f"{labels['session']}/{labels['incident']}/{phase}" if accepted else None
                ledger.event(now, row, key)
            return 200, {"ok": True}
        return 404, {}

    serve("0.0.0.0", 8080, route, secret("UC02_PRIMARY_TOKEN_FILE"))


class Watcher:
    def __init__(self, root):
        self.root = root
        self.ledger = Ledger(root / "secondary.sqlite")
        self.lock = Lock()
        path = root / "watcher.json"
        self.state = json.loads(path.read_text()) if path.exists() else {}

    def save(self):
        temp = self.root / "watcher.tmp"
        temp.write_text(json.dumps(self.state))
        temp.replace(self.root / "watcher.json")

    def delivery(self, alert, state, now):
        incident = self.state["incidents"]
        if state == "firing":
            incident[alert] = str(int(now * 1000))
        identity = incident[alert]
        sid = self.state["session"]
        row = {"session": sid, "alert": alert, "incident": identity, "status": state,
               "receiver": "vm-jenkins-secondary", "last_heartbeat": self.state["last"]}
        self.ledger.event(now, row, f"{sid}/{alert}/{identity}/{state}")
        if state == "resolved":
            del incident[alert]

    def tick(self, now):
        with self.lock:
            if not self.state.get("active"):
                return
            if now - self.state["last"] >= 60 and "MONITOR_LOSS" not in self.state["incidents"]:
                self.state["healthy_beats"] = 0
                self.delivery("MONITOR_LOSS", "firing", now)
                self.save()

    def route(self, path, body):
        now = time.time()
        if body is None:
            if path == "/health":
                return 200, {"status": "healthy"}
            if path in {"/receipts", "/audit"}:
                return 200, self.ledger.rows(path == "/audit")
            if path == "/state":
                with self.lock:
                    return 200, self.state.copy()
            return 404, {}
        sid = body["session"]
        if not isinstance(sid, str) or not SESSION.fullmatch(sid):
            return 400, {}
        with self.lock:
            if path == "/start":
                if self.state.get("active") and self.state["session"] != sid:
                    return 409, {"error": "another session is active"}
                if self.state.get("active"):
                    return 200, {"state": "active"}
                if self.state.get("session") == sid:
                    return 409, {"error": "session already ended"}
                self.state = {"session": sid, "active": True, "last": now, "healthy_beats": 0,
                              "primary_bad_since": None, "primary_good_beats": 0, "incidents": {}}
            elif not self.state.get("active") or sid != self.state["session"]:
                return 409, {"error": "inactive or mismatched session"}
            elif path == "/end":
                self.state["active"] = False
                self.state["ended_at"] = now
            elif path == "/heartbeat" and isinstance(body.get("primary_ok"), bool):
                old = self.state["last"]
                self.state["last"] = now
                self.state["healthy_beats"] = (self.state["healthy_beats"] if now - old < 32 else 0) + 1
                if "MONITOR_LOSS" in self.state["incidents"] and self.state["healthy_beats"] >= 4:
                    self.delivery("MONITOR_LOSS", "resolved", now)
                if body["primary_ok"]:
                    self.state["primary_bad_since"] = None
                    self.state["primary_good_beats"] += 1
                    if ("PRIMARY_DELIVERY_LOSS" in self.state["incidents"]
                            and self.state["primary_good_beats"] >= 4):
                        self.delivery("PRIMARY_DELIVERY_LOSS", "resolved", now)
                else:
                    self.state["primary_good_beats"] = 0
                    earliest = self.state["primary_bad_since"]
                    self.state["primary_bad_since"] = now if earliest is None else earliest
                    if now - self.state["primary_bad_since"] >= 30 and "PRIMARY_DELIVERY_LOSS" not in self.state["incidents"]:
                        self.delivery("PRIMARY_DELIVERY_LOSS", "firing", now)
            else:
                return 404, {}
            self.ledger.event(now, {"session": sid, "event": path[1:], "primary_ok": body.get("primary_ok")})
            self.save()
            return 200, {"state": "active" if self.state["active"] else "ended"}


def watcher():
    engine = Watcher(Path(os.environ["UC02_DATA"]))

    def check():
        while True:
            engine.tick(time.time())
            time.sleep(1)

    Thread(target=check, daemon=True).start()
    serve(os.environ.get("WATCH_HOST", "127.0.0.1"), int(os.environ.get("WATCH_PORT", "18994")),
          engine.route, secret("UC02_WATCH_TOKEN_FILE"))


if __name__ == "__main__":
    import sys

    {"primary": primary, "watcher": watcher}[sys.argv[1]]()
