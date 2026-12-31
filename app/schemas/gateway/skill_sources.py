"""Gateway 自有 Skill 原始来源快照；不携带宿主路径或凭据。"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer

from app.core.resource_uri import parse_resource_uri
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.service_plugin import PluginToolBinding

logger = logging.getLogger(__name__)


def _require_skill_document_uri(uri: str) -> str:
    try:
        parsed = parse_resource_uri(uri)
        if parsed.kind != "skills" or len(parsed.tail_segments) != 2 or parsed.tail_segments[1] != "SKILL.md":
            raise ValueError("Skill 来源引用必须指向 skills 资源的 SKILL.md")
    except ValueError:
        # 非法原值只留原始诊断；普通响应拒绝发布，不修补来源地址。
        logger.exception("Skill 来源 URI 合同错误: uri=%r", uri)
        raise
    return uri


_SkillDocumentURI = Annotated[
    str, AfterValidator(_require_skill_document_uri), PlainSerializer(_require_skill_document_uri),
]
_PublicationCursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}:[1-9][0-9]{0,19}$")]


class PluginSkillSourceDTO(BaseModel):
    """包来源与运行实例分离；读取不依赖进程存活。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    package_id: str
    plugin_id: str
    package_version: str
    package_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    contribution_id: str
    workspace_id: CanonicalWorkspaceId | None = None
    tool_bindings: list[PluginToolBinding] = Field(default_factory=list)

    @property
    def binding_revision(self) -> str:
        return f"{self.package_version}@sha256:{self.package_digest}"


class GatewaySkillSourceEntryDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str = Field(min_length=1)
    entry_identity: str
    source_id: str
    display_uri: _SkillDocumentURI
    revision: str | None
    byte_length: int = Field(ge=0)
    content: str
    available: bool
    error_code: Literal["source-unavailable"] | None = None
    layer: Literal["gateway", "network"] = "gateway"
    priority: int = Field(default=0, strict=True)
    plugin: PluginSkillSourceDTO | None = None


class PublishedPluginDTO(BaseModel):
    """已发布插件身份。目标由所在认证快照限定。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    package_id: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)
    package_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    name: str = Field(min_length=1)
    scope: Literal["gateway", "workspace"]


class GatewaySkillSourcesDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    gateway_id: str
    workspace_id: str
    user_gateway_id: str | None = None
    user_binding_cursor: _PublicationCursor | None = None
    revision: str
    entries: tuple[GatewaySkillSourceEntryDTO, ...]
    plugins: tuple[PublishedPluginDTO, ...] = ()
    available: bool
    error_code: Literal["source-unavailable"] | None = None


class GatewayUserSkillsDTO(BaseModel):
    """只包含来源端自有用户文件，独立于它的消费设置、插件和网络来源。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    gateway_id: str
    revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    entries: tuple[GatewaySkillSourceEntryDTO, ...]
    available: bool
    error_code: Literal["source-unavailable"] | None = None


class GatewaySkillSourceMetadataDTO(BaseModel):
    """资源发现沿原已发布来源投影，不包含正文或私有获取配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    display_uri: _SkillDocumentURI
    available: bool
    error_code: Literal["source-unavailable"] | None = None
    layer: Literal["gateway", "network"]
    priority: int
    plugin: PluginSkillSourceDTO | None = None


class GatewaySkillSourcesMetadataDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: str
    workspace_id: str
    revision: str
    entries: tuple[GatewaySkillSourceMetadataDTO, ...]
    available: bool
    error_code: Literal["source-unavailable"] | None = None


class GatewaySkillPublicationRequest(BaseModel):
    """游标仅标识观察位置；重启或缺口都回到同一个快照接口对账。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    after_cursor: _PublicationCursor | None = None
    wait_ms: int = Field(default=4000, strict=True, ge=1, le=4000)
    binding_only: bool = Field(default=False, strict=True)


class GatewayUserSkillPublicationDTO(BaseModel):
    """发布后轻量通知，禁止承载正文、私有地址或凭据。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: str
    cursor: _PublicationCursor
    revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    available: bool
    changed: bool
    gap: bool


class GatewaySkillPublicationDTO(GatewayUserSkillPublicationDTO):
    """消费端把通知限定到已登记工作区。"""

    workspace_id: str


class GatewaySkillRefreshDTO(BaseModel):
    """本机管理刷新仅返回发布位置，不公开来源正文或私有 locator。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: str
    revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    available: bool
