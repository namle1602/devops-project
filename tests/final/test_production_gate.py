"""Release permits are authenticated, scoped and consumed by one CD run."""
import base64
from datetime import timedelta
from pathlib import Path
import shutil
import subprocess

import pytest

from tools.final import production_gate as prod
from tools.final import release_evidence as evidence
from tools.final import release_gate as gate


@pytest.fixture
def permit(tmp_path):
    if shutil.which(prod.OPENSSL) is None:
        pytest.skip("OpenSSL is needed for the release permit interoperability test")
    subprocess.run([prod.OPENSSL, "genpkey", "-algorithm", "ED25519", "-out",
                    str(tmp_path / "signing-key.pem")], check=True, timeout=10)
    subprocess.run([prod.OPENSSL, "pkey", "-in", str(tmp_path / "signing-key.pem"), "-pubout",
                    "-out", str(tmp_path / "verification-key.pem")], check=True, timeout=10)
    policy = Path(__file__).resolve().parents[2] / "app/security-policy.production.json"
    (tmp_path / "policy.json").write_bytes(policy.read_bytes())
    at = prod.now()
    db = {"version": "sha256:" + "1" * 64, "updated_at": at}
    policy = prod.policy_for(tmp_path, db)
    digest = "sha256:" + "2" * 64
    commit = "3" * 40
    media = "application/vnd.oci.image.manifest.v1+json"
    payload = {
        "schema_version": 1, "scope": gate.PRODUCTION_SCOPE, "outcome": "ALLOW",
        "authorization": {"key": "sha256:" + "4" * 64, "sink": prod.CD_JOB, "at": at,
                          "expires_at": (gate.date(at) + timedelta(seconds=60)).isoformat(),
                          "subject": {"repository": prod.REPOSITORY, "manifest": digest, "platform": digest,
                                      "os": "linux", "architecture": "amd64"}},
        "policy_hash": evidence.canonical_digest(policy), "policy_version": policy["version"],
        "ci": {"job": prod.CI_JOB, "build": 43}, "gate": {"job": prod.GATE_JOB, "build": 1},
        "database": db, "source": commit, "image_tag": "43", "media_type": media,
    }
    envelope = {"payload": payload,
                "signature": base64.b64encode(prod.signature(payload, tmp_path / "signing-key.pem")).decode()}
    request = dict(tag="43", commit=commit, digest=digest, media=media, gate_build=1, job=prod.CD_JOB, at=at)
    return envelope, request


def encode(envelope):
    return base64.b64encode(prod.packet(envelope))


def test_production_permit_rejects_signature_lineage_and_expiry(tmp_path, permit):
    envelope, request = permit
    assert prod.verify(encode(envelope), tmp_path, **request) == envelope["payload"]
    for overrides in ({"tag": "44"}, {"digest": "sha256:" + "0" * 64}, {"gate_build": 2},
                      {"job": "example/other"}):
        with pytest.raises(gate.Rejected, match="PERMIT_RELEASE_BINDING_MISMATCH"):
            prod.verify(encode(envelope), tmp_path, **{**request, **overrides})
    with pytest.raises(gate.Rejected, match="PERMIT_POLICY_OR_FRESHNESS_MISMATCH"):
        prod.verify(encode(envelope), tmp_path,
                    **{**request, "at": envelope["payload"]["authorization"]["expires_at"]})
    envelope["payload"]["scope"] = gate.LAB_SCOPE
    with pytest.raises(gate.Rejected, match="PERMIT_SIGNATURE_INVALID"):
        prod.verify(encode(envelope), tmp_path, **request)


def test_production_permit_is_bound_to_one_cd_build(tmp_path, permit):
    envelope, request = permit
    payload = prod.verify(encode(envelope), tmp_path, **request)
    db = tmp_path / "claims.sqlite"
    with pytest.raises(gate.Rejected, match="PERMIT_ALREADY_CLAIMED"):
        prod.bind_cd(payload, db, 5, register=False)
    prod.bind_cd(payload, db, 5, register=True)
    prod.bind_cd(payload, db, 5, register=False)
    with pytest.raises(gate.Rejected, match="PERMIT_ALREADY_CLAIMED"):
        prod.bind_cd(payload, db, 6, register=True)
