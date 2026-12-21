"""Issue a short-lived kubeconfig for one of the three fixed lab identities."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess

IDENTITIES = {
    "foundation-b1-staging-reader": "foundation-b1-staging",
    "foundation-b1-target-reader": "foundation-b1-target",
    "foundation-b1-target-writer": "foundation-b1-target",
}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("identity", choices=IDENTITIES)
parser.add_argument("--server", required=True)
parser.add_argument("--ca", type=Path, required=True)
parser.add_argument("--out", type=Path, required=True)
args = parser.parse_args()
if not args.server.startswith("https://") or args.out.exists():
    parser.error("Use a verified HTTPS API and a new kubeconfig path")
ca = base64.b64encode(args.ca.read_bytes()).decode("ascii")
identity = args.identity
ns = IDENTITIES[identity]
token = subprocess.check_output(
    ["kubectl", "-n", ns, "create", "token", identity, "--duration=60m"],
    text=True, timeout=30,
).strip()
if not token:
    parser.exit(1, "No token returned")
config = {
    "apiVersion": "v1", "kind": "Config",
    "clusters": [{"name": "lab", "cluster": {"server": args.server, "certificate-authority-data": ca}}],
    "users": [{"name": identity, "user": {"token": token}}],
    "contexts": [{"name": ns, "context": {"cluster": "lab", "user": identity, "namespace": ns}}],
    "current-context": ns,
}
fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w") as output:
    json.dump(config, output)
