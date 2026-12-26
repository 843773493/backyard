from __future__ import annotations

import json
from pathlib import Path

from app.main import app
from app.schemas.internal_v2.sse import SSE_EVENT_MODELS


def test_sse_endpoints_publish_event_contracts() -> None:
    paths = app.openapi()["paths"]

    task_response = paths["/api/v1/workspaces/{workspace_id}/persistent-tasks/events"]["get"]["responses"]["200"]
    assert task_response["x-realtime-events"] == {
        "changed": {"$ref": "#/components/schemas/PersistentTaskChangedDTO",
                    "x-protobuf-message": "backyard.workspace.v2.PersistentTaskChangedDTO"},
        "error": {"$ref": "#/components/schemas/SseErrorDTO", "x-protobuf-message": "backyard.workspace.v2.SseError"},
        "snapshot": {"$ref": "#/components/schemas/PersistentTaskListDTO",
                     "x-protobuf-message": "backyard.workspace.v2.PersistentTaskListDTO"},
    }
    assert set(task_response["content"]) == {"application/x-ndjson"}

    workspace_response = paths["/api/v1/workspaces/{workspace_id}/workspace/files/events"]["post"]["responses"][
        "200"
    ]
    assert workspace_response["x-realtime-events"] == {
        "changes": {
            "$ref": "#/components/schemas/WorkspaceFileChangeBatchDTO",
            "x-protobuf-message": "backyard.workspace.v2.WorkspaceFileChangeBatch",
        },
        "error": {
            "$ref": "#/components/schemas/SseErrorDTO",
            "x-protobuf-message": "backyard.workspace.v2.SseError",
        },
        "ready": {
            "$ref": "#/components/schemas/WorkspaceFileChangeBatchDTO",
            "x-protobuf-message": "backyard.workspace.v2.WorkspaceFileChangeBatch",
        },
    }
    assert "application/x-ndjson" in workspace_response["content"]
    assert "application/json" not in workspace_response["content"]

    trace_response = paths["/api/v1/workspaces/{workspace_id}/sessions/{session_id}/traces/stream"]["get"][
        "responses"
    ]["200"]
    assert trace_response["x-realtime-events"] == {
        "trace": {
            "$ref": "#/components/schemas/TraceEventDTO",
            "x-protobuf-message": "backyard.workspace.v2.TraceEvent",
        }
    }
    assert set(trace_response["content"]) == {"application/x-ndjson"}

    tool_response = paths["/api/v1/workspaces/{workspace_id}/tools/tests/{run_id}/events"]["get"]["responses"]["200"]
    tool_run = {"$ref": "#/components/schemas/ToolTestRunDTO", "x-protobuf-message": "backyard.workspace.v2.ToolTestRunDTO"}
    assert tool_response["x-sse-events"] == {
        "ready": tool_run, "progress": tool_run, "unconfirmed": {"$ref": "#/components/schemas/ToolTestUnconfirmedDTO"},
    }
    assert set(tool_response["content"]) == {"text/event-stream"}

    assert "/api/v1/workspaces/{workspace_id}/workspace/observations/stream" not in paths
    for path, event, model in [
        ("/session-catalog/snapshot/events", "session_navigation", "NavigationSnapshotDTO"),
        ("/sessions/{session_id}/control/events", "session_changed", "SessionDirectoryChangeDTO"),
        ("/resources/events", "resources_changed", "WorkspaceResourceChangesDTO"),
        ("/debug/node/summary-events", "state", "NodeDebugThreadSummaryDTO"),
        ("/debug/node/configuration-events", "configuration", "NodeDebugConfigurationDTO"),
    ]:
        response = paths["/api/v1/workspaces/{workspace_id}" + path]["get"]["responses"]["200"]
        assert response["x-realtime-events"][event]["$ref"] == "#/components/schemas/" + model
        assert set(response["content"]) == {"application/x-ndjson"}

    assert "/api/v1/workspaces/{workspace_id}/jobs/{job_id}/events" not in paths
    assert "/api/v1/workspaces/{workspace_id}/jobs/{job_id}/events/stream" not in paths


def test_every_sse_event_model_is_resolvable_and_generated() -> None:
    openapi = app.openapi()
    components = openapi["components"]["schemas"]
    declared_models: set[str] = set()
    for path_item in openapi["paths"].values():
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            response = operation.get("responses", {}).get("200", {})
            if not {"text/event-stream", "application/x-ndjson"}.intersection(response.get("content", {})):
                continue
            events = response.get("x-sse-events", response.get("x-realtime-events"))
            assert isinstance(events, dict) and events
            for event_schema in events.values():
                reference = event_schema["$ref"]
                prefix = "#/components/schemas/"
                assert reference.startswith(prefix)
                model_name = reference.removeprefix(prefix)
                assert model_name in components
                declared_models.add(model_name)

    assert declared_models == {
        "ClientActionReadyDTO", "ClientActionRequestDTO",
        "TraceEventDTO", "PersistentTaskListDTO", "PersistentTaskChangedDTO",
        "WorkspaceFileChangeBatchDTO", "SseErrorDTO", "ConfigEventDTO",
        "UserQuestionSummaryDTO", "LlmTestStartDTO", "LlmTestDeltaDTO", "LlmTestResultDTO",
        "NavigationSnapshotDTO", "WorkspaceResourceChangesDTO", "SessionDirectoryChangeDTO",
        "ThreadExecutionControlDTO", "PendingRequestListDTO",
        "ThreadSelectionDTO", "ThreadCompactionStatusDTO",
        "ThreadNoticeState", "TranscriptContextNoticesDTO",
        "McpServerListResponseDTO", "McpConnectionOperationListResponseDTO", "McpConnectionOperationResponseDTO",
        "NodeDebugStateDTO", "NodeDebugThreadSummaryDTO", "NodeDebugConfigurationDTO", "NodeDebugConfigurationsSnapshotDTO",
        "ToolTestRunDTO", "ToolTestUnconfirmedDTO",
        "TranscriptPositionDTO", "TranscriptSettledDTO", "TranscriptSnapshotReferenceDTO", "WorkspaceCopyProgress",
    }

    runtime_schema_path = (
        Path.cwd()
        / "src"
        / "clients"
        / "web"
        / "src"
        / "types"
        / "sse_runtime_schemas.json"
    )
    runtime_schemas = json.loads(runtime_schema_path.read_text(encoding="utf-8"))[
        "schemas"
    ]
    assert set(runtime_schemas) == set(SSE_EVENT_MODELS)
