#!/bin/sh
# Run on vm-jenkins after approval. Never enroll this account as the Main CI agent.
set -eu
test "$(id -u)" -eq 0
test "$(hostname -s)" = vm-jenkins
test "$#" -eq 2
ci_requirements=$1
agent_home=$2
test "$agent_home" = /var/lib/foundation-b1-agent
test -f "$ci_requirements"
NEEDRESTART_MODE=l apt-get install --no-install-recommends skopeo python3-venv
if ! getent passwd foundation-b1-agent >/dev/null; then
    useradd --system --user-group --create-home --home-dir "$agent_home" \
        --shell /usr/sbin/nologin foundation-b1-agent
fi
test "$(id -Gn foundation-b1-agent)" = foundation-b1-agent
install -d -m 0700 -o foundation-b1-agent -g foundation-b1-agent "$agent_home/work"
install -d -m 0755 /opt/foundation-b1
python3 -m venv /opt/foundation-b1/venv
/opt/foundation-b1/venv/bin/pip install -r "$ci_requirements"
install -m 0755 "$(dirname "$0")/verify-isolation.sh" /opt/foundation-b1/verify-isolation
systemd-run --quiet --wait --pipe --collect +    -p User=foundation-b1-agent -p Group=foundation-b1-agent +    -p WorkingDirectory="$agent_home/work" -p NoNewPrivileges=yes +    -p ProtectSystem=strict -p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes +    -p 'InaccessiblePaths=/var/lib/jenkins -/run/docker.sock -/run/containerd/containerd.sock -/run/podman/podman.sock' +    -p ReadWritePaths="$agent_home/work" -p CapabilityBoundingSet= +    -p CPUQuota=80% -p MemoryMax=768M /opt/foundation-b1/verify-isolation
/opt/foundation-b1/venv/bin/python -c 'import importlib.metadata as m; print(m.version("jsonschema"))'
skopeo --version
