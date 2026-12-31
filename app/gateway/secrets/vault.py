"""单 Gateway writer 的凭据库；密文认证原目标、用途、绑定和修订。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.filesystem import (
    atomic_write_private,
    open_private_file,
    restrict_private_path_access,
)
from app.gateway.secrets.master_key import master_key
from app.schemas.gateway.secrets import (
    CreateSecretRequest,
    ResolvedSecret,
    SecretBindings,
    SecretMetadataDTO,
    SecretUse,
)

VAULT_FORMAT_VERSION: Annotated[int, "backyard.version:gateway.secret-vault"] = 2


class SecretConflictError(ValueError):
    """原修订号已经过期，不能覆盖另一窗口的修改。"""


class _Record(SecretMetadataDTO):
    ciphertext: str = Field(repr=False)

    def metadata(self) -> SecretMetadataDTO:
        return SecretMetadataDTO.model_validate(self.model_dump(exclude={"ciphertext"}))


class _Vault(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = Field(strict=True, ge=VAULT_FORMAT_VERSION, le=VAULT_FORMAT_VERSION)
    items: list[_Record]


class SecretVault:
    def __init__(self, directory: Path, *, gateway_id: str) -> None:
        self.directory = directory
        self.gateway_id = gateway_id
        self._lock = RLock()

    def _read(self) -> _Vault:
        stream = open_private_file(self.directory / "vault.json", missing_ok=True)
        if stream is None:
            return _Vault(version=VAULT_FORMAT_VERSION, items=[])
        with stream:
            return self._parse(stream.read())

    @staticmethod
    def _parse(raw: bytes) -> _Vault:
        try:
            vault = _Vault.model_validate_json(raw)
        except ValidationError:
            raise ValueError("凭据库格式或版本不受支持；请保留原件并核实来源和用途，不能自动改写") from None
        if len({item.id for item in vault.items}) != len(vault.items):
            raise ValueError("凭据库包含重复 ID")
        return vault

    def _prepare_write(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        restrict_private_path_access(self.directory, is_directory=True)

    def _cipher(self, *, create: bool = False):
        from app.runtime.secret_cipher import Fernet

        return Fernet(master_key(self.directory / "master.key", create=create))

    def _write(self, vault: _Vault) -> None:
        atomic_write_private(self.directory / "vault.json", vault.model_dump_json(indent=2).encode(), inherit=True)

    def _context(self, metadata: SecretMetadataDTO) -> bytes:
        return json.dumps([VAULT_FORMAT_VERSION, self.gateway_id, metadata.model_dump(mode="json")],
                          sort_keys=True, separators=(",", ":")).encode() + b"\n"

    def _seal(self, metadata: SecretMetadataDTO, value: str, cipher) -> _Record:
        if metadata.purpose == "website":
            try:
                account = json.loads(value)
            except ValueError:
                raise ValueError("网站凭据要求账号和密码") from None
            if (not isinstance(account, dict) or account.keys() != {"username", "password"}
                    or not all(isinstance(v, str) and v for v in account.values())):
                raise ValueError("网站凭据要求账号和密码")
        ciphertext = cipher.encrypt(self._context(metadata) + value.encode()).decode()
        return _Record(**metadata.model_dump(), ciphertext=ciphertext)

    def _open(self, item: _Record, cipher) -> str:
        from app.runtime.secret_cipher import InvalidToken

        try:
            payload = cipher.decrypt(item.ciphertext.encode())
        except InvalidToken:
            raise PermissionError("凭据密文校验失败，请核实原主密钥与凭据库") from None
        context = self._context(item.metadata())
        if not payload.startswith(context):
            raise PermissionError("凭据密文与所属 Gateway、绑定或修订不一致")
        return payload[len(context):].decode()

    def list(self) -> list[SecretMetadataDTO]:
        with self._lock:
            return [item.metadata() for item in self._read().items]

    def create(self, request: CreateSecretRequest) -> SecretMetadataDTO:
        with self._lock:
            vault = self._read()
            if any(item.id == request.id for item in vault.items):
                raise SecretConflictError("凭据 ID 已存在；请读取原目标元数据，不得重发创建")
            self._prepare_write()
            cipher = self._cipher(create=not (self.directory / "vault.json").exists())
            now = datetime.now(UTC).isoformat()
            metadata = SecretMetadataDTO(**request.model_dump(exclude={"value"}), revision=1, created_at=now, updated_at=now)
            vault.items.append(self._seal(metadata, request.value.get_secret_value(), cipher))
            self._write(vault)
            return metadata

    def update(self, secret_id: str, *, expected_revision: int, name: str, value: str | None,
               replace_bindings: SecretBindings | None = None) -> list[SecretMetadataDTO]:
        with self._lock:
            vault = self._read()
            item = self._find(vault, secret_id, expected_revision)
            if item.purpose in {"mcp_header", "plugin"} and value is not None:
                raise SecretConflictError("固定版本不能原地更换值，请由业务入口新建版本")
            if replace_bindings is not None and item.purpose not in {"model", "proxy"}:
                raise SecretConflictError("不能改变限定用途的绑定，请由业务入口创建新凭据")
            cipher = self._cipher()
            previous = self._open(item, cipher)
            metadata = SecretMetadataDTO.model_validate({
                **item.metadata().model_dump(), "name": name.strip(), "revision": item.revision + 1,
                "updated_at": datetime.now(UTC).isoformat(),
                "bindings": item.bindings if replace_bindings is None else replace_bindings.items,
            })
            vault.items[vault.items.index(item)] = self._seal(metadata, previous if value is None else value, cipher)
            self._prepare_write()
            self._write(vault)
            return [entry.metadata() for entry in vault.items]

    def delete(self, secret_id: str, *, expected_revision: int) -> list[SecretMetadataDTO]:
        with self._lock:
            vault = self._read()
            item = self._find(vault, secret_id, expected_revision)
            if item.purpose in {"mcp_header", "plugin"}:
                raise SecretConflictError("固定版本仍须由所属业务确认活动、候选和恢复引用已结清")
            self._open(item, self._cipher())
            vault.items.remove(item)
            self._prepare_write()
            self._write(vault)
            return [entry.metadata() for entry in vault.items]

    @staticmethod
    def _find(vault: _Vault, secret_id: str, revision: int | None = None) -> _Record:
        item = next((item for item in vault.items if item.id == secret_id), None)
        if item is None:
            raise KeyError(secret_id)
        if revision is not None and item.revision != revision:
            raise SecretConflictError("凭据已被其它操作修改，请重新读取后再操作")
        return item

    def resolve(self, uses: list[SecretUse]) -> dict[str, ResolvedSecret]:
        if not uses:
            return {}
        with self._lock:
            vault = self._read()
            selected: dict[str, _Record] = {}
            for use in uses:
                item = self._find(vault, use.id, use.expected_revision)
                if use.binding not in item.bindings:
                    raise PermissionError("凭据用途或精确目标未获授权")
                selected[item.id] = item
            cipher = self._cipher()
            return {key: ResolvedSecret(revision=item.revision, value=self._open(item, cipher))
                    for key, item in selected.items()}

    def project_plugin_successors(self, replacements: Mapping[SecretUse, SecretUse]) -> tuple[bytes, bytes]:
        """离线换版生成完整密文候选。旧版本仍供原配置历史精确引用。"""
        with self._lock, open_private_file(self.directory / "vault.json") as stream:
            before = stream.read()
            vault = self._parse(before)
            cipher = self._cipher()
            now = datetime.now(UTC).isoformat()
            for old, new in replacements.items():
                item = self._find(vault, old.id, old.expected_revision)
                if (old.binding.purpose != "plugin" or old.binding.target != self.gateway_id
                        or old.id == new.id or old.binding.package_version == new.binding.package_version
                        or item.bindings != (old.binding,)
                        or new.binding != old.binding.model_copy(update={
                            "package_version": new.binding.package_version, "version": new.binding.version,
                        })):
                    raise PermissionError("插件凭据换版改变了原有的精确授权")
                if any(entry.id == new.id for entry in vault.items):
                    raise SecretConflictError("迁移目标凭据已存在，保留原件")
                metadata = SecretMetadataDTO(id=new.id, name=item.name, purpose="plugin", bindings=(new.binding,),
                                             revision=1, created_at=now, updated_at=now)
                vault.items.append(self._seal(metadata, self._open(item, cipher), cipher))
            return before, vault.model_dump_json(indent=2).encode()

    def release_plugin_versions(self, uses: list[SecretUse]) -> list[str]:
        """仅接受原配置 owner 已结清的精确插件版本，重复释放不影响其它记录。"""
        with self._lock:
            vault = self._read()
            by_id = {item.id: item for item in vault.items}
            removed = []
            for use in uses:
                if use.binding.purpose != "plugin":
                    raise PermissionError("只允许结清插件私有版本")
                item = by_id.pop(use.id, None)
                if item is None:
                    continue
                if item.bindings != (use.binding,):
                    raise PermissionError("插件凭据版本不属于申请释放的绑定")
                self._open(item, self._cipher())
                removed.append(item.id)
            if removed:
                self._prepare_write()
                vault.items = list(by_id.values())
                self._write(vault)
            return removed
