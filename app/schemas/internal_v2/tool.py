from __future__ import annotations

from backyard_plugin_sdk.tool_ui import ToolUi
from pydantic import BaseModel, Field, field_validator


class ExtensionRequest(BaseModel):
    call_id: str | None = None
    target: str | None = None


class ToolDiagnostics(BaseModel):
    extension_entry: str | None = None
    requested_targets: list[ExtensionRequest] = Field(default_factory=list)
    loaded_skills: list[str] = Field(default_factory=list)


class ToolDTO(BaseModel):
    ui: ToolUi | None = None
    tool_id: str
    name: str
    origin: str = "builtin"
    description: str | None = None
    parameters: dict[str, object] = Field(default_factory=dict)
    category: str | None = None
    group_id: str = "default"
    group_name: str = "默认工具"
    kind: str = "default"
    execution_enabled: bool
    model_visible: bool
    test_supported: bool = False
    execution_locked: bool = False
    model_visibility_locked: bool = False
    visibility_changes_prefix: bool = False
    availability: str | None = None
    availability_detail: str | None = None


class ToolSelectionChange(BaseModel):
    tool_id: str = Field(min_length=1)
    execution_enabled: bool
    model_visible: bool


class ToolSelectionPatchRequest(BaseModel):
    agent_id: str | None = None
    changes: list[ToolSelectionChange] = Field(min_length=1)

    @field_validator("changes")
    @classmethod
    def reject_duplicate_tools(
        cls,
        changes: list[ToolSelectionChange],
    ) -> list[ToolSelectionChange]:
        tool_ids = [change.tool_id for change in changes]
        if len(tool_ids) != len(set(tool_ids)):
            raise ValueError("工具开关变更不能包含重复 tool_id")
        return changes
