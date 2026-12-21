"""Run the UC01 lab Trivy command with bounded timeout and transient retry."""
import argparse
import json
from pathlib import Path
import subprocess
import time

from tools.final import release_gate as gate


SCANNER = "/opt/uc01-b2-scanner/trivy"
CACHE = "/var/lib/uc01-b2-scan/cache"


def collect(layout, *, timeout_fault=False):
    attempts = []
    command = [
        SCANNER, "-c", "", "image", "--input", str(layout), "--cache-dir", CACHE,
        "--skip-db-update", "--skip-java-db-update", "--offline-scan", "--no-progress",
        "--timeout", "40s", "--scanners", "vuln", "--format", "json",
    ]

    def scan():
        began = time.monotonic()
        attempt = {}
        try:
            result = subprocess.run(command, capture_output=True, timeout=0.001 if timeout_fault else 45)
            attempt.update(result="success" if result.returncode == 0 else "permanent",
                           exit_code=result.returncode)
            if result.returncode != 0:
                raise ValueError("scanner command failed")
            gate.read_report(result.stdout)
            return result.stdout
        except subprocess.TimeoutExpired:
            attempt["result"] = "transient_timeout"
            raise gate.ScannerUnavailable() from None
        except (ValueError, OSError):
            attempt["result"] = "permanent"
            raise
        finally:
            attempt["elapsed_seconds"] = time.monotonic() - began
            attempts.append(attempt)

    began = time.monotonic()
    body, reason = gate.collect_scan(scan, lambda: time.sleep(1), time.monotonic)
    return body, reason, {"elapsed_seconds": time.monotonic() - began, "attempts": attempts,
                          "controlled_timeout": timeout_fault}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layout", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--controlled-timeout", action="store_true")
    args = parser.parse_args()
    body, reason, timings = collect(args.layout, timeout_fault=args.controlled_timeout)
    args.output.mkdir(exist_ok=True)
    if body is not None:
        (args.output / "vuln.json").write_bytes(body)
    (args.output / "attempts.json").write_text(json.dumps({**timings, "error": reason}, indent=2) + "\n")
    if reason is not None:
        raise SystemExit(2)
