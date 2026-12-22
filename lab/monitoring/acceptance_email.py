"""Exercise the approved B5 lab path. Gmail inbox delivery requires operator evidence."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import time
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from acceptance import Acceptance, request, require


def counters():
    raw = request(19093, "/metrics", raw=True)
    counts = {}
    for name in ("notification_requests_total", "notifications_failed_total", "notification_requests_failed_total",
                 "notification_latency_seconds_count"):
        entries = re.findall(rf'(?m)^alertmanager_{name}\{{[^\n]*integration="email"[^\n]*\}} (\S+)', raw)
        counts[name] = sum(float(entry) for entry in entries)
    return counts


def smtp_completed(counts):
    return counts["notification_requests_total"] - counts["notification_requests_failed_total"]


class EmailAcceptance(Acceptance):
    def window(self, condition, timeout, detail):
        def poll():
            try:
                return condition()
            except HTTPError:
                raise
            except (OSError, URLError):
                return None

        return super().window(poll, timeout, detail)

    def lane(self, mode, status, reason=None):
        self.stable()
        before = counters()
        samples = []
        done = Event()

        def observe():
            while not done.is_set():
                try:
                    raw = counters()
                    expression = 'uc02_incident_open{target="lab_edge",alert="SERVICE_FAILURE"}'
                    series = request(19090, "/api/v1/query?query=" + quote(expression))["data"]["result"]
                    observed = {"at": time.time(), **raw,
                                "grafana_incident_series": [item["value"][1] for item in series]}
                    samples.append(observed)
                    self.trace("smtp_observation", **{"observation": observed})
                except (OSError, URLError):
                    pass
                done.wait(2)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(observe)
            try:
                result = self.persistent(mode, status, reason)
                self.window(lambda: smtp_completed(counters()) >= smtp_completed(before) + 2,
                            120, "Missing completed native email notifications")
                self.duration(12)
            finally:
                done.set()
                future.result()
                self.save(f"{mode}-smtp-counters.json", samples)
        after = counters()
        require(smtp_completed(after) - smtp_completed(before) == 2,
                "Unexpected email notification count")
        require(any("1" in row["grafana_incident_series"] for row in samples),
                "The Grafana incident query did not observe an open service incident")
        edges = []
        for i in (1, 2):
            reached = next((j for j, row in enumerate(samples)
                            if smtp_completed(row) >= smtp_completed(before) + i), None)
            require(reached is not None, "Unobserved notification completion")
            edges.append({"observed_after": samples[max(0, reached - 1)]["at"],
                          "observed_by": samples[reached]["at"]})
        result.update(native_email={"before": before, "after": after, "completion_bounds": edges,
                                    "gmail_inbox": "OPERATOR CONFIRMATION PENDING"})
        return result

    def watcher(self, alarm):
        drop_evaluator = alarm == "MONITOR_LOSS"
        self.stable()
        started = time.time()
        self.compose("stop", "alertmanager")
        if drop_evaluator:
            self.compose("stop", "evaluator")
            started = request(18994, "/state")["last"]
        loss = self.wait_receipt(alarm, started, "firing", True)[0]
        require(loss["at"] - started <= 120, "Watcher detection exceeded lab target")
        def sent(phase):
            key = f"{self.session}/{alarm}/{loss['incident']}/{phase}"
            return next((r for r in request(18994, f"/mail-audit?session={self.session}")
                        if r["key"] == key and r["state"] == "accepted" and r["smtp_code"] == 250), None)
        firing = self.window(lambda: sent("firing"), 110, "Watcher did not obtain SMTP acceptance while Windows senders were stopped")
        self.compose("start", "alertmanager")
        if drop_evaluator:
            self.compose("start", "evaluator")
        clear = self.wait_receipt(alarm, loss["at"], "resolved", True)[0]
        recovery = self.window(lambda: sent("resolved"), 100, "Watcher resolved email SMTP receipt missing")
        return {"observation_start": started, "firing": loss, "resolved": clear, "smtp": [firing, recovery],
                "gmail_inbox": "OPERATOR CONFIRMATION PENDING"}

    def run_email(self):
        require(request(18994, "/state").get("email") is True, "Watcher email mode is not active")
        self.mode("healthy")
        try:
            self.stable()
            baseline = counters()
            start = time.time()
            self.duration(60)
            require(counters() == baseline and not self.receipts("SERVICE_FAILURE", start),
                    "Unexpected alert during healthy baseline")
            self.results["E01"] = {"verdict": "PASS", "baseline_s": time.time() - start,
                                   "email_attempts": 0, "after": counters()}
            self.save("results.json", self.results)
            for name, mode, status, reason in (("E02", "app503", 503, "http_503"),
                                                ("E03", "bad_json", 200, "invalid_body")):
                print(name + " START", flush=True)
                self.results[name] = {"verdict": "SMTP ACCEPTANCE EVIDENCE", **self.lane(mode, status, reason)}
                self.save("results.json", self.results)
                print(name + " observed", flush=True)
            print("E06 START", flush=True)
            self.results["E06"] = {}
            for alarm in ("PRIMARY_DELIVERY_LOSS", "MONITOR_LOSS"):
                self.results["E06"][alarm] = {"verdict": "SMTP ACCEPTANCE EVIDENCE", **self.watcher(alarm)}
                self.save("results.json", self.results)
            print("E06 observed", flush=True)
        finally:
            for service in self.stopped.copy():
                self.compose("start", service)
            self.mode("healthy")
            for label, port, endpoint in (
                ("primary", 18995, "receipts"), ("secondary", 18994, "receipts"),
                ("watcher-smtp", 18994, "mail-audit")
            ):
                self.save(label + ".json", request(port, f"/{endpoint}?session={self.session}"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    EmailAcceptance(args.runtime, args.output, "azureuser@100.97.32.52").run_email()
