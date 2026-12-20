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
apt-get install --no-install-recommends skopeo python3-venv
if ! getent passwd foundation-b1-agent >/dev/null; then
    useradd --system --user-group --create-home --home-dir "$agent_home" \
        --shell /usr/sbin/nologin foundation-b1-agent
fi
test "$(id -Gn foundation-b1-agent)" = foundation-b1-agent
install -d -m 0700 -o foundation-b1-agent -g foundation-b1-agent "$agent_home/work"
install -d -m 0755 /opt/foundation-b1
python3 -m venv /opt/foundation-b1/venv
/opt/foundation-b1/venv/bin/pip install -r "$ci_requirements"
runuser -u foundation-b1-agent -- test ! -r /var/lib/jenkins/config.xml
runuser -u foundation-b1-agent -- test ! -r /home/jenkins-agent
for socket in /var/run/docker.sock /run/containerd/containerd.sock; do
    if test -S "$socket"; then
        runuser -u foundation-b1-agent -- test ! -w "$socket"
    fi
done
/opt/foundation-b1/venv/bin/python -c 'import importlib.metadata as m; print(m.version("jsonschema"))'
skopeo --version
