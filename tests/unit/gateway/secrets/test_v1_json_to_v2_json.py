"""仅使用 1.0.23 Insiders 已核实的密文结构和合成值。"""

import json
from dataclasses import replace
from pathlib import Path

import portalocker
import pytest

from app.core.filesystem import atomic_write_private, open_private_file
from app.gateway.secrets.migrations.v1_json_to_v2_json import (
    VaultEvidence,
    migrate_secret_vault,
    secret_vault_version,
)
from app.gateway.secrets.vault import SecretVault
from app.runtime.secret_cipher import Fernet
from app.schemas.gateway.secrets import SecretBinding, SecretUse

MODEL = SecretUse(id="sec_" + "1" * 32, binding=SecretBinding(
    purpose="model", provider_id="p", target="https://models.example/v1",
))
PROXY = SecretUse(id="sec_" + "2" * 32, binding=SecretBinding(
    purpose="proxy", target="http://proxy.example:8080", username="local",
))
SECOND_MODEL = SecretUse(id=MODEL.id, binding=SecretBinding(
    purpose="model", provider_id="second", target="https://other.example/v1",
))
PROOF = VaultEvidence(
    gateway_id="gateway_" + "3" * 32, source_commit="d35ea6a012424ce71014b0a1d14e5f67af5f8fe0",
    uses=(MODEL, PROXY, MODEL, SECOND_MODEL),
)


@pytest.fixture
def original(tmp_path: Path) -> Path:
    directory = tmp_path / "credentials/secrets"
    key = Fernet.generate_key()
    atomic_write_private(directory / "master.key", key)
    cipher = Fernet(key)
    items = [
        {"id": use.id, "name": "同名", "revision": 3, "created_at": "2026-12-01T00:00:00+00:00",
         "updated_at": "2026-12-02T00:00:00+00:00", "ciphertext": cipher.encrypt(value).decode()}
        for use, value in [(MODEL, b"model-secret"), (PROXY, b"proxy-secret")]
    ]
    path = directory / "vault.json"
    atomic_write_private(path, json.dumps({"version": 1, "items": items}, indent=2))
    return path


def _snapshot(directory: Path):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.iterdir()}


def test_preview_and_reentrant_commit(tmp_path: Path, original: Path, monkeypatch: pytest.MonkeyPatch):
    baseline = _snapshot(original.parent)
    assert secret_vault_version(tmp_path) == 1
    report = migrate_secret_vault(gateway_root=tmp_path, preview=True, evidence=lambda: PROOF)
    assert report and _snapshot(original.parent) == baseline
    assert "model-secret" not in str(report)

    def interrupt(*args):
        raise OSError("发布中断")

    with monkeypatch.context() as scoped:
        scoped.setattr(SecretVault, "_write", interrupt)
        with pytest.raises(OSError, match="发布中断"):
            migrate_secret_vault(gateway_root=tmp_path, preview=False, evidence=lambda: PROOF)
    backup = Path(str(report["backup"]))
    with open_private_file(backup) as stream:
        assert stream.read() == original.read_bytes() == baseline["vault.json"][1]
    saved = backup.stat().st_mtime_ns
    assert migrate_secret_vault(gateway_root=tmp_path, preview=False, evidence=lambda: PROOF) == report
    assert backup.stat().st_mtime_ns == saved
    assert secret_vault_version(tmp_path) == 2
    owner = SecretVault(original.parent, gateway_id=PROOF.gateway_id)
    metadata = owner.list()
    assert [m.bindings for m in metadata] == [(MODEL.binding, SECOND_MODEL.binding), (PROXY.binding,)]
    for old, new in zip(json.loads(backup.read_bytes())["items"], metadata, strict=True):
        old.pop("ciphertext")
        assert new.model_dump(exclude={"bindings", "purpose"}) == old
    resolved = owner.resolve([MODEL, PROXY])
    assert resolved[MODEL.id].value.get_secret_value() == "model-secret"
    assert resolved[PROXY.id].value.get_secret_value() == "proxy-secret"
    with pytest.raises(PermissionError, match="授权"):
        owner.resolve([SecretUse(id=MODEL.id, binding=PROXY.binding)])
    with pytest.raises(PermissionError, match="Gateway"):
        SecretVault(original.parent, gateway_id="gateway_" + "4" * 32).resolve([MODEL])
    after = _snapshot(original.parent)
    assert all(b"model-secret" not in raw and b"proxy-secret" not in raw for _, raw in after.values())
    assert migrate_secret_vault(gateway_root=tmp_path, preview=False, evidence=lambda: pytest.fail()) is None
    assert _snapshot(original.parent) == after


def test_unbound_credentials_are_kept_only_in_verified_backup(tmp_path: Path, original: Path):
    baseline = _snapshot(original.parent)
    proof = replace(PROOF, uses=(PROXY,))
    preview = migrate_secret_vault(gateway_root=tmp_path, preview=True, evidence=lambda: proof)
    assert preview and preview["retained_in_backup"] == 1
    assert _snapshot(original.parent) == baseline
    assert migrate_secret_vault(gateway_root=tmp_path, preview=False, evidence=lambda: proof) == preview
    with open_private_file(Path(str(preview["backup"]))) as stream:
        assert stream.read() == baseline["vault.json"][1]
    owner = SecretVault(original.parent, gateway_id=PROOF.gateway_id)
    assert [metadata.id for metadata in owner.list()] == [PROXY.id]
    assert owner.resolve([PROXY])[PROXY.id].value.get_secret_value() == "proxy-secret"


@pytest.mark.parametrize(("proof", "message"), [
    (replace(PROOF, source_commit="unknown"), "1.0.23"),
    (replace(PROOF, uses=(*PROOF.uses, SecretUse(id=MODEL.id, binding=PROXY.binding))), "同时用于"),
    (replace(PROOF, uses=(PROXY, SecretUse(id=MODEL.id, binding=MODEL.binding, expected_revision=5))), "修订"),
    (replace(PROOF, uses=(PROXY, SecretUse(
        id=MODEL.id, binding=SecretBinding(purpose="mcp_header", target="https://mcp.example/",
            workspace_id="019b4320-3f6b-7b56-b83a-3fa31cc2a71f", server_id="service",
            header_name="Authorization", version=MODEL.id[4:]),
    ))), "不属于"),
])
def test_unproven_bindings_keep_original(tmp_path: Path, original: Path, proof: VaultEvidence, message: str):
    before = _snapshot(original.parent)
    with pytest.raises(ValueError, match=message):
        migrate_secret_vault(gateway_root=tmp_path, preview=True, evidence=lambda: proof)
    assert _snapshot(original.parent) == before


@pytest.mark.parametrize("failure", ["missing", "wrong", "version", "backup"])
def test_unusable_sources_are_not_replaced(tmp_path: Path, original: Path, failure: str):
    key = original.with_name("master.key")
    if failure == "missing":
        key.unlink()
    elif failure == "wrong":
        atomic_write_private(key, Fernet.generate_key())
    elif failure == "version":
        atomic_write_private(original, '{"version":123,"items":[]}')
    else:
        atomic_write_private(original.with_name("vault.v1.json.bak"), b"different")
    before = _snapshot(original.parent)
    with pytest.raises((RuntimeError, PermissionError, ValueError), match="主密钥|版本不受支持|备份"):
        migrate_secret_vault(gateway_root=tmp_path, preview=True, evidence=lambda: PROOF)
    assert _snapshot(original.parent) == before


@pytest.mark.parametrize("changed", ["source", "proof"])
def test_locked_recheck_prevents_stale_publish(tmp_path: Path, original: Path, changed: str):
    calls = 0
    initial = original.read_bytes()

    def evidence():
        nonlocal calls
        calls += 1
        if calls == 2:
            with original.with_suffix(".lock").open("r+b") as stream, pytest.raises(portalocker.LockException):
                portalocker.lock(stream, portalocker.LOCK_EX | portalocker.LOCK_NB)
            if changed == "source":
                atomic_write_private(original, initial + b"\n")
            else:
                return replace(PROOF, uses=(PROXY,))
        return PROOF

    with pytest.raises(RuntimeError, match="重新预检"):
        migrate_secret_vault(gateway_root=tmp_path, preview=False, evidence=evidence)
    assert not original.with_name("vault.v1.json.bak").exists()
    assert original.read_bytes() == (initial + b"\n" if changed == "source" else initial)
