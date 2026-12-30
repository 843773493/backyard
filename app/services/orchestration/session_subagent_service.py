"""Agent 委派到 owner Session 内的 durable child thread。

creation owner 冻结 parent/Job/tool call/seed/reference 与适用的团队
身份，生产 binder 准入真实 child Job。同一委派重试收敛同一 thread、intent
和 execution；缺 binder 时在任何持久化副作用前明确报告 unavailable。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from functools import partial
from typing import TYPE_CHECKING

from backyard_plugin_sdk.request_context import get_current_request_id

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_subagent import (
    GENERAL_PURPOSE_SUBAGENT,
    DelegatedResultDeliveryMode,
    OwnerThreadCreationFactoryProtocol,
    SessionSubagentAccepted,
    TaskContextForkProtocol,
)
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.identifier import create_prefixed_id
from app.core.job_context import get_current_model_plan_binding
from app.core.key_lock_pool import KeyLockPool
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_store.contracts import ThreadSelection
from app.core.shielded_cleanup import run_sync_shielded
from app.core.thread_creation import ThreadCreationResult, ThreadCreationService
from app.schemas.internal_v2.session import SessionTaskContext, SessionTaskEmptyContext
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBinder,
)

if TYPE_CHECKING:
    from app.services.orchestration.thread_recovery import ThreadRecovery

__all__ = [
    "SessionSubagentService",
    "SessionSubagentUnavailableError",
]


class SessionSubagentUnavailableError(RuntimeError):
    """缺少生产 binder 时，携带冻结 delegation identity 明确报告失败。"""

    def __init__(
        self,
        *,
        delegation_id: str,
        parent_session_id: str,
        subagent_type: str,
    ) -> None:
        super().__init__(
            "委派 child thread unavailable：生产未装配真实 thread binder，"
            "初始 execution admission intent 无法绑定（fail closed，"
            "绝不静默停留 pending、绝不伪造 execution）: "
            f"admission_idempotency_key={delegation_id} "
            f"owner_session_id={parent_session_id} subagent_type={subagent_type}"
        )
        self.delegation_id = delegation_id
        self.parent_session_id = parent_session_id
        self.subagent_type = subagent_type

def _derive_delegation_id(
    *,
    parent_session_id: str,
    parent_job_id: str,
    parent_tool_call_id: str,
    subagent_type: str,
) -> str:
    """确定性派生稳定 delegation_id（同 tool call 重试收敛同一委派）。

    以委派的逻辑身份四元组为唯一熵源做 sha256 截断——不依赖当前时间或
    随机数；idempotency key（creation/admission）直接取该 delegation_id
    （hex 安全单段路径名）。
    """
    material = (
        f"session-subagent-delegation\x00{parent_session_id}"
        f"\x00{parent_job_id}\x00{parent_tool_call_id}"
        f"\x00{subagent_type}"
    )
    digest = hashlib.sha256(material.encode()).hexdigest()[:32]
    return f"del_{digest}"


class SessionSubagentService:
    """把 Agent 委派转换为 owner Session 内的 durable child thread。"""

    def __init__(
        self,
        *,
        workspace_id: str,
        thread_creation_factory: OwnerThreadCreationFactoryProtocol,
        jobs: JobServiceProtocol,
        initial_execution_binder: InitialExecutionBinder | None,
        recover_thread: Callable[[str, str], Awaitable[None]],
        recovery: ThreadRecovery,
        context_forks: TaskContextForkProtocol,
        resolve_default_model_plan: Callable[[str], str],
        validate_model_plan: Callable[[str, str], Awaitable[None]],
    ) -> None:
        self._workspace_id = workspace_id
        self._thread_creation_factory = thread_creation_factory
        self._jobs = jobs
        # 真实 thread binder 是生产必须显式声明的依赖（OpenSpec 主 spec
        # 第 244 行义务）。binder 缺省为 None 时本服务 fail closed，绝不向
        # 模型返回虚假 accepted+绑定承诺；intent 不会永久滞留。
        self._initial_execution_binder = initial_execution_binder
        self._recover_thread = recover_thread
        self._recovery = recovery
        self._context_forks = context_forks
        self._resolve_default_model_plan = resolve_default_model_plan
        # 派发前用执行期同一段判定预检目标 Agent 的模型方案；失败即拒绝派发，
        # 不建 thread、不写 intent、绝不静默回退到更贵的方案。
        self._validate_model_plan = validate_model_plan
        self._delegations = KeyLockPool()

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
    ) -> SessionSubagentAccepted:
        normalized_description = description.strip()
        context = context if context is not None else SessionTaskEmptyContext()
        if not normalized_description:
            raise ValueError("description 不能为空")
        if subagent_type != GENERAL_PURPOSE_SUBAGENT:
            raise ValueError(
                "不支持的 subagent_type: "
                f"{subagent_type}；当前仅支持 {GENERAL_PURPOSE_SUBAGENT}"
            )
        if not parent_job_id:
            raise RuntimeError("创建委派 child thread 时缺少 parent_job_id")
        if not parent_tool_call_id:
            raise RuntimeError("创建委派 child thread 时缺少 parent_tool_call_id")

        delegation_id = _derive_delegation_id(
            parent_session_id=parent_session_id,
            parent_job_id=parent_job_id,
            parent_tool_call_id=parent_tool_call_id,
            subagent_type=subagent_type,
        )
        if self._initial_execution_binder is None:
            # 没有真实 binder，delegate MUST NOT 创建必然永久 pending 的
            # 初始 execution intent、MUST NOT 向调用方返回 accepted；在
            # 任何持久化副作用前 fail closed（OpenSpec 主 spec 第 244 行）。
            raise SessionSubagentUnavailableError(
                delegation_id=delegation_id,
                parent_session_id=parent_session_id,
                subagent_type=subagent_type,
            )
        self._thread_creation_factory.validate_owner_thread(parent_session_id, parent_thread_id)
        gateway_id = get_current_gateway_id()
        requested_title = " ".join((title or "").split()) or None
        explicit_request: dict[str, object] = {
            "description": normalized_description,
            "subagent_type": subagent_type,
            "title": requested_title,
            "parent_job_id": parent_job_id,
            "parent_tool_call_id": parent_tool_call_id,
            "trusted_context": dict(trusted_context or {}),
            "context": context.model_dump(mode="json"),
            "gateway_id": gateway_id,
            "request_id": get_current_request_id(),
        }
        if agent_id is not None:
            explicit_request["requested_agent_id"] = agent_id
        if untrusted_instructions is not None:
            explicit_request["untrusted_instructions"] = untrusted_instructions
        if seed_control is not None:
            explicit_request["seed_control"] = seed_control
        if not auto_report_result:
            explicit_request["auto_report_result"] = False
        if result_delivery != "start_or_steer_turn":
            explicit_request["result_delivery"] = result_delivery
        # preimage 闭集（session_metadata 四字段）：graph_binding /
        # capability_profile / task_seed（委派任务与来源）/ task_reference
        # （parent thread/parent session/delegation）。
        session_metadata: dict[str, object] = {
            "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
            "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
            "task_reference": {
                "parent_session_id": parent_session_id,
                "parent_thread_id": parent_thread_id,
                "delegation_id": delegation_id,
            },
        }
        async with self._delegations.lock_for(delegation_id):
            with self._thread_creation_factory.for_owner_session(parent_session_id) as thread_owner:
                try:
                    original = thread_owner.control_store.get_thread_creation_record(delegation_id)
                except KeyError:
                    original = None
                if original is not None:
                    session_metadata["graph_binding"] = json.loads(original.graph_binding)
                    session_metadata["capability_profile"] = json.loads(original.capability_profile)
                    task_seed = json.loads(original.task_seed)
                    if {key: value for key, value in task_seed.items() if key not in {
                        "agent_id", "model_plan_id", "display_title",
                    }} != explicit_request:
                        raise RuntimeError("同一委派操作的请求意图冲突")
                else:
                    parent_plan = get_current_model_plan_binding()
                    if parent_plan is None:
                        raise RuntimeError("委派需要父执行的冻结模型方案")
                    requested_model_plan_id = (
                        parent_plan["model_plan_id"] if agent_id is None
                        else self._resolve_default_model_plan(agent_id)
                    )
                    if agent_id is not None:
                        # 显式切换 Agent 必须先用执行期同一段判定确认其模型方案可用：
                        # 失败拒绝派发并让调用方得到可恢复错误，不回退父方案。
                        await self._validate_model_plan(agent_id, requested_model_plan_id)
                    task_seed = {
                        **explicit_request,
                        "agent_id": parent_agent_id if agent_id is None else agent_id,
                        "model_plan_id": requested_model_plan_id,
                    }
                child_thread_id = original.child_thread_id if original is not None else create_prefixed_id("thr")
                session_metadata["task_seed"] = task_seed
                publish = partial(
                    self._publish_child,
                    thread_owner, delegation_id=delegation_id, parent_session_id=parent_session_id,
                    parent_thread_id=parent_thread_id, context=context, session_metadata=session_metadata,
                    subagent_type=subagent_type, title=requested_title, child_thread_id=child_thread_id,
                )
                with self._recovery.writing(parent_session_id, child_thread_id):
                    if original is None or original.state == "preparing":
                        result = await self._jobs.run_session_preparation(
                            parent_session_id, publish, thread_id=parent_thread_id, require_open_admission=False,
                        )
                    else:
                        result = await publish()
                    await self._recover_thread(parent_session_id, child_thread_id)
        with self._thread_creation_factory.for_owner_session(parent_session_id) as thread_owner:
            bound_intent = thread_owner.control_store.get_initial_execution_intent(delegation_id)
        return SessionSubagentAccepted(
            owner_session_id=parent_session_id,
            child_thread_id=result.child_thread_id,
            child_thread_uri=thread_resource_uri(
                self._workspace_id, parent_session_id, result.child_thread_id, gateway_authority=gateway_id,
            ),
            delegation_id=delegation_id,
            admission_idempotency_key=delegation_id,
            admission_state=bound_intent.state,
            execution_binding_id=result.execution_binding_id,
            frozen_job_id=result.frozen_job_id,
        )

    async def _publish_child(
        self, thread_owner: ThreadCreationService, *, delegation_id: str,
        parent_session_id: str, parent_thread_id: str, context: SessionTaskContext,
        session_metadata: dict[str, object], subagent_type: str, title: str | None,
        child_thread_id: str,
    ) -> ThreadCreationResult:
        if context.mode == "empty":
            seed = session_metadata["task_seed"]
            display_title = seed.get("display_title") or title
            if display_title is None:
                _, display_title, _ = await run_sync_shielded(
                    self._thread_creation_factory.branch_labels, parent_session_id, parent_thread_id,
                    operation_key=delegation_id,
                )
            seed["display_title"] = display_title
            return await thread_owner.create(
                idempotency_key=delegation_id, session_id=parent_session_id,
                thread_id=child_thread_id, delegation_id=delegation_id, initial_state="running",
                session_metadata=session_metadata, artifact_manifest={},
                selection=ThreadSelection(seed["agent_id"], seed["model_plan_id"]),
            )
        return await self._context_forks.create_task_child(
            service=thread_owner, session_id=parent_session_id, parent_thread_id=parent_thread_id,
            key=delegation_id, context=context, session_metadata=session_metadata,
            title=title,
            child_thread_id=child_thread_id,
        )
