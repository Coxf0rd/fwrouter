"""Synthetic transport for tests of the real Core receipt and readback boundary."""
import json

from fwrouter_api.db.connection import db_session
from fwrouter_api.services import dataplane_global, native_proof
from fwrouter_api.services.core_intent import read_core_intent_revision


def seed_native_binding(monkeypatch, tmp_path, manifest):
    root = dataplane_global.get_settings().paths.generated_dir / "dataplane"
    assert root.resolve().is_relative_to(tmp_path.resolve())
    root.mkdir(exist_ok=True, parents=True)
    applied = root / "applied-manifest.json"
    nft = root / "applied.nft"
    if not applied.exists() or json.loads(applied.read_bytes()) != manifest:
        applied.write_text(json.dumps(manifest), encoding="utf-8")
    if not nft.exists():
        nft.write_text("table inet fwrouter_v2 {}", encoding="utf-8")
    candidate = tmp_path / "synthetic-core-candidate.nft"
    candidate.write_bytes(nft.read_bytes())
    monkeypatch.setattr(native_proof, "core_native_proof_path", lambda: root / "applied-native-proof.json")
    monkeypatch.setattr(native_proof, "read_live_nft_semantic_sha256", lambda: "a" * 64)
    monkeypatch.setattr(native_proof, "_core_ip_facts", lambda: {"semantic_sha256": "b" * 64, "checks": {}})
    with db_session() as connection:
        revision = read_core_intent_revision(connection)
    assert native_proof.write_core_native_apply_receipt(
        manifest=manifest, core_intent_revision=revision,
        artifact_paths={"candidate_nft_path": candidate, "applied_nft_path": nft, "applied_manifest_path": applied},
    )
    receipt = native_proof._read_core_native_receipt()
    return {key: receipt[key] for key in (
        "candidate_nft_sha256", "applied_manifest_sha256", "native_semantics_sha256", "native_ip_semantics_sha256",
    )}
