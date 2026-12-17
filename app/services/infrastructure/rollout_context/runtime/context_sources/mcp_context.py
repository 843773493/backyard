"""将已冻结的工具目录指引交给 CSM；可执行目录仍由原 owner 保管。"""

from app.services.infrastructure.mcp.extension_catalog import (
    MCP_GUIDANCE_SOURCE_ID,
    MCP_TOOL_CATALOG_RESOURCE_ID,
)
from app.services.infrastructure.mcp.frozen_catalog import mcp_guidance_content
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    FrozenResourceContextSource,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

MCP_GUIDANCE_CONTEXT_SOURCE = FrozenResourceContextSource(
    descriptor=ContextSourceDescriptor(
        source_id=MCP_GUIDANCE_SOURCE_ID, source_kind="mcp_tool_catalog", name="MCP 工具指引",
        description="冻结扩展工具目录的模型侧说明", internal_locator=MCP_TOOL_CATALOG_RESOURCE_ID,
        replaces_retained_history=True,
    ),
    read_content=mcp_guidance_content,
)
