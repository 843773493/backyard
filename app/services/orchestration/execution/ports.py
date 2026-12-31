"""执行的显式依赖与 Agent factory 端口，不传递 public service 实例。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from app.services.orchestration.event_stream.contracts import (
    AgentEventSource,
    SuccessfulToolCall,
)
from app.services.orchestration.thread_residency import ThreadRuntimeLease

if TYPE_CHECKING:
    from app.abstractions.background_mailbox import BackgroundMailboxProtocol
    from app.abstractions.job_event_bus import JobEventBusProtocol
    from app.abstractions.tool_selection import (
        ToolSelectionReader,
        ToolSelectionSnapshot,
    )
    from app.agents.graph_binding import GraphBinding
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.records import CanonicalItemRecord
    from app.domain.model_plan import ExecutionModelPlanBinding
    from app.services.infrastructure.config.snapshot import ConfigSnapshot
    from app.services.infrastructure.config_service import ConfigService
    from app.services.infrastructure.external_resource_leases import (
        ExternalResourceLeaseLedger,
    )
    from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
    from app.services.infrastructure.message_stream_store import MessageStreamStore
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.orchestration.execution.approval import ToolApprovalService
    from app.services.orchestration.resource_activation import (
        ResourceActivationCoordinator,
    )


@dataclass(frozen=True, slots=True)
class ExecutionAgentRuntime:
    """同一 thread generation 的 Agent 与显式 activation 端口；生命周期由 lease 持有。"""

    agent: AgentEventSource
    resource_activation: ResourceActivationCoordinator


@dataclass(frozen=True, slots=True)
class PreparedExecution:
    operation_id: str
    snapshot: ConfigSnapshot
    binding: ExecutionModelPlanBinding
    selection: ToolSelectionSnapshot
    lease: ThreadRuntimeLease[ExecutionAgentRuntime]


# 只在调度方新建的空执行 Context 中传递，进入执行时取走，不传播给子任务。
prepared_execution: ContextVar[PreparedExecution | None] = ContextVar("prepared_execution", default=None)


class ExecutionAgentFactory(Protocol):
    """用真实准入取得 thread generation 的使用权。"""

    async def __call__(
        self,
        *,
        admission: ExecutionAdmission,
        agent_id: str,
        execution_overrides: Mapping[str, bool],
        model_visibility_overrides: Mapping[str, bool],
        model_plan: Mapping[str, object],
        graph_binding: GraphBinding,
    ) -> ThreadRuntimeLease[ExecutionAgentRuntime]: ...


@dataclass(frozen=True, slots=True)
class CompletionObligation:
    kind: str
    accepts: Callable[[SuccessfulToolCall], bool]
    reminder: Callable[[int], str]
    retry_status: str
    failure: str
    metadata: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ExecutionPorts:
    """一个 runner 的固定端口；可变执行状态只能存在于单次 run 内。"""

    config_service: ConfigService
    job_event_bus: JobEventBusProtocol
    tool_selection_store: ToolSelectionReader
    message_stream_store: MessageStreamStore
    background_mailbox: BackgroundMailboxProtocol
    committed_item_observer: Callable[[str, str, Sequence[CanonicalItemRecord]], None]
    workspace_root: Path
    agent_factory: ExecutionAgentFactory
    # Turn 控制 inbox 的持久状态路径解析器：把 (session_id, turn_stream_id)
    # 映射到会话节点内的绝对路径，保证控制事实与其它会话数据聚合在同一
    # .bkyd/sessions 会话节点下；测试可用显式实现替换。
    control_inbox_state_path: Callable[[str, str], Path]
    checkpointer_provider: Callable[[], RolloutCheckpointSaver]
    tool_approvals: ToolApprovalService
    completion_obligation: Callable[[str, Mapping[str, object]], CompletionObligation | None]
    external_resource_leases: ExternalResourceLeaseLedger | None = None
    model_timeout_seconds: float | None = None
    gateway_channel_client: GatewayChannelClient | None = None
