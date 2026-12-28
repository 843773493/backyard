"""来源身份和认证快照的唯一协议编码；获取地址不参与模型可见引用。"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Literal

from app.core.resource_uri import parse_resource_uri, skill_display_uri
from app.domain.itemized.hashing import canonical_json_bytes
from app.schemas.gateway.skill_sources import (
    GatewaySkillSourceEntryDTO,
    GatewaySkillSourcesDTO,
    GatewayUserSkillsDTO,
    PluginSkillSourceDTO,
    PublishedPluginDTO,
)

CODEX_WORKSPACE_SKILL_ROOT = ".codex/skills"
CODEX_WORKSPACE_SKILL_URI_PREFIX = "codex_"


def user_skill_identity(gateway_id: str, name: str) -> tuple[str, str, str]:
    return (
        f"gateway-skill-source:{gateway_id}:{name}",
        f"skill-entry:gateway:{gateway_id}:{name}",
        skill_display_uri(scope="gateway", scope_id=gateway_id, skill_name=name),
    )


def plugin_skill_identity(gateway_id: str, source: PluginSkillSourceDTO) -> tuple[str, str, str]:
    """沿原 skills URI 注册确切包来源，不把安装路径或实例代际写入引用。"""
    identity = hashlib.sha256(canonical_json_bytes([
        gateway_id, source.workspace_id, source.package_id, source.plugin_id,
        source.package_version, source.package_digest, source.contribution_id,
    ])).hexdigest()
    return (
        # 原 source_lineage 会封存此身份；卸载包后仍能核对原目标、包版本及贡献。
        ":".join(("gateway-plugin-skill-source", gateway_id, source.workspace_id or "gateway",
                  source.package_id, source.plugin_id, source.package_version,
                  source.package_digest, source.contribution_id)),
        f"skill-entry:plugin:{identity}",
        skill_display_uri(scope="gateway", scope_id=gateway_id, skill_name=f"plugin_{identity}"),
    )


def configured_skill_identity(scope: Literal["gateway", "workspace"], scope_id: str, source_id: str) -> tuple[str, str, str]:
    # v1 身份字节固定；http 是既有身份命名，不决定获取协议或触发方式。
    # 下划线不属于合法 Skill name，避免与本地同名 Skill 的资源根混用。
    return (
        f"skill-source:{scope}:{scope_id}:http:{source_id}",
        f"skill-entry:{scope}:{scope_id}:http:{source_id}",
        skill_display_uri(scope=scope, scope_id=scope_id, skill_name=f"http_{source_id}"),
    )


def plugin_mention_id(gateway_id: str, workspace_id: str, plugin: PublishedPluginDTO) -> str:
    identity = [gateway_id, workspace_id, plugin.scope, plugin.package_id, plugin.plugin_id,
                plugin.package_version, plugin.package_digest]
    return "plugin:v1:" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()


def gateway_skill_revision(gateway_id: str, available: bool, entries: Sequence[GatewaySkillSourceEntryDTO],
                           plugins: Sequence[PublishedPluginDTO] = ()) -> str:
    def identity(entry: GatewaySkillSourceEntryDTO) -> tuple[object, ...]:
        fields = (entry.source_id, entry.revision, entry.available, entry.name,
                  entry.layer, entry.priority, entry.display_uri)
        # 非插件来源保持既有 revision 编码；包来源额外冻结贡献与工具关联。
        return (*fields, entry.plugin.model_dump(mode="json")) if entry.plugin is not None else fields

    return "sha256:" + hashlib.sha256(canonical_json_bytes({
        "gateway_id": gateway_id, "available": available,
        "entries": [identity(entry) for entry in entries],
        **({"plugins": [item.model_dump() for item in plugins]} if plugins else {}),
    })).hexdigest()


def validate_gateway_skill_snapshot(snapshot: GatewaySkillSourcesDTO | GatewayUserSkillsDTO) -> None:
    """按明确授权的用户来源核对原始文件；插件和网络来源始终归消费端。"""
    gateway_id = snapshot.gateway_id
    user_gateway_id = snapshot.user_gateway_id if isinstance(snapshot, GatewaySkillSourcesDTO) else gateway_id
    identities: set[str] = set()
    for entry in snapshot.entries:
        if entry.entry_identity in identities or entry.name in {".", ".."} or "/" in entry.name or "\\" in entry.name:
            raise ValueError("Gateway Skill source entry identity 无效")
        identities.add(entry.entry_identity)
        if isinstance(snapshot, GatewayUserSkillsDTO) and (entry.plugin is not None or entry.layer != "gateway"):
            raise ValueError("用户 Skill 快照不得包含插件或网络来源")
        if entry.plugin is not None:
            if not isinstance(snapshot, GatewaySkillSourcesDTO) or entry.layer != "gateway" or entry.plugin.workspace_id not in {None, snapshot.workspace_id}:
                raise ValueError("插件 Skill 来源与固定 Workspace audience 不符")
            expected_source, expected_identity, expected_uri = plugin_skill_identity(gateway_id, entry.plugin)
        elif entry.layer == "network":
            parsed = parse_resource_uri(entry.display_uri)
            source_key = parsed.tail_segments[0].removeprefix("http_")
            expected_source, expected_identity, expected_uri = configured_skill_identity("gateway", gateway_id, source_key)
        else:
            if user_gateway_id is None or entry.priority != 0:
                raise ValueError("用户 Skill 来源停用或优先级无效")
            expected_source, expected_identity, expected_uri = user_skill_identity(user_gateway_id, entry.name)
        if (
            entry.entry_identity != expected_identity or entry.source_id != expected_source
            or entry.display_uri != expected_uri
        ):
            raise ValueError("Gateway Skill source entry provenance mismatch")
        raw = entry.content.encode("utf-8")
        if len(raw) != entry.byte_length or (
            entry.available and entry.revision != "sha256:" + hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError("Gateway Skill source byte revision mismatch")
    expected_revision = gateway_skill_revision(
        gateway_id, snapshot.available, snapshot.entries,
        snapshot.plugins if isinstance(snapshot, GatewaySkillSourcesDTO) else (),
    )
    if snapshot.revision != expected_revision:
        raise ValueError("Gateway Skill source publication revision mismatch")
