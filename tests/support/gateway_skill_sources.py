"""Skill 单元测试的显式 Gateway 原始发布事实；不模拟 Workspace 本机回读。"""

from __future__ import annotations

from pathlib import Path

import httpx

from app.agents.skill_catalog import (
    PublishedSkillCatalog,
    build_workspace_skill_catalog,
)
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.schemas.gateway.skill_sources import PublishedPluginDTO
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.resource_platform.observation.resource_observation_channel import (
    ResourceObservationChannel,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    gateway_skill_revision,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)


def accepted_gateway_skill_sources(
    *, skills_root: Path, gateway_id: str, workspace_id: str,
    observation_channel: ResourceObservationChannel,
) -> GatewaySkillSources:
    """由真实文件 owner 读原始事实，再走唯一的 typed 接受校验。"""
    producer = GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=skills_root)
    producer._publish()
    consumer = GatewaySkillSources(
        workspace_id=workspace_id, requests=GatewayRequests(
            GatewayTransportConnection(gateway_url="http://gateway.invalid"),
            httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(403))), lambda: "fixture-local-token",
        ), observation_channel=observation_channel,
    )
    consumer._accept_snapshot(producer.snapshot(workspace_id=workspace_id), gateway_id=gateway_id)
    return consumer


def published_plugin_catalog(root: Path, registry: ResourceRegistry, gateway: str, version: str,
                             *, include_review: bool = False) -> PublishedSkillCatalog:
    """通过认证快照接收入口发布无 Skill 的插件，运行真实 Workspace 目录派生。"""
    workspace = load_or_create_workspace_id(root)
    files = WorkspaceFileResourceRegistry(workspace_root=root, watch_service=WorkspaceFileWatchService(workspace_root=root))
    sources = accepted_gateway_skill_sources(skills_root=root / "gateway/skills", gateway_id=gateway,
        workspace_id=workspace, observation_channel=files.observation_channel)
    plugin = PublishedPluginDTO(package_id="proof", plugin_id="chat", name="Chat", scope="gateway",
                                package_version=version, package_digest=version * 64)
    plugins = (plugin,)
    if include_review:
        plugins += (plugin.model_copy(update={"plugin_id": "review", "name": "Review"}),)
    snapshot = sources.snapshot(gateway_id=gateway)
    sources._accept_snapshot(snapshot.model_copy(update={"plugins": plugins,
        "revision": gateway_skill_revision(gateway, True, snapshot.entries, plugins)}), gateway_id=gateway)
    return build_workspace_skill_catalog(root, registry=registry, file_registry=files, include_agents_md=False,
                                         gateway_id=gateway, gateway_sources=sources)
