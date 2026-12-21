"""Scoped transport helpers exclusively for the loopback UC01 lab registry."""
import argparse
import json
import ssl
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from tools.final import release_gate as gate
from tools.final import release_evidence as evidence


ORIGIN = "https://127.0.0.1:19551"
ENDPOINT = "/v2/uc01-quarantine/fixture"
MEDIA = "application/vnd.oci.image.manifest.v1+json"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(identity, method, path, body=None, media=None):
    gate.require(path.startswith(ENDPOINT + "/"), "REGISTRY_PATH_OUTSIDE_LAB")
    context = ssl.create_default_context(cafile="/opt/uc01-b2-registry/tls.crt")
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
    token = Path(f"/run/{identity}-uc01/token").read_text().strip()
    headers = {"Authorization": f"Bearer {token}", "Accept": MEDIA}
    if media:
        headers["Content-Type"] = media
    return opener.open(Request(ORIGIN + path, data=body, headers=headers, method=method), timeout=15)


def publish(layout, descriptor, decision):
    from datetime import datetime, timezone

    at = datetime.now(timezone.utc).isoformat()
    gate.require(decision["scope"] == gate.LAB_SCOPE and gate.fresh_allow(decision, at),
                 "PUBLISH_REQUIRES_ACTIVE_LAB_ALLOW")
    subject = gate.descriptor_subject(descriptor, "linux", "amd64")
    gate.require(decision["binding"]["subject"] == subject
                 and decision["binding"]["descriptor_hash"] == evidence.canonical_digest(descriptor),
                 "PUBLISH_BINDING_MISMATCH")
    manifest = read_blob(layout, subject["manifest"])
    gate.require(subject["manifest"] == subject["platform"], "PUBLISH_REQUIRES_SINGLE_PLATFORM")
    parsed = gate.read_report(manifest)
    gate.require(parsed["mediaType"] == MEDIA and descriptor["artifact"]["media_type"] == MEDIA,
                 "PUBLISH_MEDIA_MISMATCH")
    for item in [parsed["config"], *parsed["layers"]]:
        digest = item["digest"]
        raw = read_blob(layout, digest)
        gate.require(len(raw) == item["size"], "PUBLISH_BLOB_SIZE_MISMATCH")
        with request("uc01-publisher", "POST", ENDPOINT + "/blobs/uploads/", b"") as response:
            gate.require(response.status == 202, "REGISTRY_UPLOAD_NOT_STARTED")
            location = urlsplit(response.headers["Location"])
        gate.require(location.netloc in ("", "127.0.0.1:19551")
                     and location.path.startswith(ENDPOINT + "/blobs/uploads/"),
                     "REGISTRY_UPLOAD_OUTSIDE_LAB")
        query = location.query + ("&" if location.query else "") + urlencode({"digest": digest})
        with request("uc01-publisher", "PUT", location.path + "?" + query, raw,
                     "application/octet-stream") as response:
            gate.require(response.status == 201 and response.headers["Docker-Content-Digest"] == digest,
                         "REGISTRY_UPLOAD_DIGEST_MISMATCH")
    with request("uc01-publisher", "PUT", ENDPOINT + "/manifests/" + subject["manifest"],
                 manifest, MEDIA) as response:
        gate.require(response.status == 201 and response.headers["Docker-Content-Digest"] == subject["manifest"],
                     "REGISTRY_PUBLISH_DIGEST_MISMATCH")
    return subject["manifest"]


def read_blob(layout, digest):
    import re

    gate.require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest) is not None, "REGISTRY_INVALID_DIGEST")
    raw = (layout / "blobs/sha256" / digest[7:]).read_bytes()
    gate.require(gate.hash_bytes(raw) == digest, "REGISTRY_LOCAL_DIGEST_MISMATCH")
    return raw


def readback(digest):
    import re

    gate.require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest) is not None, "REGISTRY_INVALID_DIGEST")
    with request("uc01-verifier", "GET", ENDPOINT + "/manifests/" + digest) as response:
        raw = response.read(1024 * 1024 + 1)
        gate.require(response.status == 200 and response.headers["Docker-Content-Digest"] == digest
                     and response.headers.get_content_type() == MEDIA and len(raw) <= 1024 * 1024
                     and gate.hash_bytes(raw) == digest, "REGISTRY_READBACK_MISMATCH")
        return raw


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    publisher = subcommands.add_parser("publish")
    publisher.add_argument("layout", type=Path)
    publisher.add_argument("descriptor", type=Path)
    publisher.add_argument("decision", type=Path)
    verifier = subcommands.add_parser("readback")
    verifier.add_argument("digest")
    args = parser.parse_args()
    if args.action == "publish":
        print(publish(args.layout, json.loads(args.descriptor.read_bytes()), json.loads(args.decision.read_bytes())))
    else:
        import sys

        sys.stdout.buffer.write(readback(args.digest))
