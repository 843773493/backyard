from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypedDict

from app.abstractions.resource_search import GatewayResourceSearchProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.schemas.internal_v2.session_fork_transfer import (
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
)

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

    from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
    from app.domain.itemized.resource_activation import ResourceActivationSnapshotRef
    from app.schemas.gateway.workspaces import (
        RunWorkspaceCopy,
        WorkspaceCopyRoutes,
        WorkspaceCopySourceBinding,
    )
    from app.schemas.internal_v2.session_navigation.copy_scope import (
        WorkspaceCopyCapture,
    )

from app.schemas.gateway.workspaces import GatewayWorkspaceListDTO
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidencePage,
    HistoryEvidenceRequest,
)
from app.schemas.internal_v2.session import (
    SessionInformationSnapshotDTO,
)
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextReadResultDTO,
    SessionContextSearchRequest,
    SessionContextSearchResultDTO,
)
from app.schemas.search_federation import (
    GatewayContextSearchRequest,
    GatewayContextSearchResultDTO,
)


class SessionForkTransportProtocol(Protocol):
    async def fork_transfer(self, request: SessionForkTransferRequest) -> SessionForkTransferResultDTO: ...


class WorkspaceCopySourceProtocol(Protocol):
    async def bind_workspace_copy(self, payload: RunWorkspaceCopy) -> WorkspaceCopySourceBinding: ...

    async def check_workspace_copy(self, routes: WorkspaceCopyRoutes) -> None: ...

    async def capture_workspace_copy(
        self, routes: WorkspaceCopyRoutes, session_id: str, revision: int,
    ) -> WorkspaceCopyCapture: ...

    def workspace_copy_artifacts(self, routes: WorkspaceCopyRoutes) -> SessionForkTransportProtocol: ...


class WorkspaceCopyTransportError(RuntimeError):
    def __init__(self, status_code: int, detail: str | dict) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class WorkspaceSessionContextAccessError(RuntimeError):
    """模型可通过修正目标标识或提醒用户来处理的跨工作区访问错误。"""

    def __init__(self, message: str, *, owner_rejected: bool = False, status_code: int | None = None) -> None:
        super().__init__(message)
        self.owner_rejected = owner_rejected
        self.status_code = status_code


class HistorySourceInvalidatedError(WorkspaceSessionContextAccessError):
    """历史来源或读取资格已经原 owner 确认失效。"""


class ForkTargetAgentUnavailableError(ClientStateConflictError):
    """目标 owner 在写入创建意图前拒绝了 Agent 选择。"""

    owner = "fork_target"
    code = "fork_target_agent_unavailable"


class SessionContextSearchPatternError(ValueError):
    """原上下文查询 owner 在读取前拒绝非法正则。"""

    owner = "session_context_query"
    code = "invalid_regex"
    reason = "invalid_search_pattern"

    def detail(self) -> dict[str, str]:
        return {"owner": self.owner, "code": self.code, "reason": self.reason, "message": str(self)}


class SessionContextSearchBudgetError(ValueError):
    """原上下文查询的字符预算无法容纳最小命中身份。"""

    owner = "session_context_query"
    code = "context_search_budget_too_small"
    reason = "minimum_result_exceeds_budget"

    def detail(self) -> dict[str, str]:
        return {"owner": self.owner, "code": self.code, "reason": self.reason, "message": str(self)}


class SessionContextCursorError(ValueError):
    """原上下文分页器的输入拒绝；读取、搜索和 relay 共用原原因。"""

    owner = "session_context_cursor"
    code = "invalid_context_cursor"

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason

    def detail(self) -> dict[str, str]:
        return {"owner": self.owner, "code": self.code, "reason": self.reason, "message": str(self)}


class SessionContextRevisionChangedError(RuntimeError):
    """后续读取所绑定的上下文 revision 已发生变化。"""

    def __init__(self, *, expected_revision: str, actual_revision: str) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            "session context revision changed: "
            f"expected={expected_revision}, actual={actual_revision}; "
            "请重新执行 read_context 或 search_context 获取新 cursor"
        )


class AgentContextState(TypedDict):
    records: list[dict[str, object]]
    checkpoint_id: str
    raw_message_count: int | None
    compacted: bool
    compaction_cutoff: int | None


class SessionContextMessageSourceProtocol(Protocol):
    async def get_agent_context_state(
        self,
        session_id: str,
        thread_id: str,
    ) -> AgentContextState: ...


@dataclass(frozen=True, slots=True)
class SessionContextHistoryProjection:
    """同一权威读快照取得的 assembly、历史及资源来源。"""

    assembly: ContextAssemblySnapshot
    messages: list[BaseMessage]
    losses: tuple[str, ...]
    resource_activation: ResourceActivationSnapshotRef | None


@dataclass(frozen=True, slots=True)
class SessionContextAssemblySummary:
    """封存清单中的列表字段，不包含请求正文或工具定义。"""

    assembly_id: str
    session_id: str
    plan_id: str
    history_view_revision: int
    source_overlay_epoch: int
    selection_count: int
    target_format: str


class SessionContextAssemblySourceProtocol(Protocol):
    """上下文检查面只消费 Saver 冻结的 assembly 和 history diagnostics。"""

    def list_context_assembly_summaries(
        self,
        session_id: str,
        thread_id: str,
    ) -> tuple[SessionContextAssemblySummary, ...]: ...

    def read_context_assembly_history(
        self,
        session_id: str,
        thread_id: str,
        assembly_id: str,
        *,
        checkpoint_ns: str = "",
    ) -> SessionContextHistoryProjection: ...


class SessionInformationSourceProtocol(Protocol):
    async def get_information(
        self,
        session_id: str,
    ) -> SessionInformationSnapshotDTO: ...


class SessionContextQueryProtocol(Protocol):
    @property
    def workspace_id(self) -> str: ...

    async def read_context(
        self,
        request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO: ...

    async def search_context(
        self,
        request: SessionContextSearchRequest,
        *,
        deadline_at: float | None = None,
    ) -> SessionContextSearchResultDTO: ...


class WorkspaceSessionContextClientProtocol(Protocol):
    async def read_history_evidence(
        self, thread_uri: str, request: HistoryEvidenceRequest, connection_id: str | None,
    ) -> HistoryEvidencePage: ...

    @property
    def resource_search(self) -> GatewayResourceSearchProtocol: ...

    async def read_resource_context(
        self, request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO: ...

    async def search_resource_context(
        self, request: SessionContextSearchRequest,
    ) -> SessionContextSearchResultDTO: ...

    async def list_gateway_workspaces(self) -> GatewayWorkspaceListDTO: ...

    async def read_gateway_context(
        self,
        request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO: ...

    async def search_gateway_context(
        self, request: GatewayContextSearchRequest,
    ) -> GatewayContextSearchResultDTO: ...


class WorkspaceSessionContextTransportProtocol(Protocol):
    async def read_history_evidence(
        self, thread_uri: str, request: HistoryEvidenceRequest, connection_id: str | None,
    ) -> HistoryEvidencePage: ...

    async def read_resource_context(
        self, request: SessionContextReadRequest,
    ) -> SessionContextReadResultDTO: ...

    async def search_resource_context(
        self, request: SessionContextSearchRequest,
    ) -> SessionContextSearchResultDTO: ...

    async def search_gateway_context(
        self, request: GatewayContextSearchRequest,
    ) -> GatewayContextSearchResultDTO: ...

    async def list_gateway_workspaces(self) -> GatewayWorkspaceListDTO: ...
