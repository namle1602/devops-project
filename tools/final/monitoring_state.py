"""Evaluate ordered fresh samples and transport incident transitions via Alertmanager."""
import json
import os
from pathlib import Path
import re
from threading import Thread
import time
from urllib.request import urlopen

from tools.final.monitoring_http import call, iso, secret, serve


class Track:
    def __init__(self):
        self.last = None
        self.first_bad = None
        self.good = 0
        self.up = None
        self.open = {}
        self.sequence = 0
        self.reason = "waiting"

    def evaluate(self, now, sample, begin):
        changes = []
        fresh = sample and -2 <= now - sample["at"] <= 30
        if fresh and (self.last is None or self.last < sample["at"]):
            contiguous = self.last is None or sample["at"] - self.last <= 18
            self.last = sample["at"]
            self.reason = sample["reason"]
            self.up = sample["ok"]
            if self.up:
                self.good = (self.good if contiguous else 0) + 1
                self.first_bad = None
            else:
                self.good = 0
                if not contiguous or self.first_bad is None:
                    self.first_bad = self.last
        missing = now - (begin if self.last is None else self.last) >= 30
        if missing:
            self.up, self.first_bad, self.good = None, None, 0
        if missing and "NO_DATA" not in self.open:
            changes.append(self.fire("NO_DATA", now))
        if not missing and self.up is False and self.first_bad is not None and now - self.first_bad >= 45:
            if "SERVICE_FAILURE" not in self.open:
                changes.append(self.fire("SERVICE_FAILURE", now))
        if not missing and self.good >= 4:
            for name, number in list(self.open.items()):
                changes.append((name, number, "resolved", self.good))
                self.open.pop(name)
        return changes

    def fire(self, alert, now):
        self.sequence += 1
        number = f"{int(now * 1000)}-{self.sequence}"
        self.open[alert] = number
        return alert, number, "firing", 0


def evaluator_metrics(session, beat, tracks):
    rows = [f'uc02_session_info{{session="{session}"}} 1']
    if beat is not None:
        rows.append(f'uc02_heartbeat_timestamp_seconds{{session="{session}"}} {beat}')
    for name, track in tracks.items():
        for alert in ("SERVICE_FAILURE", "NO_DATA"):
            opened = int(alert in track.open)
            rows.append(f'uc02_incident_open{{target="{name}",alert="{alert}",session="{session}"}} {opened}')
        availability = -1 if track.up is None else int(track.up)
        rows.append(f'uc02_fresh_status{{target="{name}"}} {availability}')
    return "\n".join(rows) + "\n"


def mail_event(original, phase, sample, now):
    """Map a committed incident transition to one Alertmanager email event."""
    labels = original["labels"]
    status = int(sample.get("code", 0)) if sample and (labels["alertname"] != "NO_DATA" or phase == "resolved") else 0
    usable = sample if status else {}
    predicate = usable.get("ok")
    semantic = "PASS" if predicate else (
        "FAIL" if usable.get("reason") in {"invalid_body", "health_contract"} else "UNKNOWN")
    version = usable.get("version", "Unknown")
    event_type = phase.upper()
    return {
        "labels": {**labels, "mail_event": event_type,
                   "environment": "PRODUCTION" if labels["target"] == "production" else "LAB"},
        "annotations": {**original["annotations"], "detected_at": original["startsAt"],
                        "transition_at": iso(now), "http_status": str(status) if status else "Unknown",
                        "semantic_contract": semantic, "release_version": version},
        "startsAt": iso(now),
        "endsAt": iso(now + 300),
    }


EMAIL_REQUEST = re.compile(
    r'(?m)^alertmanager_notification_requests(_failed)?_total\{[^\n]*integration="email"[^\n]*\} (\d+(?:\.0+)?)$'
)


def primary_mail_state(raw, previous):
    """Use completed SMTP attempts. Idle periods and counter resets prove no recovery."""
    values = {bool(failed): int(float(value)) for failed, value in EMAIL_REQUEST.findall(raw)}
    if False not in values or True not in values or values[True] > values[False]:
        raise ValueError("invalid email request counters")
    completed, failed = values[False], values[True]
    successful = completed - failed
    if completed < previous["completed"] or failed < previous["failed"]:
        return {"completed": completed, "failed": failed, "healthy": previous["healthy"]}
    if successful > previous["completed"] - previous["failed"]:
        healthy = True
    elif failed > previous["failed"]:
        healthy = False
    else:
        healthy = previous["healthy"]
    return {"completed": completed, "failed": failed, "healthy": healthy}


def run():
    root = Path(os.environ["UC02_DATA"])
    session = os.environ["UC02_SESSION"]
    probe = "http://probe:8080/samples"
    alertmanager = "http://alertmanager:9093/api/v2/alerts"
    primary = "http://primary:8080/health"
    email_enabled = os.environ.get("UC02_EMAIL") == "1"
    watcher = os.environ["WATCH_URL"]
    token = secret("UC02_WATCH_TOKEN_FILE")
    targets = [x for x in ("lab_edge", "production")
               if os.environ.get("UC02_LAB" if x == "lab_edge" else "UC02_PRODUCTION") == "1"]
    tracks = {x: Track() for x in targets}
    begin, beat, refresh = time.time(), None, 0
    saved = root / f"{session}-state.json"
    trace = root / f"{session}-trace.jsonl"
    outbox = {}
    primary_mail = {"completed": 0, "failed": 0, "healthy": True}
    if saved.exists():
        state = json.loads(saved.read_text())
        for name, data in state["tracks"].items():
            if name in tracks:
                tracks[name].__dict__.update(data)
        outbox.update(state["outbox"])
        primary_mail = state.get("primary_mail", primary_mail)

    def event(data):
        with trace.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": time.time(), **data}) + "\n")

    def preserve():
        scratch = saved.with_suffix(".tmp")
        scratch.write_text(json.dumps({"tracks": {k: vars(v) for k, v in tracks.items()},
                                       "outbox": outbox, "primary_mail": primary_mail}))
        scratch.replace(saved)

    def query(url):
        try:
            code, raw = call(url)
            return json.loads(raw) if code == 200 else {}
        except (OSError, TimeoutError, ValueError):
            return {}

    def publish(now, target, track, alert, number, phase, good, sample=None, transition=False):
        key = f"{target}/{number}"
        outbox[key] = {
            "labels": {"alertname": alert, "uc02": "true", "target": target, "session": session,
                       "incident": target + "-" + number},
            "annotations": {"phase": "recovered" if phase == "resolved" else "open",
                            "good_samples": str(good), "reason": track.reason},
            "startsAt": iso(int(number.split("-")[0]) / 1000),
            "endsAt": iso(now + (0 if phase == "resolved" else 300)),
        }

        if email_enabled and transition:
            outbox[f"{key}/mail/{phase}"] = mail_event(outbox[key], phase, sample, now)

    def primary_available():
        nonlocal primary_mail
        if query(primary).get("status") != "healthy":
            return False
        if not email_enabled:
            return True
        try:
            status, _ = call("http://alertmanager:9093/-/ready")
            if status != 200:
                return False
            # Alertmanager's default /metrics body can exceed the JSON helper's cap.
            with urlopen("http://alertmanager:9093/metrics", timeout=2) as response:
                raw = response.read(262145)
            if len(raw) > 262144:
                return False
            primary_mail = primary_mail_state(raw.decode(), primary_mail)
            return primary_mail["healthy"]
        except (OSError, TimeoutError, ValueError):
            return False

    def watch():
        nonlocal beat
        epoch = time.monotonic()
        active = False
        while True:
            if not active:
                try:
                    code, _ = call(watcher + "/start", {"session": session, "email": email_enabled}, bearer=token)
                    active = code == 200
                except (OSError, TimeoutError, ValueError):
                    pass
            if active:
                try:
                    code, _ = call(watcher + "/heartbeat",
                                   {"session": session, "primary_ok": primary_available()},
                                   bearer=token)
                    if code == 200:
                        beat = time.time()
                    elif code == 409:
                        active = False
                except (OSError, TimeoutError, ValueError):
                    pass
            epoch += 15
            time.sleep(max(1, epoch - time.monotonic()))

    def poll():
        nonlocal refresh
        seen = {}
        while True:
            began = time.monotonic()
            samples = query(probe)
            now = time.time()
            for name, sample in samples.items():
                if seen.get(name) != sample["at"]:
                    event({"event": "sample", **sample})
                    seen[name] = sample["at"]
            for name, track in tracks.items():
                sample = samples.get(name)
                for alert, number, phase, good in track.evaluate(now, sample, begin):
                    publish(now, name, track, alert, number, phase, good, sample, transition=True)
                    event({"event": "transition", "target": name, "alert": alert, "id": number,
                           "status": phase, "good_samples": good, "last_sample": track.last,
                           "first_bad": track.first_bad})
            if now >= refresh:
                refresh = now + 15
                for name, track in tracks.items():
                    for alert, number in track.open.items():
                        publish(now, name, track, alert, number, "firing", 0)
            if outbox:
                preserve()
                try:
                    code, _ = call(alertmanager, list(outbox.values()))
                    if code == 200:
                        outbox.clear()
                except (OSError, TimeoutError, ValueError):
                    pass
            preserve()
            time.sleep(max(0.05, 1 - (time.monotonic() - began)))

    def route(path, body):
        if path == "/metrics":
            return 200, evaluator_metrics(session, beat, tracks)
        if path == "/state":
            return 200, {"session": session, "heartbeat": beat, "tracks": {k: vars(v) for k, v in tracks.items()}}
        return 404, {}

    Thread(target=watch, daemon=True).start()
    Thread(target=poll, daemon=True).start()
    serve("0.0.0.0", 8080, route)


if __name__ == "__main__":
    run()
