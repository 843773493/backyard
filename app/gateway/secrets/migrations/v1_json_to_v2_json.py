"""将 1.0.23 Insiders 的命名密钥绑定到原 Gateway 和已经证明的使用目标。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import portalocker
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.core.filesystem import atomic_write_private, open_private_file
from app.core.identifier import validate_gateway_id
from app.gateway.secrets.vault import VAULT_FORMAT_VERSION, SecretVault, _Vault
from app.schemas.gateway.secrets import (
    SecretBinding,
    SecretId,
    SecretMetadataDTO,
    SecretUse,
)

SOURCE_COMMIT = "d35ea6a012424ce71014b0a1d14e5f67af5f8fe0"


@dataclass(frozen=True, slots=True)
class VaultEvidence:
    gateway_id: str
    source_commit: str
    uses: tuple[SecretUse, ...]


class _LegacyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    id: SecretId
    name: str = Field(min_length=1, max_length=128, pattern=r"\S")
    revision: int = Field(ge=1)
    created_at: str
    updated_at: str
    ciphertext: str = Field(repr=False)


class _LegacyVault(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    version: int = Field(ge=1, le=1)
    items: list[_LegacyRecord]


_FORMATS = TypeAdapter(_LegacyVault | _Vault)


def _read(path: Path) -> bytes | None:
    stream = open_private_file(path, missing_ok=True)
    if stream is None:
        return None
    with stream:
        return stream.read()


def _parse(raw: bytes) -> _LegacyVault | _Vault:
    try:
        vault = _FORMATS.validate_json(raw)
    except ValidationError:
        raise ValueError("凭据库格式或版本不受支持，保留原件；请核实来源版本") from None
    if len({item.id for item in vault.items}) != len(vault.items):
        raise ValueError("凭据库包含重复 ID，保留原件")
    return vault


def secret_vault_version(gateway_root: Path) -> int | None:
    raw = _read(gateway_root / "credentials/secrets/vault.json")
    return None if raw is None else _parse(raw).version


def _convert(owner: SecretVault, source: _LegacyVault, evidence: VaultEvidence) -> _Vault:
    from app.runtime.secret_cipher import InvalidToken

    if evidence.source_commit != SOURCE_COMMIT:
        raise ValueError("凭据库迁移仅支持已核实的 1.0.23 Insiders 来源，保留原件")
    cipher = owner._cipher()
    by_id = {record.id: record for record in source.items}
    bindings: dict[str, dict[SecretBinding, None]] = {}
    for use in evidence.uses:
        record = by_id.get(use.id)
        if record is None or use.expected_revision not in (None, record.revision):
            raise ValueError(f"凭据 {use.id} 缺失或修订与原配置不一致，保留原件")
        if use.binding.purpose not in {"model", "proxy"}:
            raise ValueError(f"凭据 {use.id} 的用途不属于 1.0.23 Insiders 命名密钥库，保留原件")
        bindings.setdefault(use.id, {})[use.binding] = None

    result = _Vault(version=VAULT_FORMAT_VERSION, items=[])
    for record in source.items:
        targets = tuple(bindings.get(record.id, {}))
        if len({binding.purpose for binding in targets}) > 1:
            raise ValueError(f"凭据 {record.id} 同时用于模型和代理，请在原版本拆分绑定，保留原件")
        try:
            value = cipher.decrypt(record.ciphertext.encode()).decode()
        except (InvalidToken, UnicodeDecodeError):
            raise PermissionError("旧凭据密文校验失败，请核实原主密钥与凭据库") from None
        if not 1 <= len(value) <= 65536:
            raise ValueError("旧凭据值长度不符合来源合同，保留原件")
        if not targets:
            # 原密文留在完整备份中。没有用途证明的凭据不获得新版运行授权。
            continue
        metadata = SecretMetadataDTO(
            **record.model_dump(exclude={"ciphertext"}), purpose=targets[0].purpose, bindings=targets,
        )
        sealed = owner._seal(metadata, value, cipher)
        if owner._open(sealed, cipher) != value:
            raise RuntimeError("凭据重新封装校验失败，保留原件")
        result.items.append(sealed)
    return result


# backyard.migrations:gateway.secret-vault:1:2
# backyard.plan:gateway-secret-vault
# backyard.source:SOURCE_COMMIT
def migrate_secret_vault(
    *, gateway_root: Path, preview: bool, evidence: Callable[[], VaultEvidence],
) -> dict[str, object] | None:
    """只在离线维护中迁移。备份原密文，单文件原子替换即为提交点。"""
    path = gateway_root / "credentials/secrets/vault.json"
    raw = _read(path)
    if raw is None or isinstance(source := _parse(raw), _Vault):
        return None
    proof = evidence()
    owner = SecretVault(path.parent, gateway_id=validate_gateway_id(proof.gateway_id))
    backup = path.with_name("vault.v1.json.bak")
    previous = _read(backup)
    if previous is not None and previous != raw:
        raise ValueError("现有凭据备份与原件不符，请核实恢复来源，不覆盖备份")
    report = {"current_version": 1, "target_version": VAULT_FORMAT_VERSION, "backup": str(backup)}
    if preview:
        target = _convert(owner, source, proof)
        report["retained_in_backup"] = len(source.items) - len(target.items)
        return report

    with portalocker.Lock(path.with_suffix(".lock"), mode="a+b", timeout=10):
        if evidence() != proof or _read(path) != raw:
            raise RuntimeError("凭据库、来源或绑定在预检后发生变化，请重新预检")
        target = _convert(owner, source, proof)
        report["retained_in_backup"] = len(source.items) - len(target.items)
        owner._prepare_write()
        if previous is None:
            atomic_write_private(backup, raw, exclusive=True)
        if _read(backup) != raw:
            raise RuntimeError("凭据库备份校验失败，保留原件")
        owner._write(target)
        if owner._read() != target:
            raise RuntimeError(f"凭据库发布校验失败，请核实受保护备份 {backup}")
    return report
