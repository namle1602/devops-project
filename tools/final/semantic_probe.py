"""Read-only external and direct semantic probes with explicit sample freshness."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import ssl
from threading import Thread
import time
from urllib.error import URLError

from tools.final.monitoring_http import call, serve


GIT_SHA = re.compile(r"[a-f0-9]{40}")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


def validate_info(data, environment, marker=None):
    return (isinstance(data, dict) and data.get("application") == "devops-release-tracker"
            and data.get("environment") == environment
            and isinstance(data.get("version"), str) and VERSION.fullmatch(data["version"]) is not None
            and isinstance(data.get("commit"), str) and GIT_SHA.fullmatch(data["commit"]) is not None
            and (marker is None or data["commit"] == marker))


def measure(target, origin, environment, marker=None):
    start = time.monotonic()
    status, tls, reason, info = 0, (0 if origin.startswith("https://") else -1), "transport", {}
    try:
        status, payload = call(origin + "/api/info")
        tls = 1 if tls == 0 else tls
        if status != 200:
            reason = "http_" + str(status)
        else:
            reason = "invalid_body"
            data = json.loads(payload)
            if validate_info(data, environment, marker):
                health_status, health_payload = call(origin + "/health")
                if health_status == 200 and json.loads(health_payload) == {"status": "healthy"}:
                    reason, info = "healthy", {"version": data["version"], "commit": data["commit"]}
                else:
                    reason = "health_contract"
    except URLError as fault:
        reason = "tls" if isinstance(fault.reason, ssl.SSLError) else "transport"
        if reason == "tls" and tls != -1:
            tls = 0
    except (ValueError, TimeoutError, OSError):
        pass
    return {"target": target, "at": time.time(), "ok": reason == "healthy", "reason": reason,
            "code": status, "tls": tls, "seconds": time.monotonic() - start, **info}


def metrics(samples):
    output = []
    for sample in samples.values():
        label = '{target="' + sample["target"] + '"}'
        for name, value in {
            "uc02_probe_ok": int(sample["ok"]), "uc02_probe_http_code": sample["code"],
            "uc02_probe_tls": sample["tls"], "uc02_probe_seconds": sample["seconds"],
            "uc02_sample_timestamp_seconds": sample["at"],
        }.items():
            output.append(f"{name}{label} {value}")
        if sample["ok"]:
            output.append('uc02_release_info{target="'+sample["target"]+'",version="'+sample["version"]+
                          '",commit="'+sample["commit"]+'"} 1')
    return "\n".join(output) + "\n"


def main():
    targets = {}
    if os.environ.get("UC02_LAB") == "1":
        marker = "a" * 40
        targets.update(lab_edge=(os.environ["LAB_EDGE"], "lab", marker),
                       lab_direct=(os.environ["LAB_DIRECT"], "lab", marker))
    if os.environ.get("UC02_PRODUCTION") == "1":
        targets["production"] = ("https://xdevopszzz.duckdns.org", "production", None)
    samples = {}

    def poll():
        nonlocal samples
        epoch = time.monotonic()
        with ThreadPoolExecutor(max_workers=3) as workers:
            while True:
                pending = {name: workers.submit(measure, name, *config)
                           for name, config in targets.items()}
                samples = {name: value.result() for name, value in pending.items()}
                epoch += 15
                now = time.monotonic()
                if epoch <= now:
                    epoch = now + 15
                time.sleep(epoch - now)

    def route(path, data):
        if path == "/metrics":
            return 200, metrics(samples)
        if path == "/samples":
            return 200, samples
        return 404, {}

    Thread(target=poll, daemon=True).start()
    serve("0.0.0.0", 8080, route)


if __name__ == "__main__":
    main()
