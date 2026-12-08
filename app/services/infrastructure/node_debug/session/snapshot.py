from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.node_debug import (
    ExtensionCatalogBindingAuditDTO,
    NodeDebugActionRecordDTO,
    NodeDebugStateDTO,
    NodeDebugWorkspaceActionRecordDTO,
    NodeDebugWorkspaceStateDTO,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime

if TYPE_CHECKING:
    from app.services.infrastructure.node_debug.configuration.configuration_registry import (
        NodeDebugConfigurationRegistry,
    )

MAX_NODE_DEBUG_ACTIONS = 100


def append_pending_debug_action(
    actions: list[NodeDebugActionRecordDTO],
    *,
    session_id: str,
    thread_id: str,
    action: str,
    message: str,
    actor: Literal["human", "ai", "system"],
    tool_name: str | None,
    tool_call_id: str | None,
    result: Literal["success", "error"],
    max_actions: int,
    extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
) -> None:
    actions.append(
        NodeDebugActionRecordDTO(
            action_id=create_prefixed_id("node-debug-action"),
            session_id=session_id,
            thread_id=thread_id,
            action=action,
            message=message,
            actor=actor,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            extension_catalog_binding=extension_catalog_binding,
            result=result,
            created_at=datetime.now(UTC),
        )
    )
    del actions[:-max_actions]


def append_runtime_debug_action(
    runtime: NodeDebugRuntime,
    action: str,
    message: str,
    *,
    actor: Literal["human", "ai", "system"] = "human",
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
    result: Literal["success", "error"] = "success",
    max_actions: int,
) -> None:
    fields = {
        "action_id": create_prefixed_id("node-debug-action"),
        "created_at": datetime.now(UTC),
        "action": action,
        "message": message,
        "actor": actor,
        "tool_name": tool_name,
        "tool_call_id": tool_call_id,
        "extension_catalog_binding": extension_catalog_binding,
        "result": result,
    }
    if runtime.session_id is None:
        record = NodeDebugWorkspaceActionRecordDTO(configuration_id=runtime.configuration_id, **fields)
    else:
        record = NodeDebugActionRecordDTO(session_id=runtime.session_id, thread_id=runtime.thread_id, **fields)
    runtime.actions.append(record)
    del runtime.actions[:-max_actions]


def build_node_debug_snapshot(
    runtime: NodeDebugRuntime,
    registry: NodeDebugConfigurationRegistry,
) -> NodeDebugStateDTO:
    session_id, thread_id = runtime.session_id, runtime.thread_id
    fields = _runtime_snapshot_fields(runtime)
    return NodeDebugStateDTO(
        **fields,
        session_id=session_id, thread_id=thread_id,
        active_configuration_name=registry.active_name(session_id, thread_id),
        configurations=registry.summaries(session_id, thread_id),
        actions=[action.model_copy(deep=True) for action in runtime.actions if isinstance(action, NodeDebugActionRecordDTO)],
        configuration_revision=registry.active_revision(session_id, thread_id),
    )


def build_workspace_debug_snapshot(
    runtime: NodeDebugRuntime, registry: NodeDebugConfigurationRegistry,
) -> NodeDebugWorkspaceStateDTO:
    configuration = registry.get(None, None, runtime.configuration_id)
    return NodeDebugWorkspaceStateDTO(
        **_runtime_snapshot_fields(runtime),
        active_configuration_name=configuration.name, configuration_revision=configuration.revision,
        actions=[action.model_copy(deep=True) for action in runtime.actions if isinstance(action, NodeDebugWorkspaceActionRecordDTO)],
    )


def _runtime_snapshot_fields(runtime: NodeDebugRuntime) -> dict[str, object]:
    return {
        "run_id": runtime.run_id,
        "debugger_binding": runtime.debugger_binding,
        "status": runtime.status,
        "active_configuration_id": runtime.configuration_id,
        "script_path": runtime.relative_script_path,
        "working_directory": (
            str(runtime.working_directory.relative_to(runtime.workspace_root))
            if runtime.working_directory != runtime.workspace_root and runtime.working_directory is not None
            else ""
        ),
        "launch_profile_name": runtime.launch_profile_name,
        "args": list(runtime.args),
        "pid": runtime.target_pid,
        "paused_reason": runtime.paused_reason,
        "error_message": runtime.error_message,
        "call_stack": [frame.model_copy(deep=True) for frame in runtime.call_stack],
        "last_stopped_frame": runtime.last_stopped_frame,
        "breakpoints": [point.model_copy(deep=True) for point in runtime.breakpoints.values()],
        "output": list(runtime.output),
        "last_evaluation": runtime.last_evaluation,
        "evaluations": list(runtime.evaluations),
        "requires_restart": runtime.requires_restart,
        "source_changed_paths": sorted(runtime.source_changed_paths),
    }



__all__ = [
    "MAX_NODE_DEBUG_ACTIONS",
    "append_pending_debug_action",
    "append_runtime_debug_action",
    "build_node_debug_snapshot",
]
