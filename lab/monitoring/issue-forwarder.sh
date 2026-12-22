#!/bin/sh
# Run on vm-k3s as an authorized cluster operator. No credential material goes to stdout.
set -eu
umask 077
[ "$(id -u)" -eq 0 ]
namespace=uc02-monitoring-lab
identity=uc02-forwarder
managed="$(k3s kubectl get ns "$namespace" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}')"
[ "$managed" = uc02 ]
k3s kubectl -n "$namespace" get serviceaccount "$identity" >/dev/null
if ! getent passwd uc02-forwarder >/dev/null; then
    useradd --system --no-create-home --shell /usr/sbin/nologin uc02-forwarder
fi
install -d -o root -g uc02-forwarder -m 0750 /etc/uc02-forwarder
tmp=$(mktemp /etc/uc02-forwarder/kubeconfig.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
ca="$(k3s kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')"
token="$(k3s kubectl -n "$namespace" create token "$identity" --duration=8h)"
[ -n "$token" ] && [ -n "$ca" ]
cat >"$tmp" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: k3s
  cluster:
    server: https://127.0.0.1:6443
    certificate-authority-data: $ca
contexts:
- name: uc02
  context: {cluster: k3s, user: uc02, namespace: $namespace}
current-context: uc02
users:
- name: uc02
  user:
    token: $token
EOF
chown root:uc02-forwarder "$tmp"
chmod 0640 "$tmp"
mv -f -- "$tmp" /etc/uc02-forwarder/kubeconfig
