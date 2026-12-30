"""持久任务管理与目标校验；所有修改都回到原工作区任务账本。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import asdict

from backyard_plugin_sdk.request_context import get_current_request_id

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import (
    parse_resource_uri,
    parse_session_thread_uri,
    thread_resource_uri,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from app.schemas.internal_v2.persistent_task import (
    HistoryMemoryActionDTO,
    PersistentTaskChangedDTO,
    PersistentTaskCheckRequest,
    PersistentTaskConfigurationDTO,
    PersistentTaskControlRequest,
    PersistentTaskCreateRequest,
    PersistentTaskDTO,
    PersistentTaskListDTO,
    PersistentTaskNotificationRequest,
    PersistentTaskRunDetailDTO,
    PersistentTaskRunDTO,
    PersistentTaskRunListDTO,
    PersistentTaskUpdateRequest,
    TaskInputConsumptionDTO,
    TaskInputReceiptDTO,
    TaskLifecycle,
    TaskListKind,
    TaskListView,
    TaskThreadTargetDTO,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.persistent_tasks.store import TASK_HISTORY_PAGE_SIZE
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.persistent_tasks.conditions import condition_input
from app.services.orchestration.persistent_tasks.runtime import PersistentTaskRuntime

logger = logging.getLogger(__name__)


class PersistentTaskService:
    def __init__(
        self, *, runtime: PersistentTaskRuntime, sessions: SessionService, history: RolloutCheckpointSaver,
    ) -> None:
        self.runtime = runtime
        self._sessions = sessions
        self._store = runtime.store
        self._history = history

    async def _validate_thread_uri(self, uri: str) -> str:
        resource, session_id, thread_id = parse_session_thread_uri(uri)
        if resource.scope_id != self._sessions.workspace_id:
            raise ValueError("持久任务目标必须属于任务所在工作区")
        if thread_id is None:
            raise ValueError("持久任务目标必须明确 Thread")
        gateway_id = get_current_gateway_id()
        if resource.gateway_authority is not None and resource.gateway_authority != gateway_id:
            raise ValueError("持久任务目标必须属于当前 Gateway")
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.resolve_thread(session_id, thread_id)
        if resource.gateway_authority is None and gateway_id is not None:
            return thread_resource_uri(
                resource.scope_id, session_id, thread_id, gateway_authority=gateway_id,
            )
        return uri

    async def _validate_target(self, configuration: PersistentTaskConfigurationDTO) -> PersistentTaskConfigurationDTO:
        action = configuration.action.model_copy(
            update={"target_uri": await self._validate_thread_uri(configuration.action.target_uri)})
        if isinstance(action, HistoryMemoryActionDTO):
            try:
                action = await self.runtime.confirm_memory_action(action)
            except WorkspaceSessionContextAccessError as error:
                raise ValueError(f"无法确认长期记忆任务的发布目标: {error}") from error
        trigger = configuration.trigger
        if trigger.source_uri is not None:
            trigger = trigger.model_copy(update={"source_uri": await self._validate_thread_uri(trigger.source_uri)})
        condition = configuration.condition
        if condition.model is not None:
            model = condition.model.model_copy(update={"thread_uri": await self._validate_thread_uri(condition.model.thread_uri)})
            if model.history is not None:
                gateway, _, _ = parse_session_thread_uri(model.thread_uri)
                if any(target.gateway_id != gateway.gateway_authority and target.connection_id is None
                       for target in model.history.targets):
                    raise ValueError("完整历史任务的远端工作区需要明确指定连接")
            condition = condition.model_copy(update={"model": model})
        return configuration.model_copy(update={"action": action, "trigger": trigger, "condition": condition})

    def get(self, task_id: str, *, session_id: str | None = None) -> PersistentTaskDTO:
        task = self._store.get(task_id) if session_id is None else self._store.get_for_session(task_id, session_id)
        if task is None:
            raise KeyError(f"持久任务未关联该会话: {task_id}")
        return self._with_runtime(task)

    def _with_runtime(self, task: PersistentTaskDTO) -> PersistentTaskDTO:
        recovering = self.runtime.recovering(task.task_id)
        if task.application_type == "goal":
            return task.model_copy(update={"recovering": recovering, "phase": "recovering" if recovering else task.phase})
        pending = self._store.pending_phase(task.task_id)
        phase = "recovering" if recovering else (pending or ("working" if task.terminal_pending else task.phase))
        return task.model_copy(update={"recovering": recovering, "phase": phase})

    def list(self, session_id: str | None = None) -> list[PersistentTaskDTO]:
        return [self._with_runtime(task) for task in self._store.list(session_id)]

    def targets_thread(self, configuration: PersistentTaskConfigurationDTO, session_id: str, thread_id: str) -> bool:
        """只匹配动作目标，触发来源与判断 Thread 不取得任务管理权。"""
        resource, target_session, target_thread = parse_session_thread_uri(configuration.action.target_uri)
        return (resource.scope_id, target_session, target_thread) == (self._sessions.workspace_id, session_id, thread_id)

    def snapshot(self, session_id: str | None = None, *, view: TaskListView = "all",
                 before: str | None = None, lifecycle: TaskLifecycle | None = None,
                 kind: TaskListKind | None = None) -> PersistentTaskListDTO:
        records = self._store.list(session_id, view=view, before=before, lifecycle=lifecycle, kind=kind)
        next_before = None
        if view == "history" and len(records) > TASK_HISTORY_PAGE_SIZE:
            records = records[:TASK_HISTORY_PAGE_SIZE]
            next_before = records[-1].task_id
        items = [self._with_runtime(task) for task in records]
        return PersistentTaskListDTO(
            items=items, runtime=self.runtime.status(), next_before=next_before,
            session_goal=self._store.goal_snapshot(session_id) if session_id is not None else None,
            active_runs=[run for task in items if task.application_type == "persistent_task"
                         for run in self._store.active_run_summaries(task.task_id)],
        )

    def changed(self, task_id: str, run_id: str | None, session_id: str | None) -> PersistentTaskChangedDTO:
        try:
            task = self._store.get(task_id) if session_id is None else self._store.get_for_session(task_id, session_id)
        except KeyError:
            task = None
        if task is None:
            return PersistentTaskChangedDTO(task_id=task_id)
        return PersistentTaskChangedDTO(task_id=task_id, task=self._with_runtime(task),
                                        run=self._store.run_summary(task_id, run_id) if run_id else None)

    async def create(self, request: PersistentTaskCreateRequest) -> PersistentTaskDTO:
        self.runtime.assert_healthy()
        request = request.model_copy(update={"configuration": await self._validate_target(request.configuration)})
        async with self._sessions.persistent_task_admission(
            self.runtime.configuration_threads(request.configuration, include_sources=False),
        ):
            cursor = await self.runtime.execution_source_cursor(request.configuration)
            task = self._store.create(request, self.runtime.clock(), source_cursor=cursor)
        self.runtime.reconcile_execution_source(task.task_id)
        self.runtime.advancement_changed()
        return self.get(task.task_id)

    def validate_fork_copy_scope(self, source_uri: str, target_uri: str) -> None:
        source, _, _ = parse_session_thread_uri(source_uri, local_gateway_id=get_current_gateway_id())
        target = parse_resource_uri(target_uri, local_gateway_id=get_current_gateway_id())
        if (source.scope_id, source.gateway_authority) != (target.scope_id, target.gateway_authority):
            raise ValueError("自动化任务只能复制到同一工作区")

    async def settle_fork_copies(
        self, key: str, definitions: Mapping[str, object], *, source_uri: str, target_uri: str,
    ) -> dict[str, str]:
        pending: dict[str, str] = {}
        for task_id, definition in definitions.items():
            try:
                await self._copy_fork_definition(key, task_id, definition, source_uri=source_uri, target_uri=target_uri)
            except (KeyError, ValueError, RuntimeError) as error:
                logger.warning("分支 %s 的持续任务 %s 尚未复制: %s", target_uri, task_id, error)
                name = definition.get("name", task_id) if isinstance(definition, Mapping) else task_id
                pending[task_id] = f"{name} · {error}"
        return pending

    def fork_definitions(self, task_ids: list[str], source_uri: str) -> dict[str, object]:
        source, session_id, thread_id = parse_session_thread_uri(source_uri, local_gateway_id=get_current_gateway_id())
        definitions = {}
        for task_id in task_ids:
            task = self._store.get(task_id)
            configuration = task.configuration
            if task.application_type != "persistent_task" or configuration is None or task.lifecycle in {"complete", "terminated"}:
                raise ValueError(f"持续任务不可复制: {task_id}")
            matches = parse_session_thread_uri(
                configuration.action.target_uri, local_gateway_id=get_current_gateway_id(),
            ) == (source, session_id, thread_id)
            if not matches:
                raise ValueError(f"持续任务不属于来源 Thread: {task_id}")
            definitions[task_id] = configuration.model_dump(mode="json")
        return definitions

    def pending_fork_copy_names(self, key: str, definitions: Mapping[str, dict]) -> list[str]:
        return [definition["name"] for task_id, definition in definitions.items() if self._fork_copy_pending(key, task_id)]

    def _fork_copy_pending(self, key: str, task_id: str) -> bool:
        return not self._store.has_creation_key(f"fork:{key}:{task_id}")

    async def _copy_fork_definition(
        self, key: str, task_id: str, definition: object, *, source_uri: str, target_uri: str,
    ) -> None:
        if not self._fork_copy_pending(key, task_id):
            return
        configuration = PersistentTaskConfigurationDTO.model_validate(definition)
        trigger = configuration.trigger
        gateway_id = get_current_gateway_id()
        action = configuration.action.model_copy(update={"target_uri": target_uri})
        if trigger.source_uri is not None and (
            parse_session_thread_uri(trigger.source_uri, local_gateway_id=gateway_id)
            == parse_session_thread_uri(source_uri, local_gateway_id=gateway_id)
        ):
            trigger = trigger.model_copy(update={"source_uri": target_uri})
        await self.create(PersistentTaskCreateRequest(
            idempotency_key=f"fork:{key}:{task_id}", enabled=False,
            configuration=configuration.model_copy(update={"action": action, "trigger": trigger}),
        ))

    async def update(self, task_id: str, request: PersistentTaskUpdateRequest) -> PersistentTaskDTO:
        self.runtime.assert_healthy()
        configuration = await self._validate_target(request.configuration)
        async with self.runtime.locks.lock_for(task_id):
            targets = self.runtime.configuration_threads(configuration, include_sources=False)
            async with self._sessions.persistent_task_admission(targets):
                cursor = await self.runtime.execution_source_cursor(configuration)
                self._store.update(task_id, expected_revision=request.expected_revision, configuration=configuration,
                                   now=self.runtime.clock(), source_cursor=cursor)
            self.runtime.reconcile_execution_source(task_id)
            self.runtime.advancement_changed()
            return self.get(task_id)

    async def control(self, task_id: str, request: PersistentTaskControlRequest) -> PersistentTaskDTO:
        if request.action in {"archive", "keep_visible"}:
            async with self.runtime.locks.lock_for(task_id):
                self._store.set_keep_visible(task_id, expected_sync_version=request.expected_sync_version,
                                             keep_visible=request.action == "keep_visible")
                self._store.publish_task(task_id)
                return self.get(task_id)
        lifecycles: dict[str, TaskLifecycle] = {"pause": "paused", "resume": "active", "terminate": "terminated"}
        lifecycle = lifecycles[request.action]
        async with self.runtime.locks.lock_for(task_id):
            configuration = self._store.get_persistent_task(task_id).configuration
            targets = self.runtime.configuration_threads(configuration, include_sources=False) if lifecycle == "active" else set()
            async with self._sessions.persistent_task_admission(targets):
                cursor = await self.runtime.execution_source_cursor(configuration) if lifecycle == "active" else None
                self._store.control(task_id, expected_revision=request.expected_revision, lifecycle=lifecycle,
                                    now=self.runtime.clock(), source_cursor=cursor)
            self.runtime.reconcile_execution_source(task_id)
            self.runtime.notify(task_id)
            return self.get(task_id)

    async def check(self, task_id: str, request: PersistentTaskCheckRequest | PersistentTaskNotificationRequest) -> PersistentTaskRunDTO:
        self.runtime.assert_healthy()
        async with self.runtime.locks.lock_for(task_id):
            configuration = self._store.get_persistent_task(task_id).configuration
            async with self._sessions.persistent_task_admission(
                self.runtime.configuration_threads(configuration, include_sources=False),
            ):
                run = self._store.trigger(task_id, request, self.runtime.clock(), request_id=get_current_request_id())
            self.runtime.notify(task_id, run.run_id)
            return run

    def runs(self, task_id: str, *, before: str | None = None, limit: int = 50) -> PersistentTaskRunListDTO:
        return self._store.run_page(task_id, before=before, limit=limit)

    @staticmethod
    def _thread_target(uri: str) -> TaskThreadTargetDTO:
        _resource, session_id, thread_id = parse_session_thread_uri(uri)
        if thread_id is None:
            raise RuntimeError("冻结任务引用缺少明确Thread")
        return TaskThreadTargetDTO(session_id=session_id, thread_id=thread_id, uri=uri)

    def run_instructions(self, task_id: str, run_id: str) -> str:
        """只取触发时的任务定义，排除后续编辑、外部触发内容和模型判断。"""
        return self._store.configuration(self._store.run(task_id, run_id)).context.content

    async def inspect_run(self, task_id: str, run_id: str) -> PersistentTaskRunDetailDTO:
        run = self._store.run(task_id, run_id)
        configuration = self._store.configuration(run)
        action = configuration.action
        work_target = self._thread_target(action.target_uri)
        detail = PersistentTaskRunDetailDTO(
            run=run, configuration=configuration,
            check_input=condition_input(configuration, run, workspace_id=self._sessions.workspace_id),
            work_target=work_target,
            evaluation_target=self._thread_target(run.evaluation.thread_uri) if run.evaluation is not None else None,
        )
        delivery = run.delivery
        if delivery is None:
            return detail
        if delivery.source_id != f"persistent-task:{task_id}":
            raise RuntimeError("任务投递回执来源与当前任务不一致")
        if isinstance(action, HistoryMemoryActionDTO):
            # 记忆动作的回执由记忆库提交，动作没有写入目标 Thread 的上下文。
            return detail
        try:
            async with self._sessions.session_read_admission(work_target.session_id):
                await self._sessions.resolve_thread(work_target.session_id, work_target.thread_id)
                if delivery.mailbox_message_id is not None:
                    received = await run_sync_shielded(
                        self.runtime.mailbox.message_under_session_admission,
                        work_target.session_id, work_target.thread_id, delivery.mailbox_message_id,
                    )
                    if received is None or received.source_id != delivery.source_id:
                        raise RuntimeError("任务邮箱回执缺少对应的原消息")
                    return detail.model_copy(update={"action_content": received.content})
                if delivery.input_operation_id is not None:
                    digest = runtime_source_operation_digest(work_target.session_id, work_target.thread_id, run.run_id)
                    if delivery.input_operation_id != f"task:{digest}":
                        raise RuntimeError("任务投递回执与原 Run 输入身份不一致")
                    receipt, content, consumption = await run_sync_shielded(
                        self._history.task_input_delivery_detail, work_target.session_id, work_target.thread_id,
                        operation_id=delivery.input_operation_id, source_id=delivery.source_id,
                    )
                    detail = detail.model_copy(update={
                        "action_content": content, "execution_outcome": receipt.execution_outcome,
                        "input_receipt": TaskInputReceiptDTO.model_validate(asdict(receipt)),
                        "consumption": TaskInputConsumptionDTO(**asdict(consumption)) if consumption is not None else None,
                    })
                    if configuration.context.mode != "state":
                        return detail
                projection = await run_sync_shielded(
                    self._history.runtime_delivery_detail, work_target.session_id, work_target.thread_id,
                    operation_id=run.run_id, source_id=delivery.source_id, item_id=delivery.item_id,
                    source_revision=delivery.source_revision, state_context=configuration.context.mode == "state",
                    execution_id=delivery.execution_id, job_id=delivery.job_id,
                )
        except SessionArchiveConflictError as error:
            if error.code != "thread_deleted":
                raise
            accounting = next((
                entry for entry in self._store.usage_state(task_id).accounted_jobs.values()
                if entry.execution is not None and entry.execution.role == "work"
                and entry.execution.run_id == run_id
            ), None)
            return detail.model_copy(update={"execution_outcome": accounting.outcome if accounting else None})
        return detail.model_copy(update={
            "action_content": projection.content, "execution_outcome": detail.execution_outcome or projection.execution_outcome,
            "consumption": (TaskInputConsumptionDTO(**asdict(projection.consumption))
                            if projection.consumption is not None else detail.consumption),
        })
