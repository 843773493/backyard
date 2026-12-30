from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field
from pydantic.json_schema import models_json_schema

from app.protocol.openapi import protobuf_message_name_for_model
from app.schemas.gateway.channels import ChannelSnapshotDTO
from app.schemas.gateway.client_actions import (
    ClientActionReadyDTO,
    ClientActionRequestDTO,
)
from app.schemas.gateway.config import GatewayConfigEventDTO
from app.schemas.gateway.diagnostics import (
    GatewayDiagnosticHistoryDTO,
    GatewayDiagnosticLogDTO,
    GatewayInstanceResourcesDTO,
)
from app.schemas.gateway.management_targets import (
    GatewayManagementDirectoryDTO,
    GatewayUserDataStatusDTO,
)
from app.schemas.gateway.plugin_commands import (
    PluginCommandSnapshotDTO,
)
from app.schemas.gateway.plugin_installation import PluginInventoryResultDTO
from app.schemas.gateway.service_plugin import (
    PluginConfigurationSchemasDTO,
    PluginRuntimeStatusDTO,
)
from app.schemas.gateway.workspaces import GatewayWorkspaceListDTO
from app.schemas.internal_v2.config import ConfigEventDTO
from app.schemas.internal_v2.execution_control import ThreadExecutionControlDTO
from app.schemas.internal_v2.llm_probe import (
    LlmTestDeltaDTO,
    LlmTestResultDTO,
    LlmTestStartDTO,
)
from app.schemas.internal_v2.mcp import (
    McpConnectionOperationListResponseDTO,
    McpConnectionOperationResponseDTO,
    McpServerListResponseDTO,
)
from app.schemas.internal_v2.message_stream import (
    TranscriptPositionDTO,
    TranscriptSettledDTO,
    TranscriptSnapshotReferenceDTO,
)
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationsSnapshotDTO,
    NodeDebugStateDTO,
    NodeDebugThreadSummaryDTO,
)
from app.schemas.internal_v2.pending_request import PendingRequestListDTO
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskChangedDTO,
    PersistentTaskListDTO,
)
from app.schemas.internal_v2.session import (
    SessionDirectoryChangeDTO,
    ThreadCompactionStatusDTO,
    ThreadSelectionDTO,
)
from app.schemas.internal_v2.session_navigation.copy_scope import WorkspaceCopyProgress
from app.schemas.internal_v2.session_navigation.operations import NavigationSnapshotDTO
from app.schemas.internal_v2.thread_notices import ThreadNoticeState
from app.schemas.internal_v2.tool_test import ToolTestRunDTO, ToolTestUnconfirmedDTO
from app.schemas.internal_v2.trace import TraceEventDTO
from app.schemas.internal_v2.turn import TranscriptContextNoticesDTO
from app.schemas.internal_v2.user_question import UserQuestionSummaryDTO
from app.schemas.internal_v2.workspace import WorkspaceFileChangeBatchDTO
from app.schemas.internal_v2.workspace_resource import WorkspaceResourceChangesDTO
from app.schemas.search_federation import FederatedSearchEventDTO


class SseErrorDTO(BaseModel):
    message: str = Field(min_length=1)


SSE_EVENT_MODELS: dict[str, type[BaseModel]] = {
    model.__name__: model
    for model in (
        ChannelSnapshotDTO,
        ClientActionReadyDTO,
        ClientActionRequestDTO,
        GatewayConfigEventDTO,
        NodeDebugConfigurationDTO,
        NodeDebugConfigurationsSnapshotDTO,
        NodeDebugStateDTO,
        NodeDebugThreadSummaryDTO,
        GatewayDiagnosticHistoryDTO,
        GatewayDiagnosticLogDTO,
        GatewayInstanceResourcesDTO,
        GatewayManagementDirectoryDTO,
        GatewayUserDataStatusDTO,
        GatewayWorkspaceListDTO,
        ThreadExecutionControlDTO,
        SessionDirectoryChangeDTO,
        ThreadCompactionStatusDTO,
        ThreadSelectionDTO,
        PendingRequestListDTO,
        McpServerListResponseDTO,
        McpConnectionOperationListResponseDTO,
        McpConnectionOperationResponseDTO,
        TraceEventDTO,
        TranscriptContextNoticesDTO,
        TranscriptPositionDTO,
        TranscriptSettledDTO,
        TranscriptSnapshotReferenceDTO,
        NavigationSnapshotDTO,
        WorkspaceCopyProgress,
        WorkspaceResourceChangesDTO,
        UserQuestionSummaryDTO,
        ThreadNoticeState,
        WorkspaceFileChangeBatchDTO,
        SseErrorDTO,
        PersistentTaskListDTO,
        PersistentTaskChangedDTO,
        FederatedSearchEventDTO,
        ConfigEventDTO,
        LlmTestStartDTO,
        LlmTestDeltaDTO,
        LlmTestResultDTO,
        ToolTestRunDTO,
        ToolTestUnconfirmedDTO,
        PluginCommandSnapshotDTO,
        PluginConfigurationSchemasDTO,
        PluginInventoryResultDTO,
        PluginRuntimeStatusDTO,
    )
}


def _stream_responses(
    description: str,
    events: Mapping[str, type[BaseModel]],
    *, media_type: str, extension: str, models: Mapping[str, type[BaseModel]] = SSE_EVENT_MODELS,
) -> dict[int | str, dict[str, Any]]:
    event_refs: dict[str, dict[str, str]] = {}
    for event_name, model in events.items():
        registered = models.get(model.__name__)
        if registered is not model:
            raise RuntimeError(f"流事件 DTO 未注册: {model.__name__}")
        event_refs[event_name] = {
            "$ref": f"#/components/schemas/{model.__name__}",
        }
        protobuf_name = protobuf_message_name_for_model(model.__name__)
        if protobuf_name is not None:
            event_refs[event_name]["x-protobuf-message"] = protobuf_name
    return {
        200: {
            "description": description,
            "content": {media_type: {"schema": {"type": "string"}}},
            extension: event_refs,
        }
    }


def sse_responses(description: str, events: Mapping[str, type[BaseModel]], *,
                  models: Mapping[str, type[BaseModel]] = SSE_EVENT_MODELS) -> dict[int | str, dict[str, Any]]:
    return _stream_responses(description, events, media_type="text/event-stream", extension="x-sse-events", models=models)


def event_responses(description: str, events: Mapping[str, type[BaseModel]], *,
                    models: Mapping[str, type[BaseModel]] = SSE_EVENT_MODELS) -> dict[int | str, dict[str, Any]]:
    return _stream_responses(description, events, media_type="application/x-ndjson", extension="x-realtime-events",
                             models=models)


def install_sse_openapi_components(app: FastAPI, *, models: Mapping[str, type[BaseModel]] = SSE_EVENT_MODELS) -> None:
    original_openapi = app.openapi

    def openapi_with_sse_components() -> dict[str, Any]:
        schema = original_openapi()
        _, root_schema = models_json_schema(
            [(model, "serialization") for model in models.values()],
            ref_template="#/components/schemas/{model}",
        )
        generated = root_schema.get("$defs", {})
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        for name, model_schema in generated.items():
            # FastAPI 已登记的同名模型使用 validation schema，SSE 补充项使用
            # serialization schema；同一 Pydantic 模型的 optional default 表示会不同。
            protobuf_name = protobuf_message_name_for_model(name)
            if protobuf_name is not None:
                model_schema["x-protobuf-message"] = protobuf_name
            components.setdefault(name, model_schema)
        return schema

    app.openapi = openapi_with_sse_components
