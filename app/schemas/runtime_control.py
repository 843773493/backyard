"""本机进程控制合同；不属于工作区业务 API。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RuntimeShutdownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    process_id: int = Field(gt=0)
    backend_generation: str = Field(min_length=1)


class RuntimeShutdownAccepted(RuntimeShutdownRequest):
    accepted: Literal[True]
    grace_period_seconds: int = Field(gt=0)


class RuntimeWorkspaceMountRequest(RuntimeShutdownRequest):
    workspace_root: str = Field(min_length=1)
    plugin_creation: dict[str, object] | None = None


class RuntimeWorkspaceMembership(RuntimeShutdownRequest):
    mount_manifest_digest: str
    workspace_ids: tuple[str, ...]


class WorkspaceServiceShutdownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    process_id: int = Field(gt=0)
    workspace_id: str = Field(min_length=1)
