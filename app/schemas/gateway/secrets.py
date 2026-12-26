"""Gateway 凭据元数据与精确使用目标；普通响应永不携带密钥值。"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    model_validator,
)

from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId

SecretId = Annotated[str, StringConstraints(pattern=r"^sec_[0-9a-f]{32}$")]
SecretPurpose = Literal["model", "proxy", "mcp_header", "plugin", "website"]
_Name = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")]
_Field = Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"\S")]


class _SecretDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class SecretBinding(_SecretDTO):
    purpose: SecretPurpose
    target: _Field
    provider_id: _Field | None = None
    username: _Field | None = None
    workspace_id: CanonicalWorkspaceId | None = None
    server_id: _Field | None = None
    header_name: _Field | None = None
    version: _Field | None = None
    layer: _Field | None = None
    package_id: _Field | None = None
    plugin_id: _Field | None = None
    parameter: _Field | None = None
    package_version: _Field | None = None

    @model_validator(mode="after")
    def check_binding(self) -> Self:
        expected = {
            "model": {"provider_id"},
            "proxy": {"username"},
            "mcp_header": {"workspace_id", "server_id", "header_name", "version"},
            "plugin": {"layer", "package_id", "plugin_id", "parameter", "package_version", "version"},
            "website": {"workspace_id"},
        }[self.purpose]
        if self.purpose == "plugin" and self.workspace_id is not None:
            expected.add("workspace_id")
        if self.model_dump(exclude_none=True).keys() - {"purpose", "target"} != expected:
            raise ValueError("凭据用途与绑定字段不匹配")
        if self.purpose != "plugin":
            url = urlsplit(self.target)
            if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or "#" in self.target or self.target != self.target.strip()
                    or (self.purpose != "mcp_header" and "?" in self.target)):
                raise ValueError("凭据绑定要求不含秘密的精确 HTTP(S) 目标")
            if self.purpose == "website" and self.target != f"https://{url.netloc}":
                raise ValueError("网站凭据只能绑定精确 HTTPS 来源")
        return self


class SecretBindings(_SecretDTO):
    items: tuple[SecretBinding, ...] = Field(default=(), max_length=256)


class _SecretIdentity(_SecretDTO):
    id: SecretId
    name: _Name
    purpose: SecretPurpose
    bindings: tuple[SecretBinding, ...] = Field(max_length=256)

    @model_validator(mode="after")
    def check_bindings(self) -> Self:
        if len(set(self.bindings)) != len(self.bindings) or any(b.purpose != self.purpose for b in self.bindings):
            raise ValueError("绑定重复或与凭据用途不符")
        if self.purpose in {"mcp_header", "plugin", "website"} and len(self.bindings) != 1:
            raise ValueError("限定用途的凭据要求唯一精确绑定")
        if self.purpose in {"mcp_header", "plugin"} and self.id != f"sec_{self.bindings[0].version}":
            raise ValueError("凭据 ID 与不可变版本不符")
        return self


class SecretMetadataDTO(_SecretIdentity):
    revision: int = Field(ge=1)
    created_at: str
    updated_at: str


class GatewaySecretsDTO(_SecretDTO):
    gateway_id: str
    items: list[SecretMetadataDTO]


class GatewaySecretDTO(_SecretDTO):
    gateway_id: str
    item: SecretMetadataDTO


class CreateSecretRequest(_SecretIdentity):
    value: SecretStr = Field(min_length=1, max_length=65536)


class CreateBoundSecretRequest(CreateSecretRequest):
    gateway_id: CanonicalGatewayId


class UpdateSecretRequest(_SecretDTO):
    expected_revision: int = Field(ge=1)
    name: _Name
    value: SecretStr | None = Field(default=None, min_length=1, max_length=65536)
    replace_bindings: SecretBindings | None = None


class SecretUse(_SecretDTO):
    id: SecretId
    binding: SecretBinding
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_website_revision(self) -> Self:
        if self.binding.purpose == "website" and self.expected_revision is None:
            raise ValueError("网站填充要求用户确认时的精确凭据修订")
        return self


class ResolveSecretsRequest(_SecretDTO):
    gateway_id: CanonicalGatewayId
    uses: list[SecretUse] = Field(min_length=1, max_length=256)


class ResolvedSecret(_SecretDTO):
    revision: int = Field(ge=1)
    value: SecretStr
