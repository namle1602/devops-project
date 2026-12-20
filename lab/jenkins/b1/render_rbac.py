"""Emit isolated Batch 1 runtime fixtures and namespaced RBAC. No API calls."""
import json

STAGING = "foundation-b1-staging"
TARGET = "foundation-b1-target"
IMAGE = "ghcr.io/namle1602/devops-flask-app@sha256:94456874c6b2af09d9f2db170071225e27becea8f39b894a00922400b20c9e7a"
NAME = "flask-deployment"


def resource(api, kind, name, namespace=None, **fields):
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def identity(namespace, name, rules):
    api = "rbac.authorization.k8s.io/v1"
    return [
        resource("v1", "ServiceAccount", name, namespace, automountServiceAccountToken=False),
        resource(api, "Role", name, namespace, rules=rules),
        resource(api, "RoleBinding", name, namespace,
                 roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name},
                 subjects=[{"kind": "ServiceAccount", "name": name, "namespace": namespace}]),
    ]


def fixture(namespace):
    labels = {"app": "flask-app"}
    deployment = resource("apps/v1", "Deployment", NAME, namespace, spec={
        "replicas": 1, "selector": {"matchLabels": labels}, "template": {
            "metadata": {"labels": labels, "annotations": {
                "devops.example.com/release-id": "b1-fixture-" + namespace,
            }},
            "spec": {
                "automountServiceAccountToken": False,
                "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [{"name": "flask-app", "image": IMAGE, "imagePullPolicy": "IfNotPresent",
                                "ports": [{"containerPort": 5000}],
                                "env": [{"name": "APP_ENV", "value": "staging"},
                                        {"name": "APP_VERSION", "value": "36"}],
                                "securityContext": {"allowPrivilegeEscalation": False,
                                                    "runAsNonRoot": True, "runAsUser": 10001,
                                                    "capabilities": {"drop": ["ALL"]}},
                                "readinessProbe": {"httpGet": {"path": "/health", "port": 5000}}}],
            },
        },
    })
    service = resource("v1", "Service", "flask-service", namespace, spec={
        "selector": labels, "ports": [{"port": 80, "targetPort": 5000}],
    })
    return [deployment, service]


def network_boundary(namespace):
    return resource("networking.k8s.io/v1", "NetworkPolicy", "b1-isolation", namespace, spec={
        "podSelector": {},
        "policyTypes": ["Ingress", "Egress"],
        "ingress": [{"from": [{"podSelector": {}}]}],
        "egress": [{"to": [{"podSelector": {}}]},
                   {"to": [{"namespaceSelector": {"matchLabels": {
                       "kubernetes.io/metadata.name": "kube-system",
                   }}, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}],
    })


def main():
    read = [
        {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [NAME], "verbs": ["get"]},
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
    ]
    patch = {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [NAME], "verbs": ["patch"]}
    watch = {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [NAME],
             "verbs": ["list", "watch"]}
    exec_rule = {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"]}
    resources = [resource("v1", "Namespace", ns) for ns in (STAGING, TARGET)]
    for ns in (STAGING, TARGET):
        resources.append(network_boundary(ns))
        resources.extend(fixture(ns))
    resources.extend(identity(STAGING, "foundation-b1-staging-reader", [*read, exec_rule]))
    resources.extend(identity(TARGET, "foundation-b1-target-reader", read))
    resources.extend(identity(TARGET, "foundation-b1-target-writer", [*read, patch, watch]))
    print(json.dumps({"apiVersion": "v1", "kind": "List", "items": resources}, indent=2))


if __name__ == "__main__":
    main()
