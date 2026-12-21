"""Produce a deterministic benign OCI fixture from the pinned Wolfi image."""
import argparse
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path
from xml.etree import ElementTree

BASE = "sha256:61f512761cd07bf508307609981979bfa7888e3b767166a9f6f5e7f1e609b3e0"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def packet(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def blob(layout, expected):
    if re.fullmatch(r"sha256:[a-f0-9]{64}", expected) is None:
        raise ValueError("invalid digest")
    raw = (layout / "blobs/sha256" / expected[7:]).read_bytes()
    if digest(raw) != expected:
        raise ValueError("corrupted blob " + expected)
    return raw


def store(layout, raw):
    checksum = digest(raw)
    (layout / "blobs/sha256" / checksum[7:]).write_bytes(raw)
    return checksum


def build(base, source, revision, output):
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or source != b"UC01 benign release-gate smoke fixture\n":
        raise ValueError("unexpected trusted source")
    layout = output / "image"
    (layout / "blobs/sha256").mkdir(parents=True)
    manifest = json.loads(blob(base, BASE))
    configuration = json.loads(blob(base, manifest["config"]["digest"]))
    for layer in manifest["layers"]:
        store(layout, blob(base, layer["digest"]))
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        entry = tarfile.TarInfo("uc01-fixture.txt")
        entry.mode = 0o444
        entry.size = len(source)
        archive.addfile(entry, io.BytesIO(source))
    raw = stream.getvalue()
    layer_digest = store(layout, raw)
    configuration["rootfs"]["diff_ids"].append(layer_digest)
    configuration.setdefault("config", {}).setdefault("Labels", {})["org.opencontainers.image.revision"] = revision
    configuration.setdefault("history", []).append({"created_by": "uc01 pinned fixture build"})
    config = packet(configuration)
    manifest["config"].update(digest=store(layout, config), size=len(config))
    manifest["layers"].append({"digest": layer_digest, "size": len(raw), "mediaType": LAYER})
    raw_manifest = packet(manifest)
    artifact = store(layout, raw_manifest)
    (layout / "oci-layout").write_bytes(packet({"imageLayoutVersion": "1.0.0"}))
    (layout / "index.json").write_bytes(packet({"schemaVersion": 2, "manifests": [
        {"mediaType": MANIFEST, "digest": artifact, "size": len(raw_manifest),
         "platform": {"os": "linux", "architecture": "amd64"},
         "annotations": {"org.opencontainers.image.ref.name": "fixture"}},
    ]}))

    with tarfile.open(fileobj=io.BytesIO(blob(layout, layer_digest))) as archive:
        payload = archive.extractfile("uc01-fixture.txt").read()
    built_config = json.loads(blob(layout, manifest["config"]["digest"]))
    if (payload != source or built_config["os"] != "linux" or built_config["architecture"] != "amd64"
            or built_config["config"]["Labels"]["org.opencontainers.image.revision"] != revision):
        raise ValueError("fixture output failed linked content/platform/revision check")
    suite = ElementTree.Element("testsuite", tests="1", failures="0", errors="0", name="uc01-fixture")
    ElementTree.SubElement(suite, "testcase", name="validate_built_oci_content_platform_revision")
    junit = ElementTree.tostring(suite, encoding="utf-8")
    (output / "junit.xml").write_bytes(junit)
    (output / "manifest.json").write_bytes(raw_manifest)
    (output / "provenance.json").write_bytes(packet({
        "commit": revision, "base_manifest": BASE, "source_hash": digest(source),
        "manifest": artifact, "platform_manifest": artifact, "junit_hash": digest(junit),
    }))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("base", type=Path)
    cli.add_argument("source", type=Path)
    cli.add_argument("revision")
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    build(args.base, args.source.read_bytes(), args.revision, args.output)
