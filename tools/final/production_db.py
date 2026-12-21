"""Refresh trusted DB repositories and select the newest verified release-gate cache."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from tools.final import release_gate as gate
from tools.final.production_gate import document, put

TRIVY = "/opt/uc01-production/bin/trivy"


def sha_file(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return "sha256:" + checksum.hexdigest()


def choose(config, cache):
    approved = document(config / "policy.json")
    candidates = []
    for repository in approved["database_sources"]:
        try:
            manifest = subprocess.check_output(
                ["/usr/bin/skopeo", "inspect", "--raw", "--no-creds", f"docker://{repository}:2"],
                timeout=20, stderr=subprocess.DEVNULL)
            version = gate.hash_bytes(manifest)
            target = cache / version[7:]
            if not target.exists():
                with tempfile.TemporaryDirectory(prefix="uc01-db-", dir=cache) as directory:
                    temp = Path(directory) / "cache"
                    subprocess.run([TRIVY, "-c", "", "image", "--download-db-only", "--no-progress",
                                    "--db-repository", f"{repository}@{version}", "--cache-dir", str(temp),
                                    "--timeout", "100s"], check=True, timeout=110)
                    (temp / "db-manifest.json").write_bytes(manifest)
                    put(temp / "cache-pin.json", {"data_hash": sha_file(temp / "db/trivy.db"),
                                                 "metadata_hash": sha_file(temp / "db/metadata.json")})
                    temp.rename(target)
            pin = document(target / "cache-pin.json")
            gate.require((target / "db-manifest.json").read_bytes() == manifest
                         and pin["data_hash"] == sha_file(target / "db/trivy.db")
                         and pin["metadata_hash"] == sha_file(target / "db/metadata.json"),
                         "DATABASE_CACHE_INTEGRITY_MISMATCH")
            metadata = document(target / "db/metadata.json")
            gate.require(metadata["Version"] == 2, "DATABASE_SCHEMA_MISMATCH")
            age = (datetime.now(timezone.utc) - gate.date(metadata["UpdatedAt"])).total_seconds()
            gate.require(0 <= age < approved["policy"]["max_database_age_seconds"], "DATABASE_STALE")
            candidates.append((gate.date(metadata["UpdatedAt"]), target,
                               {"repository": repository, "version": version, "updated_at": metadata["UpdatedAt"],
                                "data_hash": pin["data_hash"], "metadata_hash": pin["metadata_hash"]}))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as failure:
            print(f"DB source unavailable or rejected: {repository} ({type(failure).__name__})", file=sys.stderr)
    gate.require(bool(candidates), "DATABASE_UNAVAILABLE_OR_STALE")
    _, path, metadata = max(candidates, key=lambda entry: entry[0])
    return path, metadata


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cache", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.cache.mkdir(mode=0o700, exist_ok=True)
    path, metadata = choose(Path("/etc/uc01-production"), args.cache)
    put(args.output / "database.json", metadata)
    (args.output / "db-manifest.json").write_bytes((path / "db-manifest.json").read_bytes())
    print(path)
