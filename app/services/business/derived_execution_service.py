"""派生提交及有限观察；任务账本、准入和恢复继续由原后台注册器裁决。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from backyard_plugin_sdk.failures import bounded_failure_text
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from pydantic import JsonValue

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.agents.instruction_producers import freeze_initial_derived_sources
from app.core.execution_identity import get_current_gateway_id
from app.core.job_context import get_current_agent_id, get_current_model_plan_binding
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.background_work import (
    ACTIVE_BACKGROUND_TASK_STATUSES,
    BackgroundTaskDescriptor,
    BackgroundTaskHandle,
    PersistentTaskEvaluationOwner,
)
from app.domain.itemized.derived_execution import (
    BoundedDerivedText,
    DerivedUsage,
    NamingAdoption,
)
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.derived_execution import (
    DerivedDispatchReferenceDTO,
    DerivedExecutionDTO,
    DerivedExecutionResultDTO,
    DerivedExecutionSubmitRequest,
    DerivedItemReferenceDTO,
)
from app.services.business.agent_tool_settings.service import AgentToolSettingsService
from app.services.business.session_service import SessionService
from app.services.infrastructure.background_work_store import BackgroundWorkStore
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.background_work.derived_execution import (
    DerivedExecutionHandler,
)


class DerivedExecutionConflictError(ValueError):
    """同一幂等身份已经绑定另一份显式输入或 Thread。"""


class DerivedExecutionBusyError(RuntimeError):
    """原调度额度不足；没有接受新任务。"""


class DerivedExecutionService:
    def __init__(self, *, registry: BackgroundTaskRegistryProtocol, handler: DerivedExecutionHandler,
                 store: BackgroundWorkStore, saver: RolloutCheckpointSaver,
                 sessions: SessionService, config: ConfigService,
                 tool_settings: Callable[[], AgentToolSettingsService]) -> None:
        self._registry, self._handler, self._store = registry, handler, store
        self._saver, self._sessions, self._config = saver, sessions, config
        self._tool_settings = tool_settings

    @staticmethod
    def _evaluation_key(session_id: str, owner: PersistentTaskEvaluationOwner) -> str:
        return sha256_jcs({"session_id": session_id, "persistent_task_evaluation": owner.model_dump(mode="json")}).rsplit(":", 1)[1]

    async def find_evaluation(
        self, session_id: str, thread_id: str, owner: PersistentTaskEvaluationOwner,
    ) -> tuple[DerivedExecutionDTO | None, bool]:
        task_id = f"derived-{self._evaluation_key(session_id, owner)}"
        async with self._store.admission(session_id):
            self._store.resolve_thread(session_id, thread_id)
            handle = self._registry.get_handle(session_id, task_id)
            if handle is None:
                return None, False
            self._check_scope(handle, thread_id)
            if handle.descriptor.payload.get("evaluation_owner") != owner.model_dump(mode="json"):
                raise DerivedExecutionConflictError("派生判断与原 Run 归属不一致")
        await self._registry.recover_derived_thread(session_id, thread_id)
        handle = await self._read_handle(session_id, thread_id, task_id)
        return await self._snapshot(handle), handle.status == "failed" and handle.metadata.get("holder_lost") is True

    @staticmethod
    def _submission_identity(session_id: str, idempotency_key: str) -> str:
        return sha256_jcs({"session_id": session_id, "idempotency_key": idempotency_key}).rsplit(":", 1)[1]

    async def find_naming_suggestion(
        self, session_id: str, thread_id: str, idempotency_key: str, *, revision: int,
    ) -> DerivedExecutionDTO | None:
        """内部业务重入已受理记录，避免随历史或配置变化重新取材。"""
        task_id = f"derived-{self._submission_identity(session_id, idempotency_key)}"
        async with self._store.admission(session_id):
            handle = self._registry.get_handle(session_id, task_id)
            if handle is None:
                return None
            self._check_scope(handle, thread_id)
            if handle.descriptor.payload.get("naming_suggestion_revision") != revision:
                raise DerivedExecutionConflictError("命名操作已绑定另一会话版本")
        return await self._snapshot(handle)

    async def submit(
        self, request: DerivedExecutionSubmitRequest, *, evaluation: PersistentTaskEvaluationOwner | None = None,
        bounded_text: BoundedDerivedText | None = None,
        naming_adoption: NamingAdoption | None = None,
        naming_suggestion_revision: int | None = None,
        log_purpose: Literal["generic_derived", "memory_extraction"] = "generic_derived",
    ) -> DerivedExecutionDTO:
        submission = request.model_dump(mode="json", exclude={"foreground"})
        if bounded_text is not None:
            if request.source is not None or request.allowed_tool_ids:
                raise ValueError("有界派生不能混用历史来源或工具")
            if bounded_text.view_id is None:
                if evaluation is None or evaluation.batch_key is None:
                    raise ValueError("外部证据正文只接受持久任务已冻结的批次")
            elif evaluation is not None or request.model_plan_id is None:
                raise ValueError("本地有界派生需要显式模型方案")
            submission["bounded_text"] = bounded_text.model_dump(mode="json")
        if naming_adoption is not None:
            if bounded_text is None:
                raise ValueError("标题采用只接受内部有界文本派生")
            submission["naming_adoption"] = naming_adoption.model_dump(mode="json")
        if naming_suggestion_revision is not None:
            if bounded_text is None or naming_adoption is not None:
                raise ValueError("命名建议只观察内部有界派生，不自动采用")
            submission["naming_suggestion_revision"] = naming_suggestion_revision
        submission_hash = sha256_jcs(submission)
        seconds = request.timeout_seconds
        if evaluation is not None:
            seconds = min(seconds, self._config.get_agent_run_timeout_seconds())
        deadline = datetime.now(UTC) + timedelta(seconds=seconds)
        identity = self._submission_identity(request.session_id, request.idempotency_key)
        if evaluation is not None:
            identity = self._evaluation_key(request.session_id, evaluation)
        task_id, plan_id = f"derived-{identity}", f"derived-plan-{identity}"
        async with self._store.admission(request.session_id):
            self._store.resolve_thread(request.session_id, request.thread_id)
            existing = self._registry.get_handle(request.session_id, task_id)
            if existing is not None:
                agent_id = existing.agent_id
                current_plan_id = None
                parent_plan = None
            else:
                parent_plan = None if evaluation is not None or bounded_text is not None else get_current_model_plan_binding()
                if parent_plan is not None:
                    agent_id = get_current_agent_id()
                    if agent_id is None:
                        raise RuntimeError("父执行的冻结模型方案缺少 Agent")
                    current_plan_id = str(parent_plan["model_plan_id"])
                else:
                    selection = await self._sessions.thread_selection(request.session_id, request.thread_id)
                    agent_id = selection.agent_id
                    current_plan_id = selection.model_plan_id

        @asynccontextmanager
        async def freeze(existing: BackgroundTaskHandle | None) -> AsyncIterator[BackgroundTaskDescriptor]:
            if existing is not None:
                async with self._store.admission(request.session_id):
                    await self._check_submission(existing, request.thread_id, submission_hash)
                yield existing.descriptor
                return
            async with self._store.admission(request.session_id):
                gateway_id = get_current_gateway_id()
                initial_tool_set = None
                allowed_tool_ids = tuple(request.allowed_tool_ids)
                if evaluation is not None and bounded_text is None and gateway_id is not None:
                    policies, initial_tool_set = await run_sync_shielded(self._tool_settings().derived_tools, agent_id, None)
                    allowed_tool_ids = tuple(policies)
                elif allowed_tool_ids:
                    if gateway_id is None:
                        raise ValueError("derived-tool-context-unsupported: 文件工具需要真实 Gateway 身份")
                    policies, initial_tool_set = await run_sync_shielded(
                        self._tool_settings().derived_tools, agent_id, allowed_tool_ids,
                    )
                    denied = [name for name, policy in policies.items() if not policy.execution_enabled or policy.confirmation_required]
                    if denied:
                        raise ValueError(f"derived-tool-denied: 工具被禁用或需要审批: {', '.join(denied)}")
                if parent_plan is not None and request.model_plan_id is None:
                    model_plan = parent_plan
                else:
                    model_plan_id = request.model_plan_id or current_plan_id
                    if model_plan_id is None:
                        raise RuntimeError("派生执行缺少冻结模型方案")
                    model_plan = (self._config.freeze_model_plan_binding(agent_id, model_plan_id)
                                  if parent_plan is None else
                                  {**parent_plan, **self._config.freeze_model_plan(agent_id, model_plan_id)})
                initial_sources = () if bounded_text is not None else freeze_initial_derived_sources(
                    agent_id=agent_id, runtime_config=model_plan,
                    config_revision=model_plan["config_revision"],
                    provider_candidates=tuple((model["provider_id"], model["model_id"]) for model in model_plan["models"]),
                )
                ref = await run_sync_shielded(
                    self._saver.freeze_derived_input, request.session_id, request.thread_id,
                    task_id=task_id, plan_id=plan_id, instruction=request.instruction,
                    allowed_tool_ids=allowed_tool_ids,
                    deadline=deadline,
                    max_model_calls=request.max_model_calls, submission_hash=submission_hash,
                    model_plan=model_plan, item_ids=None if request.source is None else request.source.item_ids,
                    initial_sources=initial_sources,
                    gateway_id=gateway_id,
                    initial_tool_set=initial_tool_set,
                    bounded_text=bounded_text,
                )
                frozen = await run_sync_shielded(self._saver.read_derived_input, request.session_id, request.thread_id, ref)
                payload = {"input_ref": cast(JsonValue, ref.to_dict()), "checkpoint_ns": frozen.checkpoint_ns,
                           "deadline": frozen.deadline.isoformat()}
                if evaluation is not None:
                    payload["evaluation_owner"] = evaluation.model_dump(mode="json")
                if naming_adoption is not None:
                    payload["naming_adoption"] = naming_adoption.model_dump(mode="json")
                if naming_suggestion_revision is not None:
                    payload["naming_suggestion_revision"] = naming_suggestion_revision
                if evaluation is None and naming_adoption is None and naming_suggestion_revision is None:
                    payload["log_purpose"] = log_purpose
                descriptor = BackgroundTaskDescriptor(kind=self._handler.kind, version=self._handler.version, payload=payload)
            try:
                yield descriptor
            except BaseException:
                # 原调度锁仍由调用方持有；失败清理结束后才允许下一次同键提交。
                if self._registry.get_handle(request.session_id, task_id) is None:
                    await run_cleanup_shielded(lambda: run_sync_shielded(
                        self._saver.discard_derived_input, request.session_id, request.thread_id, plan_id=plan_id,
                    ))
                raise

        try:
            handle = await self._registry.spawn_derived(
                session_id=request.session_id, thread_id=request.thread_id, agent_id=agent_id,
                task_id=task_id, descriptor=freeze, foreground=request.foreground,
            )
        except ValueError as error:
            if str(error).startswith("derived-input-conflict:"):
                raise DerivedExecutionConflictError(str(error)) from error
            raise
        if handle is None:
            raise DerivedExecutionBusyError("派生执行额度已满，本次请求未受理")
        return await self._snapshot(handle)

    async def _check_submission(self, handle: BackgroundTaskHandle, thread_id: str, submission_hash: str) -> None:
        self._check_scope(handle, thread_id)
        frozen = await run_sync_shielded(self._handler.read_input, handle)
        if frozen.submission_hash != submission_hash:
            raise DerivedExecutionConflictError("幂等键已经绑定不同的显式输入")

    @staticmethod
    def _check_scope(handle: BackgroundTaskHandle, thread_id: str) -> None:
        if handle.thread_id != thread_id or (handle.descriptor.kind, handle.descriptor.version) != (
            DerivedExecutionHandler.kind, DerivedExecutionHandler.version,
        ):
            raise DerivedExecutionConflictError("task_id 不属于请求的派生 Thread")

    async def _read_handle(self, session_id: str, thread_id: str, task_id: str) -> BackgroundTaskHandle:
        async with self._store.admission(session_id):
            self._store.resolve_thread(session_id, thread_id)
            handle = self._registry.get_handle(session_id, task_id)
            if handle is None:
                raise LookupError("派生任务不存在")
            self._check_scope(handle, thread_id)
        return handle

    async def get(self, session_id: str, thread_id: str, task_id: str, *, wait_seconds: float = 0) -> DerivedExecutionDTO:
        await self._read_handle(session_id, thread_id, task_id)
        await self._registry.recover_derived_thread(session_id, thread_id)
        if wait_seconds > 0:
            try:
                async with asyncio.timeout(wait_seconds):
                    await self.wait_for_completion(session_id, thread_id, task_id)
            except TimeoutError:
                pass
        return await self._snapshot(await self._read_handle(session_id, thread_id, task_id))

    async def wait_for_completion(self, session_id: str, thread_id: str, task_id: str) -> None:
        # changes 先注册再发出初始信号；读状态和等待之间的提交不会丢失。
        async with aclosing(self._registry.changes(session_id, thread_id=thread_id, kind=self._handler.kind)) as changes:
            async for _ in changes:
                handle = await self._read_handle(session_id, thread_id, task_id)
                if handle.status not in ACTIVE_BACKGROUND_TASK_STATUSES:
                    return

    async def cancel(self, session_id: str, thread_id: str, task_id: str) -> DerivedExecutionDTO:
        await self._read_handle(session_id, thread_id, task_id)
        return await self._snapshot(await self._registry.cancel(session_id, task_id))

    async def read_completed_text(self, receipt: DerivedExecutionDTO, *, max_bytes: int) -> str:
        """内部派生消费者按完成回执读取正文，仍由原 owner 核对引用。"""
        handle = await self._read_handle(receipt.session_id, receipt.thread_id, receipt.task_id)
        result = receipt.result
        if handle.status != "completed" or result is None or result.output_refs_truncated:
            raise ValueError("派生执行没有完整文本结果")

        def read() -> str:
            frozen = self._handler.read_input(handle)
            ids = tuple(ref.item_id for ref in result.output_refs)
            rows = self._saver._storage.storage.read_item_projections(
                handle.session_id, handle.thread_id, checkpoint_ns=frozen.checkpoint_ns, item_ids=ids,
            )
            if tuple((row["item_id"], row["content_hash"]) for row in rows) != tuple(
                (ref.item_id, ref.content_hash) for ref in result.output_refs
            ):
                raise RuntimeError("派生结果与原完成回执不一致")
            text = "".join(str(row["content"]) for row in rows)
            if any(row["content_truncated"] for row in rows) or len(text.encode()) > max_bytes:
                raise ValueError("派生文本超出结果预算")
            return text

        return await run_sync_shielded(read)

    async def usage(self, receipt: DerivedExecutionDTO) -> DerivedUsage | None:
        async with self._store.admission(receipt.session_id):
            handle = self._registry.get_handle(receipt.session_id, receipt.task_id)
            if handle is None:
                raise LookupError("派生用量的原任务不存在")
            self._check_scope(handle, receipt.thread_id)
            frozen = await run_sync_shielded(self._handler.read_input, handle)
            return await run_sync_shielded(self._saver.derived_usage, frozen, self._handler.execution_id(frozen))

    async def _snapshot(self, handle: BackgroundTaskHandle) -> DerivedExecutionDTO:
        frozen = await run_sync_shielded(self._handler.read_input, handle)
        result = await run_sync_shielded(self._handler.completed_result, frozen) if handle.status == "completed" else None
        if handle.status == "completed" and result is None:
            raise RuntimeError("已完成派生任务缺少 canonical 完整结果")
        source = frozen.refs[-1] if frozen.refs else None
        note = handle.metadata.get("status_note")
        return DerivedExecutionDTO(task_id=handle.task_id, session_id=handle.session_id, thread_id=handle.thread_id,
            status=handle.status, created_at=handle.created_at, started_at=handle.started_at, ended_at=handle.ended_at,
            error=bounded_failure_text(note) if handle.status == "failed" and isinstance(note, str) else None,
            source_view_id=frozen.source_view_id, source_last_ref=None if source is None else DerivedItemReferenceDTO(
                session_id=source.session_id, thread_id=source.thread_id, item_id=source.ref_id, content_hash=source.content_hash),
            result=None if result is None else self._result_dto(result))

    @staticmethod
    def _result_dto(result: Mapping[str, object]) -> DerivedExecutionResultDTO:
        dispatch = cast(Mapping[str, str], result["dispatch_ref"])
        outputs = cast(list[Mapping[str, str]], result["output_refs"])
        return DerivedExecutionResultDTO(execution_id=cast(str, result["execution_id"]),
            dispatch_ref=DerivedDispatchReferenceDTO(assembly_id=dispatch["assembly_id"],
                model_call_id=dispatch["sealed_model_call_id"], request_hash=dispatch["request_hash"], reference_hash=dispatch["reference_hash"]),
            output_refs=[DerivedItemReferenceDTO(session_id=ref["session_id"], thread_id=ref["thread_id"],
                item_id=ref["ref_id"], content_hash=ref["content_hash"]) for ref in outputs[:128]],
            output_ref_count=len(outputs), output_refs_truncated=len(outputs) > 128)
