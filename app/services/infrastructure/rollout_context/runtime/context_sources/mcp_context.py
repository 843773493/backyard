"""将已冻结的工具目录指引交给 CSM；可执行目录仍由原 owner 保管。"""

from collections.abc import Callable

from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_GUIDANCE_SOURCE_ID,
    MCP_TOOL_CATALOG_RESOURCE_ID,
)
from app.services.infrastructure.mcp.frozen_catalog import mcp_guidance_content
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

_MCP_GUIDANCE = ContextSourceDescriptor(
    source_id=MCP_GUIDANCE_SOURCE_ID, source_kind="mcp_tool_catalog", name="MCP 工具指引",
    description="冻结扩展工具目录的模型侧说明", internal_locator=MCP_TOOL_CATALOG_RESOURCE_ID,
    root_placement="tail_only",
)


def frozen_mcp_guidance(
    activation: ResourceActivationSnapshotRef,
    read_payload: Callable[[ResourceActivationSnapshotRef, ResourceProvenanceRef], object],
) -> tuple[str, str]:
    for binding in activation.bindings:
        if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID:
            return mcp_guidance_content(read_payload(activation, binding)), binding.revision
    return "", sha256_jcs({"content": ""})


def install_frozen_mcp_guidance(
    manager: ContextSourceManager, content: str, revision: str,
    read_payload: Callable[[ResourceActivationSnapshotRef, ResourceProvenanceRef], object],
    read_committed_activation: Callable[[], ResourceActivationSnapshotRef],
    *, rebuild: ContextSourceRebuildState | None,
) -> None:
    if not content and not manager.has_source(MCP_GUIDANCE_SOURCE_ID):
        return
    manager.register(_MCP_GUIDANCE, tracking_status="tracked", rebuild=rebuild)

    def read_committed_content(applied_revision: str) -> str:
        if revision == applied_revision:
            return content
        prior, prior_revision = frozen_mcp_guidance(read_committed_activation(), read_payload)
        if prior_revision != applied_revision:
            raise RuntimeError("resource-activation-snapshot-conflict: 已 applied 的工具指引与封存目录不一致")
        return prior

    manager.restore_committed_baseline(MCP_GUIDANCE_SOURCE_ID, read_committed_content)
    manager.observe(MCP_GUIDANCE_SOURCE_ID, content, revision=revision, rebuild=rebuild).require_tracked()
