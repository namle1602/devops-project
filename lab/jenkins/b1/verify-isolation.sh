#!/bin/sh
set -eu
test "$(id -un)" = foundation-b1-agent
test "$(id -Gn)" = foundation-b1-agent
test ! -r /var/lib/jenkins
test ! -r /var/lib/jenkins/config.xml
test ! -r /var/lib/jenkins/credentials.xml
test ! -x /home/jenkins-agent
for path in /run/docker.sock /run/containerd/containerd.sock /run/podman/podman.sock; do
    test ! -r "$path"
    test ! -w "$path"
done
if sudo -n id -u >/dev/null 2>&1; then
    exit 1
fi
/opt/foundation-b1/venv/bin/python - <<'PY'
import os
from pathlib import Path

for path in ("/var/lib/jenkins/config.xml", "/var/lib/jenkins/credentials.xml",
             "/home/jenkins-agent", "/run/docker.sock", "/run/containerd/containerd.sock",
             "/run/podman/podman.sock"):
    if any(os.access(path, mode) for mode in (os.R_OK, os.W_OK)):
        raise SystemExit(f"Child process can access {path}")
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
if status["NoNewPrivs"].strip() != "1" or int(status["CapEff"], 16):
    raise SystemExit("Child process lacks the required privilege restrictions")
print("SANDBOX_PARENT_CHILD_PASS")
PY
