"""Session subagent 委派抽象合同（OpenSpec 8.5-B，R25 单链路）。

R25 起 delegated child 不再是独立 Session：``delegate``` 经装配好的
``ThreadCreationService``` 在 owner Session 内创建 durable child
thread（同 owner、kind=child、durable admission intent pending），本模块
只声明该单链路的协议与结果投影。

- 旧 ``SessionStoreProtocol```（create_delegated /
  set_delegation_start_result）已随 delegated child Session 链路物理下线，
  不保留兼容层。
- ``SessionSubagentAccepted``` 不携带 ``message_id```，也不伪造运行中
  Job：``frozen_job_id``` 是 R23 intent 冻结的稳定 binding identity，
  ``admission_state``` 反映真实 binder 消费后的持久状态。
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from app.core.thread_creation import ThreadCreationResult, ThreadCreationService
    from app.schemas.internal_v2.session import SessionTaskContext

GENERAL_PURPOSE_SUBAGENT = "general-purpose"
DelegatedResultDeliveryMode = Literal["start_or_steer_turn", "queue"]


@dataclass(frozen=True, slots=True)
class SessionSubagentAccepted:
    """一次委派创建的最终投影（thread 已 publish，intent 由真实 binder 消费）。

    ``owner_session_id``` 是 parent Session（child thread 的唯一 owner）；
    ``child_thread_id``` 是 owner Session 内 ``thread_catalog``` 的
    child row；``delegation_id``` 由 (parent session, parent job, parent
    tool call, subagent type) 确定性派生，同 tool call 重试收敛同一
    delegation；``execution_binding_id``` / ``frozen_job_id``` 是
    R23 intent 冻结的稳定 binding/job identity（非运行中 Job）。
    """

    owner_session_id: str
    child_thread_id: str
    child_thread_uri: str
    delegation_id: str
    admission_idempotency_key: str
    admission_state: str
    execution_binding_id: str
    frozen_job_id: str


@runtime_checkable
class OwnerThreadCreationFactoryProtocol(Protocol):
    """按 owner Session 提供绑定该 Session 的 ThreadCreationService。"""

    def for_owner_session(self, session_id: str, *, read_only: bool = False) -> AbstractContextManager[ThreadCreationService]: ...

    def validate_owner_thread(self, session_id: str, thread_id: str) -> None: ...

    def branch_labels(
        self, session_id: str, thread_id: str, *, operation_key: str | None = None, reset: bool = False,
    ) -> tuple[str, str, str]: ...


class TaskContextForkProtocol(Protocol):
    """在同一次委派创建中初始化上下文，不先发布 idle fork。"""

    async def create_task_child(
        self, *, service: ThreadCreationService, session_id: str, parent_thread_id: str,
        key: str, context: SessionTaskContext, session_metadata: dict[str, object],
        title: str | None, child_thread_id: str,
    ) -> ThreadCreationResult: ...


@runtime_checkable
class SessionSubagentProtocol(Protocol):
    async def delegate(
        self,
        *,
        parent_session_id: str,
        parent_thread_id: str,
        parent_agent_id: str,
        parent_job_id: str,
        parent_tool_call_id: str,
        description: str,
        subagent_type: str,
        title: str | None = None,
        trusted_context: dict[str, object] | None = None,
        untrusted_instructions: str | None = None,
        seed_control: str | None = None,
        auto_report_result: bool = True,
        result_delivery: DelegatedResultDeliveryMode = "start_or_steer_turn",
        context: SessionTaskContext | None = None,
        agent_id: str | None = None,
    ) -> SessionSubagentAccepted: ...
