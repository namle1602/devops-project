"""Run the approved UC02 scenarios against the isolated stack, using wall time."""
import argparse
import datetime
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

COMPOSE = Path(__file__).with_name("compose.yaml")


def request(port, path, body=None, token=None, raw=False):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(f"http://127.0.0.1:{port}{path}",
                  None if body is None else json.dumps(body).encode(), headers)
    with urlopen(req, timeout=6) as response:
        data = response.read()
    return data.decode() if raw else json.loads(data)


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


class Acceptance:
    def __init__(self, runtime, output, kube_host):
        self.runtime, self.output, self.kube_host = runtime, output, kube_host
        self.output.mkdir(parents=True, exist_ok=False)
        self.fixture_token = (runtime / "fixture-token").read_text().strip()
        self.watcher_token = (runtime / "watch-token").read_text().strip()
        self.session = request(18993, "/state")["session"]
        require(self.session.startswith("lab-"), "Live fault scenarios require a lab session")
        require(request(18994, "/state")["session"] == self.session, "Watcher session mismatch")
        self.results = {}
        self.samples = []
        self.seen = set()
        self.stopped = set()

    def save(self, name, payload):
        (self.output / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def trace(self, event, **data):
        with (self.output / "trace.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": time.time(), "event": event, **data}) + "\n")

    def read_samples(self):
        try:
            samples = request(18990, "/samples")
        except (OSError, TimeoutError, URLError):
            return
        for sample in samples.values():
            key = sample["target"], sample["at"]
            if key not in self.seen:
                self.seen.add(key)
                self.samples.append(sample)
                self.trace("sample", **{"sample": sample})

    def window(self, condition, timeout, detail):
        until = time.monotonic() + timeout
        while time.monotonic() <= until:
            self.read_samples()
            value = condition()
            if value:
                return value
            time.sleep(1)
        raise RuntimeError(detail)

    def duration(self, seconds):
        end = time.monotonic() + seconds
        self.window(lambda: time.monotonic() >= end, seconds + 3, "Observation timer interrupted")

    def mode(self, value):
        state = request(18991, "/control", {"mode": value}, self.fixture_token)
        self.trace("fixture", **state)
        return time.time()

    def filtered(self, after, *, target="lab_edge", ok=None):
        return [s for s in self.samples if s["target"] == target and s["at"] >= after
                and (ok is None or s["ok"] == ok)]

    def receipts(self, alert, after=0, phase=None, secondary=False):
        rows = request(18994 if secondary else 18995, "/receipts")
        return [r for r in rows if r["session"] == self.session and r["alert"] == alert
                and r["at"] >= after and (phase is None or phase == r["status"])]

    def wait_receipt(self, alert, after, phase, secondary=False):
        return self.window(lambda: self.receipts(alert, after, phase, secondary), 118,
                           f"No {alert} {phase} receipt")

    def stable(self):
        return self.window(lambda: request(18993, "/state")["tracks"]["lab_edge"]["good"] >= 4,
                           120, "Four fresh healthy samples not observed")

    def inject(self, label):
        now = time.time()
        request(19093, "/api/v2/alerts", [{
            "labels": {"alertname": label, "uc02": "true", "target": "control",
                       "session": self.session, "incident": label + str(int(now))},
            "annotations": {"phase": "open", "good_samples": "0"},
            "startsAt": iso(now), "endsAt": iso(now + 18),
        }], raw=True)
        self.trace("synthetic_delivery_control", label=label)

    def compose(self, command, service):
        subprocess.run(["docker", "compose", "--env-file", str(self.runtime / "session.env"),
                        "-f", str(COMPOSE), command, service], check=True)
        if command == "stop":
            self.stopped.add(service)
        else:
            self.stopped.discard(service)
        self.trace("compose_operation", action=command, service=service)

    def snapshot(self):
        command = ("sudo -n k3s kubectl -n uc02-monitoring-lab get deployment,pods "
                   "-o json")
        # Read-only, exact lab namespace and object selector.
        key = Path.home() / ".ssh" / "vm-k3s_key.pem"
        raw = subprocess.check_output(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                                       "-i", str(key), self.kube_host, command], text=True)
        objects = json.loads(raw)["items"]
        evidence = {}
        for obj in objects:
            meta = obj["metadata"]
            if obj["kind"] == "Pod":
                evidence["pod"] = {"uid": meta["uid"], "name": meta["name"], "ready": any(
                    c["type"] == "Ready" and c["status"] == "True" for c in obj["status"]["conditions"])}
            if obj["kind"] == "Deployment":
                evidence["deployment"] = {"uid": meta["uid"], "generation": meta["generation"],
                                          "ready": obj["status"].get("readyReplicas")}
            if obj["kind"] == "EndpointSlice":
                evidence["endpoint"] = {"name": meta["name"], "ready": any(
                    e["conditions"].get("ready") for e in obj["endpoints"])}
        if "endpoint" not in evidence:
            command = ("sudo -n k3s kubectl -n uc02-monitoring-lab get endpointslices "
                       "-l kubernetes.io/service-name=uc02-fixture -o json")
            raw = subprocess.check_output(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                                           "-i", str(key), self.kube_host, command], text=True)
            evidence["endpoint"] = json.loads(raw)["items"][0]["endpoints"][0]["conditions"]
        self.trace("kubernetes_snapshot", evidence=evidence)
        return evidence

    def b01(self):
        self.mode("healthy")
        control_start = time.time()
        self.inject("UC02_CONTROL")
        self.wait_receipt("UC02_CONTROL", control_start, "firing")
        baseline = time.time()
        self.duration(240)
        good = self.filtered(baseline, ok=True)
        if len(good) < 16:
            self.window(lambda: len(self.filtered(baseline, ok=True)) >= 16, 20, "Insufficient baseline")
        require(not self.filtered(baseline, ok=False), "Baseline contains failures")
        baseline_count = len(self.filtered(baseline, ok=True))
        started = self.mode("once503")
        failures = self.window(lambda: self.filtered(started, ok=False), 24, "One-shot failure not sampled")
        self.duration(75)
        failures = self.filtered(started, ok=False)
        require(len(failures) == 1 and failures[0]["code"] == 503, "Fixture did not yield exactly one 503")
        require(not self.receipts("SERVICE_FAILURE", started), "Transient notification leaked")
        age = time.time() - request(18994, "/state")["last"]
        require(age < 30, "Heartbeat not fresh")
        return {"baseline_seconds": started - baseline, "healthy_samples": baseline_count,
                "failure": failures[0], "visible_service_notifications": 0, "heartbeat_age_s": age}

    def persistent(self, fixture, expected_code, expected_reason=None, pairing=False):
        self.stable()
        before = self.snapshot() if pairing else None
        started = self.mode(fixture)
        bad = self.window(lambda: self.filtered(started, ok=False), 24, "Fault fixture not sampled")[0]
        require(bad["code"] == expected_code, "Fault HTTP code mismatch")
        if expected_reason:
            require(bad["reason"] == expected_reason, f"Wrong predicate: {bad['reason']}")
        fired = self.wait_receipt("SERVICE_FAILURE", started, "firing")
        during = self.snapshot() if pairing else None
        remainder = 180 - (time.time() - bad["at"])
        if remainder > 0:
            self.duration(remainder)
        ended = self.mode("healthy")
        require(len(self.receipts("SERVICE_FAILURE", started, "firing")) == 1, "Duplicate visible FIRING")
        good = self.window(lambda: self.filtered(ended, ok=True), 24, "Recovery not sampled")[0]
        resolved = self.wait_receipt("SERVICE_FAILURE", ended, "resolved")
        require(len(resolved) == 1 and int(resolved[0]["annotation"]["good_samples"]) >= 4,
                "Missing four-sample recovery or duplicate resolved")
        fire_delay, resolve_delay = fired[0]["at"] - bad["at"], resolved[0]["at"] - good["at"]
        require(0 <= fire_delay <= 120 and 0 <= resolve_delay <= 120, "Timing exceeds contract")
        data = {"fixture": fixture, "first_bad": bad, "first_good": good, "firing": fired[0], "resolved": resolved[0],
                "fault_s": ended - bad["at"], "detection_s": fire_delay, "recovery_s": resolve_delay}
        if pairing:
            after = self.snapshot()
            require(before == during == after and during["pod"]["ready"] and during["endpoint"]["ready"],
                    "Fixture Kubernetes identity/Ready changed")
            evidence = self.filtered(started, target="lab_direct", ok=True)
            pairs = [[fail["at"], match["at"]] for fail in self.filtered(started, ok=False) if fail["at"] <= ended
                     for match in evidence if abs(match["at"] - fail["at"]) <= 5]
            require(len(pairs) >= 3, "Missing paired external/direct probes")
            data.update(pairs=pairs, k8s=during)
        return data

    def b04(self):
        self.stable()
        opened = self.mode("app503")
        self.wait_receipt("SERVICE_FAILURE", opened, "firing")
        last_sample = request(18993, "/state")["tracks"]["lab_edge"]["last"]
        self.compose("stop", "probe")
        self.mode("healthy")
        witness = request(18992, "/api/info")
        require(witness["version"] == "uc02-fixture-v1", "Independent direct target not healthy")
        no_data = self.wait_receipt("NO_DATA", last_sample, "firing")[0]
        require(no_data["at"] - last_sample <= 120, "NO_DATA too late")
        self.duration(35)
        require(not self.receipts("SERVICE_FAILURE", opened, "resolved"), "False service recovery while missing data")
        self.compose("start", "probe")
        self.wait_receipt("SERVICE_FAILURE", opened, "resolved")
        self.wait_receipt("NO_DATA", last_sample, "resolved")

        metrics = lambda: request(19093, "/metrics", raw=True)
        def failed_total():
            return sum(float(value) for value in re.findall(
                r"(?m)^alertmanager_notifications_failed_total(?:\{[^\n]*\})? (\S+)", metrics()))
        failures_before = failed_total()
        self.compose("stop", "primary")
        primary_cut = time.time()
        self.inject("UC02_PRIMARY_CUT_CONTROL")
        backup = self.wait_receipt("PRIMARY_DELIVERY_LOSS", primary_cut, "firing", True)[0]
        self.window(lambda: failed_total() > failures_before, 35, "No Alertmanager failed delivery counter")
        failures_after = failed_total()
        self.compose("start", "primary")
        self.wait_receipt("PRIMARY_DELIVERY_LOSS", primary_cut, "resolved", True)

        self.compose("stop", "evaluator")
        last = request(18994, "/state")["last"]
        loss = self.wait_receipt("MONITOR_LOSS", last, "firing", True)[0]
        require(loss["at"] - last <= 120, "MONITOR_LOSS too late")
        require(request(18995, "/health")["status"] == "healthy", "Primary should remain reachable in heartbeat test")
        self.compose("start", "evaluator")
        recovered = self.wait_receipt("MONITOR_LOSS", last, "resolved", True)[0]
        return {"no_data_detection_s": no_data["at"] - last_sample, "no_data": no_data, "last_sample": last_sample,
                "false_resolved": 0, "direct_witness": witness, "primary_loss": backup,
                "primary_loss_detection_s": backup["at"] - primary_cut, "failed_delivery_before": failures_before,
                "failed_delivery_after": failures_after, "monitor_loss": loss, "monitor_loss_detection_s": loss["at"] - last,
                "monitor_recovery": recovered}

    def execute(self, cases):
        self.trace("session", session=self.session, scenarios=cases)
        work = {"B01": self.b01,
                "B02-503": lambda: self.persistent("app503", 503),
                "B02-semantic": lambda: self.persistent("bad_json", 200, "invalid_body"),
                "B03": lambda: self.persistent("proxy502", 502, pairing=True),
                "B04": self.b04}
        try:
            for name in cases:
                print(name + " START", flush=True)
                try:
                    self.results[name] = {"verdict": "PASS", **work[name]()}
                except (RuntimeError, OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
                    self.results[name] = {"verdict": "PARTIAL", "error": str(exc)}
                finally:
                    for service in list(self.stopped):
                        self.compose("start", service)
                    self.mode("healthy")
                self.save("results.json", self.results)
                print(name, self.results[name]["verdict"], flush=True)
        finally:
            for name, port in (("primary", 18995), ("secondary", 18994)):
                for path in ("audit", "receipts"):
                    self.save(f"{name}-{path}.json", [row for row in request(port, "/" + path)
                                                    if row.get("session") == self.session])
        return all(case["verdict"] == "PASS" for case in self.results.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--kube-host", default="azureuser@100.97.32.52")
    parser.add_argument("cases", nargs="*", default=["B01", "B02-503", "B02-semantic", "B03", "B04"])
    args = parser.parse_args()
    if not Acceptance(args.runtime, args.output, args.kube_host).execute(args.cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
