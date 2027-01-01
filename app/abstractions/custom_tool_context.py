from __future__ import annotations

from typing import Protocol, runtime_checkable

from backyard_plugin_sdk.tool_ui import ToolUi

from app.runtime.network_proxy import ProxyRoutes
from app.schemas.internal_v2.model_reference import ModelReferenceDTO


@runtime_checkable
class CustomToolConfigProtocol(Protocol):
    def get_plugin_tool_ui(self, tool_id: str, *, service_id: str, plugin_id: str | None = None) -> ToolUi | None: ...

    def get_agent_tool_config(self, agent_id: str) -> dict[str, object]: ...

    def get_llm_model(self, model: ModelReferenceDTO) -> dict[str, object]: ...

    async def resolve_llm_model(self, model: ModelReferenceDTO) -> dict[str, object]: ...

    async def resolve_web_tool_routes(self, tool: str, profile: str | None) -> tuple[str, ProxyRoutes]: ...
