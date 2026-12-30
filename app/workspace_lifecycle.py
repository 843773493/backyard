"""工作区生命周期按依赖顺序关闭；失败保留原步骤与存储供同入口重试。"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, contextmanager
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Self

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.maintenance import MaintenanceTask, start_maintenance

from app.core.exceptions import NotFoundError
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import report_failure
from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import workspace_context
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    SessionDeletionPendingError,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.event import Event
from app.schemas.gateway.service_plugin import WorkspacePluginConfigurationDTO
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.config import (
    ConfigRestartRequiredError,
    ConfigSnapshot,
)
from app.services.infrastructure.config.contracts import (
    ConfigApplyRecorder,
    ConfigPublication,
)
from app.services.infrastructure.config.policy import workspace_config_policy
from app.services.infrastructure.config.workspace_plugins import (
    gateway_workspace_bindings,
    plugin_resource_kinds_for_usage,
    workspace_host_binding_for,
    workspace_plugin_bindings_for_root,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayTransportConnection,
)
from app.services.infrastructure.persistent_tasks.goal_import import (
    require_current_goals,
)
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    HISTORY_PRUNE_INTERVAL,
)

if TYPE_CHECKING:
    from app.container import AppContainer
    from app.services.business.session_service import SessionService
    from app.services.infrastructure.workspace_state_store.collaboration_maintenance import (
        CollaborationMaintenance,
    )

logger = logging.getLogger(__name__)
CloseAction = Callable[[], Awaitable[None] | None]
WORKSPACE_ACTIVITY_RETRY_BASE_SECONDS = 1
WORKSPACE_ACTIVITY_RETRY_MAX_SECONDS = 30

@contextmanager
def _workspace_startup_stage(container: AppContainer, stage: str):
    started = time.monotonic()
    logger.info("Workspace 启动阶段 begin: workspace_id=%s stage=%s",
                container.workspace_id, stage)
    yield
    logger.info("Workspace 启动阶段 end: workspace_id=%s stage=%s elapsed=%.3fs",
                container.workspace_id, stage, time.monotonic() - started)


async def _prune_workspace_activity(container: AppContainer) -> None:
    # 原周期任务持有worker到结算；关闭不能在DELETE仍等待写锁时释放存储。
    # TODO(5.4)：原生I/O不可抢占，其它同步活动读写和整个进程退出仍须单独核实。
    removed = await run_sync_shielded(container.workspace_activity_service.prune)
    if removed:
        logger.info("清理 Workspace 会话活动事件: removed=%s", removed)


async def _prune_workspace_config_events(container: AppContainer) -> None:
    removed = await run_sync_shielded(partial(_prune_workspace_config_events_sync, container))
    if removed:
        logger.info("清理 Workspace 配置事件: removed=%s", removed)


def _prune_workspace_config_events_sync(container: AppContainer) -> int:
    store = container.workspace_activity_service.store
    pending = store.get_pending_config_candidate(config_domain="workspace")
    event = store.latest_config_attempt_event(
        config_domain="workspace", candidate_id=pending.candidate_id,
        attempt_id=pending.last_attempt_id,
    ) if pending is not None else None
    return store.prune_config_events(
        config_domain="workspace", retain_from=event.event_seq if event is not None else None,
    )


async def _prune_html_snapshots(container: AppContainer) -> None:
    removed = await container.html_snapshot_store.prune_html_snapshots()
    if removed:
        logger.info("清理 Workspace HTML 快照: removed=%s", removed)


def _request_log_recovery(container: AppContainer) -> Callable[[], Awaitable[None]]:
    resolver = container.session_service.path_resolver
    after = ""

    async def recover() -> None:
        nonlocal after
        nodes = await run_sync_shielded(resolver.maintenance_node_range, after=after, limit=64)
        failures: list[Exception] = []
        for session_id, active in nodes:
            after = session_id
            if not active:
                continue
            try:
                async with asyncio.timeout(0.1):
                    async with container.session_service.session_read_admission(session_id):
                        await run_sync_shielded(container.llm_request_log_reader.recover_session, session_id)
            except (TimeoutError, SessionDeletionPendingError, NotFoundError, KeyError):
                # 仍由原操作持有准入，下轮目录遍历重试。
                continue
            except Exception as error:  # noqa: BLE001 — 保留故障并继续其它 Session。
                failures.append(error)
        if len(nodes) < 64:
            after = ""
        if failures:
            raise ExceptionGroup("请求日志恢复存在失败", failures)

    return recover


async def _expire_draft_attachments(container: AppContainer) -> None:
    removed = await container.attachment_blob_store.expire_draft_uploads(messages=container.checkpointer)
    if removed:
        logger.info("清理 Workspace 过期未发送附件: removed=%s", removed)


async def _prune_rollout_history_storage(container: AppContainer) -> None:
    removed = await container.rollout_checkpoint_runtime.prune_rollout_history_storage(
        background_tasks=container.background_task_registry,
    )
    if removed:
        logger.info("回收 Workspace rollout 的旧运行载荷与无引用详情: removed=%s", removed)


async def _prune_collaboration_payloads(sessions: SessionService, schedule: CollaborationMaintenance) -> int:
    resolver = sessions.path_resolver
    if (after := await run_sync_shielded(schedule.bootstrap_after)) is not None:
        nodes = await run_sync_shielded(resolver.maintenance_node_range, after=after, limit=16)
        await run_sync_shielded(
            schedule.bootstrap_page, after, tuple(session_id for session_id, active in nodes if active),
            nodes[-1][0] if len(nodes) == 16 else None,
        )

    def prune_session(session_id: str) -> int:
        position = schedule.position(session_id)
        if position is None:
            return 0
        if position == 0:
            with resolver.control_access.open(session_id, read_only=True) as control:
                if control.get_collaboration_ledger_revision() == 0:
                    schedule.forget(session_id)
                    return 0
        with resolver.control_access.open(session_id) as control:
            last, more, retained, released = control.retire_collaboration_payloads(after=position, limit=16)
        schedule.advance(session_id, last, more, retained)
        return released

    released = 0
    failures: list[Exception] = []
    for session_id in await run_sync_shielded(schedule.due, 8):
        try:
            async with AsyncExitStack() as scope:
                try:
                    async with asyncio.timeout(0.05):
                        await scope.enter_async_context(sessions.session_write_admission(session_id))
                except TimeoutError:
                    await run_sync_shielded(schedule.defer, session_id)
                    continue
                except (NotFoundError, SessionDeletionPendingError):
                    await run_sync_shielded(schedule.forget, session_id)
                    continue
                released += await run_sync_shielded(prune_session, session_id)
        except Exception as error:  # noqa: BLE001 — 保留本 Session 的待办并继续其它 Session。
            error.add_note(f"清理团队投递快照失败: session_id={session_id}")
            failures.append(error)
            await run_sync_shielded(schedule.defer, session_id)
    if failures:
        raise ExceptionGroup("团队投递快照维护存在失败", failures)
    if released:
        logger.info("回收团队投递正文: released_bytes=%s", released)
    return released


def _report_maintenance_failure(task_id: str, identity: object, elapsed_ms: float, error: Exception) -> None:
    report_failure(error, detail=(
        f"Workspace周期维护失败: workspace_id={identity} task={task_id} elapsed_ms={elapsed_ms:.1f}"
    ), diagnostic_logger=logger)


async def _retry_pending_fork_exports_periodically(container: AppContainer) -> None:
    while True:
        try:
            await container.session_context_fork_service.retry_pending_remote_exports()
        except Exception:
            # 来源传输异常由 owner 记录为 durable pending；逃逸到这里的是非法状态，必须暴露。
            logger.exception("fork export cleanup 遇到未处理错误，停止周期恢复")
            raise
        await asyncio.sleep(1)


async def _drain_workspace_jobs(container: AppContainer) -> None:
    container.persistent_task_runtime.close_admission()
    await container.persistent_task_runtime.drain_actions()
    await container.job_service.shutdown()


class WorkspaceLifespan:
    def __init__(self, container: AppContainer) -> None:
        self.container = container
        self._usage_scope = LifetimeScope(f"provider-usage:{container.workspace_id}")
        self._maintenance_scope = LifetimeScope(f"workspace-maintenance:{container.workspace_id}")
        self._close_requested = asyncio.Event()
        self._close_result: asyncio.Future[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._activated: asyncio.Event | None = None
        self._business_ready: asyncio.Future[None] | None = None
        self._closing_before_activation = False
        self._owner: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._remove_resource_activity_listener: Callable[[], None] | None = None
        self._activity_delivery_task: asyncio.Future[object] | None = None
        self._activity_delivered_revision = -1
        self._activity_delivery_wakeup = asyncio.Event()
        self._idle_wakeup = asyncio.Event()
        container.workspace_residency.add_listener(self._on_workspace_activity)
        container.workspace_residency.bind_handoff(self._wait_for_workspace_activity)
        container.workspace_residency.add_usage_listener(self._on_workspace_usage)
        self._steps: deque[tuple[str, CloseAction]] = deque([
            ("team.close_admission", container.team_lifecycle.close_admission),
            ("voice_calls.close", container.voice_calls.close),
            ("search.close", container.workspace_search_service.aclose),
            ("navigation_operations.stop", container.session_catalog_service.operations.stop),
            ("thread_archives.close", container.session_service.close_thread_archives),
            ("thread_deletion.close", container.thread_deletion.close),
            ("jobs.close_admission", partial(_drain_workspace_jobs, container)),
            ("jobs.drain_finalizations", container.job_service.drain_finalizations),
            ("team.stop", container.team_lifecycle.stop),
            ("persistent_tasks.stop", container.persistent_task_runtime.stop),
            ("node_debug.close", container.node_debug_service.close),
            ("terminal_completion_notification.shutdown", container.terminal_completion_notification_service.shutdown),
            ("activity.unregister", partial(container.job_event_bus.unregister_durable_listener, self.record_session_activity)),
            ("delegated_result_delivery.unregister", partial(container.job_event_bus.unregister_durable_listener, container.delegated_result_delivery.on_event)),
            ("delegated_result_delivery.stop", container.delegated_result_delivery.stop),
            ("communication.unregister", partial(container.job_event_bus.unregister_durable_listener, container.session_communication_service.observations.on_event)),
            ("communication.stop", container.session_communication_service.stop),
            ("plugin_hooks.close", container.plugin_hooks.close),
            ("llm_requests.flush", partial(run_sync_shielded, container.llm_request_log_reader.pending.flush, close=True)),
            ("config.close", container.config_service.close),
            ("background_tasks.stop", container.background_task_registry.stop),
            ("runtime.shutdown", container.agent_execution_service.shutdown),
            ("compaction_policy.close", container.summarization_compactor.close),
            ("memory.close", container.memory_store.close),
            ("workspace_git.stop", container.workspace_service.git.stop),
            ("resource_platform.close", container.resource_platform.close),
            ("tool_test.shutdown", container.tool_test_service.shutdown),
            ("provider_usage.close", container.provider_usage.aclose),
            ("provider_usage.scope", self._usage_scope.close),
            ("trace_recorder.stop", container.trace_event_recorder.stop),
            ("trace_store.close", container.trace_event_store.close),
            ("mcp_connections.close", container.mcp_connection_service.close),
            ("thread_recovery.stop", container.thread_recovery.stop),
            ("activity.close", partial(run_sync_shielded, container.workspace_activity_service.close)),
            ("rollout.close", partial(run_sync_shielded, container.rollout_checkpoint_runtime.close)),
            ("mcp_catalog.shutdown", container.mcp_catalog_owner.shutdown),
            ("workspace_service.stop", container.workspace_service.stop),
            ("context_transport.close", container.workspace_session_context_transport.aclose),
            ("terminal_transport.close", container.terminal_plugin_client.aclose),
            ("browser_transport.close", container.browser_plugin_client.aclose),
            ("workspace_service.close", partial(run_sync_shielded, container.workspace_service.close)),
            ("workspace_source.close", container.workspace_source_owner.close),
            ("attachments.close_admission", container.attachment_blob_store.close_admission),
            ("attachments.close", partial(run_sync_shielded, container.attachment_blob_store.close)),
        ])

    @property
    def closed(self) -> bool:
        return not self._steps and self._maintenance_scope.is_closed

    @property
    def pending_close_stage(self) -> str:
        if not self._maintenance_scope.is_closed:
            return "periodic_tasks"
        return self._steps[0][0] if self._steps else "closed"

    async def start(self) -> None:
        if self._owner is not None:
            raise RuntimeError("WorkspaceLifespan不能重复启动")
        self._loop = asyncio.get_running_loop()
        self._remove_resource_activity_listener = self.container.external_resource_leases.add_activity_listener(
            self._on_external_resource_activity,
        )
        self.container.workspace_session_context_transport.requests.bind_workspace_loop()
        self._ready = asyncio.get_running_loop().create_future()
        self._activated = asyncio.Event()
        self._business_ready = asyncio.get_running_loop().create_future()
        self._ready.add_done_callback(lambda result: None if result.cancelled() else result.exception())
        # MCP的AnyIO scope从创建到重试关闭始终留在同一任务。
        self._owner = asyncio.create_task(self._run(), name=f"workspace-lifespan:{self.container.workspace_id}")
        self._owner.add_done_callback(self._report_owner_failure)
        await asyncio.shield(self._ready)

    def _report_owner_failure(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except BaseException as error:
            for result in (self._ready, self._business_ready, self._close_result):
                if result is not None and not result.done():
                    result.set_exception(error)
            logger.error("Workspace生命周期owner失败: task=%s", task.get_name(),
                         exc_info=(type(error), error, error.__traceback__))

    def activate_after_http_startup(self) -> None:
        if self._activated is None:
            raise RuntimeError("Workspace lifespan 尚未准备 listener 启动阶段")
        self._activated.set()

    async def wait_business_ready(self) -> None:
        if self._business_ready is None:
            raise RuntimeError("Workspace lifespan 尚未启动")
        await asyncio.shield(self._business_ready)

    async def _run(self) -> None:
        if self._ready is None:
            raise RuntimeError("Workspace生命周期缺少启动回执")
        activated = self._activated
        business_ready = self._business_ready
        if activated is None or business_ready is None:
            raise RuntimeError("Workspace生命周期缺少 listener 启动阶段")
        try:
            await self._prepare_start()
        except Exception as error:  # noqa: BLE001 - 原启动错误交给调用方，原 owner 仍接管关闭。
            self._ready.set_exception(error)
        else:
            self._ready.set_result(None)
        if self._ready.exception() is None:
            await activated.wait()
            if self._closing_before_activation:
                business_ready.set_exception(RuntimeError("Workspace 在 listener-ready 前关闭"))
            else:
                try:
                    await self._start()
                except Exception as error:
                    business_ready.set_exception(error)
                    logger.exception("Workspace MCP 启动失败: workspace_id=%s", self.container.workspace_id)
                else:
                    business_ready.set_result(None)
        while True:
            await self._close_requested.wait()
            self._close_requested.clear()
            result = self._close_result
            if result is None:
                raise RuntimeError("Workspace生命周期缺少关闭回执")
            try:
                await self._close()
            except BaseException as error:
                result.set_exception(error)
                if isinstance(error, asyncio.CancelledError):
                    raise
            else:
                result.set_result(None)
                return

    async def close(self) -> None:
        if self.closed:
            if self._owner is not None:
                await self._owner
            return
        if self._owner is None:
            raise RuntimeError("Workspace生命周期尚未启动")
        if self._owner.done():
            await self._owner
            raise RuntimeError("Workspace生命周期owner已退出但仍有未关闭步骤")
        if self._activated is not None and not self._activated.is_set():
            self._closing_before_activation = True
            self._activated.set()
        if self._close_result is None or self._close_result.done():
            self._close_result = asyncio.get_running_loop().create_future()
            self._close_result.add_done_callback(lambda result: None if result.cancelled() else result.exception())
            self._close_requested.set()
        await asyncio.shield(self._close_result)
        await self._owner

    async def _close(self) -> None:
        # TODO(5.4)：同步阻塞与外部终止核实仍待收口；Backend到期不取消原步骤。
        if self._remove_resource_activity_listener is not None:
            self._remove_resource_activity_listener()
            self._remove_resource_activity_listener = None
        with workspace_context(self.container.workspace_id, self.container.workspace_root,
                               session_catalog=self.container.session_catalog):
            close_started = time.monotonic()
            logger.info("Workspace关闭阶段 begin: workspace_id=%s stage=periodic_tasks",
                        self.container.workspace_id)
            await self._maintenance_scope.close()
            logger.info("Workspace关闭阶段 end: workspace_id=%s stage=periodic_tasks elapsed=%.3fs",
                        self.container.workspace_id, time.monotonic() - close_started)
            while self._steps:
                stage, action = self._steps[0]
                step_started = time.monotonic()
                logger.info("Workspace关闭阶段 begin: workspace_id=%s stage=%s",
                            self.container.workspace_id, stage)
                try:
                    result = action()
                    if inspect.isawaitable(result):
                        await result
                except BaseException:
                    logger.exception("Workspace关闭未完成，保留当前步骤及后续依赖: workspace_id=%s stage=%s",
                                     self.container.workspace_id, stage)
                    raise
                self._steps.popleft()
                logger.info("Workspace关闭阶段 end: workspace_id=%s stage=%s elapsed=%.3fs",
                            self.container.workspace_id, stage, time.monotonic() - step_started)

    async def __aenter__(self) -> Self:
        try:
            await self.start()
            self.activate_after_http_startup()
            await self.wait_business_ready()
        except BaseException as error:
            try:
                await self.close()
            except BaseException as close_error:  # noqa: BLE001 - 保留启动和清理原错。
                raise BaseExceptionGroup("工作区启动及关闭均失败", [error, close_error]) from None
            raise
        return self

    async def __aexit__(self, _kind, error, _traceback) -> None:
        try:
            await self.close()
        except BaseException as close_error:
            if error is not None:
                raise BaseExceptionGroup("工作区生命周期及关闭均失败", [error, close_error]) from None
            raise

    async def record_session_activity(self, event: Event) -> None:
        if event.type not in {"job_started", "job_completed", "job_failed", "job_cancelled"}:
            return
        job = await self.container.job_service.get(event.job_id)
        status = {
            "job_started": "running",
            "job_completed": "completed",
            "job_failed": "failed",
            "job_cancelled": "cancelled",
        }[event.type]
        summary = {
            "running": "任务运行中",
            "completed": "任务完成",
            "failed": "任务失败",
            "cancelled": "任务已取消",
        }[status]
        self.container.workspace_activity_service.append(
            event_id=event.event_id,
            session_id=job.session_id,
            thread_id=job.thread_id,
            job_id=job.job_id,
            status=status,
            summary=summary,
            occurred_at=event.timestamp.isoformat(),
        )


    async def _prepare_start(self) -> None:
        container = self.container
        with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
            with _workspace_startup_stage(container, "session_catalog.verify_registered_date_directories"):
                async with NavigationTopologyGate(container.session_catalog.sessions_root).shared():
                    await run_sync_shielded(
                        container.session_service.path_resolver.catalog_store.verify_registered_date_directories
                    )
                    await run_sync_shielded(require_current_goals, container.session_service.path_resolver)
            with _workspace_startup_stage(container, "execution_queue_service.check_legacy_inputs"):
                await container.execution_queue_service.check_legacy_inputs()
            container.config_service.validate_workspace_config()
            with _workspace_startup_stage(container, "workspace_service.start"):
                await container.workspace_service.start()
            container.config_service.set_mcp_configuration_guard(container.mcp_catalog_owner.guard_configuration)

    async def _start(self) -> None:
        container = self.container
        operations = container.session_catalog_service.operations
        with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
            with _workspace_startup_stage(container, "provider_usage.open"):
                # 外接 Backend 也有进程代次，只有托管启动合同指定了可接收账目的 Gateway。
                managed_gateway = os.environ.get("BACKYARD_GATEWAY_ID")
                generation = os.environ["BACKYARD_BACKEND_GENERATION"] if managed_gateway else None
                await container.provider_usage.start(
                    gateway_id=managed_gateway or get_current_gateway_id() or "",
                    gateway_url=GatewayTransportConnection(
                        gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"), config_service=container.config_service,
                    ).resolve_gateway_url() if generation else None,
                    headers={
                        "X-Local-Token": get_gateway_local_token(),
                        "X-Backyard-Backend-Generation": generation,
                    } if generation else {},
                    scope=self._usage_scope,
                )
            container.plugin_hooks.start()
            await self._start_mcp()
            with _workspace_startup_stage(container, "workspace_residency.reconcile"):
                await self._synchronize_workspace_activity()
            self._maintenance_scope.start_task(
                self._watch_workspace_idle, label="workspace-idle-deadline",
            )
            with _workspace_startup_stage(container, "workspace_file_resource_registry.start"):
                await container.workspace_file_resource_registry.start()
            removed = await run_sync_shielded(container.workspace_activity_service.prune)
            if removed:
                logger.info("启动时清理 Workspace 会话活动事件: removed=%s", removed)

            async def apply_config_candidate(
                previous: ConfigSnapshot,
                candidate: ConfigSnapshot,
                scope: LifetimeScope,
                record_side_effect: ConfigApplyRecorder,
            ) -> ConfigPublication:
                previous_config = container.config_service.config_from_snapshot(previous)
                candidate_config = container.config_service.config_from_snapshot(candidate)
                policy = workspace_config_policy()
                restart_paths = policy.restart_paths(policy.changed_paths(previous_config, candidate_config))
                restart_sections = tuple(dict.fromkeys(
                    path.strip("/").split("/")[0]
                    for path in restart_paths
                    if path != "/"
                ))
                previous_bindings = workspace_plugin_bindings_for_root(
                    previous_config, workspace_root=container.workspace_root,
                )
                candidate_bindings = workspace_plugin_bindings_for_root(
                    candidate_config, workspace_root=container.workspace_root,
                )
                team_binding = workspace_host_binding_for(candidate_bindings)
                container.team_lifecycle.validate_change(team_binding)
                if restart_sections:
                    raise ConfigRestartRequiredError(
                        "候选配置包含需要重启工作区后端的 section: "
                        + ", ".join(restart_sections),
                        changed_sections=restart_sections,
                    )
                activate_mcp: ConfigPublication = lambda: None
                mcp_tool_names = container.mcp_catalog_owner.get_tool_ids()
                plugin_switches, plugin_reconnects = container.mcp_catalog_owner.plugin_configuration_switches(
                    previous_config, candidate_config,
                )
                if (previous_config.get("mcp") != candidate_config.get("mcp")
                        or gateway_workspace_bindings(previous_bindings) != gateway_workspace_bindings(candidate_bindings)
                        or plugin_switches):
                    activate_mcp, mcp_tool_names = await container.mcp_catalog_owner.prepare_config(
                        candidate_config.get("mcp"), scope, record_side_effect,
                        plugin_bindings=candidate_bindings,
                        reconnect_server_ids=frozenset(plugin_reconnects),
                    )
                container.config_service.validate_candidate(candidate, mcp_tool_names=mcp_tool_names)

                watch_worktrees = candidate_config.get("runtime", {}).get("workspace", {}).get("git", {}).get("realtime_worktrees", [])

                def activate() -> None:
                    activate_mcp()
                    container.team_lifecycle.publish(team_binding)
                    container.config_service.set_mcp_tool_names(mcp_tool_names)
                    container.workspace_service.git.configure_watches(watch_worktrees)

                return activate

            with _workspace_startup_stage(container, "config_service.start_watching"):
                await container.config_service.start_watching(
                    candidate_applier=apply_config_candidate,
                    shadow_reconcile=container.resource_platform.prepare_config,
                )
            config = container.config_service.config_from_snapshot(container.config_service.get_active_snapshot())
            git = container.workspace_service.git
            git.configure_watches(config.get("runtime", {}).get("workspace", {}).get("git", {}).get("realtime_worktrees", []))
            git.start(container.workspace_file_watch_service, container.workspace_service.file_operations)
            with _workspace_startup_stage(container, "trace_event_recorder.start"):
                await container.trace_event_recorder.start()
            with _workspace_startup_stage(container, "job_event_bus.register_durable_listeners"):
                await container.job_event_bus.register_durable_listener(container.delegated_result_delivery.on_event)
                await container.job_event_bus.register_durable_listener(self.record_session_activity)
            with _workspace_startup_stage(container, "session_context_fork_service.register_prepared_sessions"):
                registered = await container.session_context_fork_service.register_prepared_sessions()
            if registered:
                logger.info("已登记 %s 个未发布 context fork Thread", registered)
            with _workspace_startup_stage(container, "attachment_blob_store.recover_pending_ingests"):
                recovered_ingests = await container.attachment_blob_store.recover_pending_ingests(messages=container.checkpointer)
            if recovered_ingests:
                logger.info("已按持久 operation 收敛 %s 个附件上传 pin", recovered_ingests)
            with _workspace_startup_stage(container, "workspace_file_transfers.recover_attachment_deliveries"):
                await container.workspace_service.file_operations.upload_receiver.attachment_transfers.recover()
            with _workspace_startup_stage(container, "attachment_blob_store.reconcile_runtime_bindings"):
                await container.attachment_blob_store.reconcile_runtime_bindings(
                    messages=container.checkpointer,
                    is_current=container.thread_residency_tracker.is_current_runtime_binding,
                )
            with _workspace_startup_stage(container, "attachment_blob_store.process_pending_directories"):
                released = await container.attachment_blob_store.process_pending_directories()
            if released:
                logger.info("已按目录基线释放 %s 个无修改附件工作副本", len(released))
            with _workspace_startup_stage(container, "agent_execution_service.start"):
                await container.agent_execution_service.start(managed_gateway=managed_gateway)
            with _workspace_startup_stage(container, "job_event_bus.register_observation_listener"):
                await container.job_event_bus.register_durable_listener(container.session_communication_service.observations.on_event)
            with _workspace_startup_stage(container, "session_communication_service.start"):
                await container.session_communication_service.start()
            with _workspace_startup_stage(container, "thread_recovery.start"):
                await container.start_thread_recovery(self._maintenance_scope)
            with _workspace_startup_stage(container, "persistent_task_runtime.start"):
                await container.persistent_task_runtime.start(scheduling_open=lambda: container.job_service.accepting_jobs)
                container.runtime_service.on_admission_reopened = container.persistent_task_runtime.advancement_changed
            with _workspace_startup_stage(container, "terminal_completion_notification_service.start"):
                await container.terminal_completion_notification_service.start()
            with _workspace_startup_stage(container, "navigation_operations.start"):
                await operations.start()
            if container.settle_previous_team_disable is not None and not container.workspace_config_committed.is_set():
                # 上一修订仍为已提交的停用。先结清旧输入，再允许此次启用提交。
                with _workspace_startup_stage(container, "workspace_team.settle_previous_disable"):
                    await container.settle_previous_team_disable()
            if container.team_lifecycle.binding is not None:
                self._maintenance_scope.start_task(self._activate_team, label="workspace-team-activation")
            logger.info(
                "导航 queue worker 已取得 owner 并完成恢复: workspace_id=%s state=%s",
                container.workspace_id,
                operations.worker_state,
            )
            await container.agent_memory_service.observe_remote_history(self._maintenance_scope)
            self._maintenance_scope.start_task(self._run_idle_compaction, label="thread-idle-compaction")
            self._maintenance_scope.start_task(partial(
                container.derived_execution_service.observe_prediction_authorization,
                container.message_stream_store.invalidate_composer_prediction,
            ), label="composer-prediction-authorization")
            interval_ms = 3_600_000
            start_maintenance(
                [
                    MaintenanceTask(
                        "workspace-activity-prune", interval_ms, False,
                        partial(_prune_workspace_activity, container),
                    ),
                    MaintenanceTask(
                        "workspace-config-events-prune", interval_ms, False,
                        partial(_prune_workspace_config_events, container),
                    ),
                    MaintenanceTask("workspace-request-log-recovery", 60_000, True, _request_log_recovery(container)),
                    MaintenanceTask(
                        "workspace-html-snapshot-prune", interval_ms, False,
                        partial(_prune_html_snapshots, container),
                    ),
                    MaintenanceTask(
                        "workspace-draft-attachment-expire", interval_ms, False,
                        partial(_expire_draft_attachments, container),
                    ),
                    MaintenanceTask(
                        "workspace-session-copy-expire", interval_ms, True,
                        container.session_context_fork_service.workspace_copy.collect_abandoned,
                    ),
                    MaintenanceTask(
                        "workspace-rollout-history-storage-prune",
                        HISTORY_PRUNE_INTERVAL // timedelta(milliseconds=1), False,
                        partial(_prune_rollout_history_storage, container),
                    ),
                    MaintenanceTask(
                        "workspace-collaboration-payload-prune", 10_000, True,
                        partial(_prune_collaboration_payloads, container.session_service,
                                container.workspace_activity_service.store.collaboration_maintenance),
                    ),
                    MaintenanceTask(
                        "workspace-compaction-policy-prune", interval_ms, False,
                        container.summarization_compactor.prune_policy,
                    ),
                    MaintenanceTask(
                        "workspace-message-stream-retire", 60_000, False,
                        partial(
                            container.message_stream_store.retire_settled_streams,
                            container.checkpointer, container.session_service.message_stream_retirement_admission,
                        ),
                    ),
                    MaintenanceTask(
                        "browser-orphan-sweep", 1000, True,
                        container.browser_resource_owner.sweep_orphans,
                    ),
                ],
                scope=self._maintenance_scope,
                identity=container.workspace_id,
                report_error=_report_maintenance_failure,
            )
            self._maintenance_scope.start_task(
                partial(_retry_pending_fork_exports_periodically, container),
                label="fork-export-cleanup",
            )

    async def _run_idle_compaction(self) -> None:
        container = self.container
        await container.workspace_config_committed.wait()
        compactor = container.summarization_compactor
        if compactor.idle is not None:
            await compactor.idle.run(container.job_service.claim_idle_thread_derivation, compactor.prepare_idle_at_deadline)

    async def _activate_team(self) -> None:
        container = self.container
        await container.workspace_config_committed.wait()
        if not self._close_requested.is_set():
            container.team_lifecycle.start(self._publish_team_change)

    def _publish_team_change(self) -> None:
        if os.environ.get("BACKYARD_BACKEND_GENERATION") and self._maintenance_scope.state == "open":
            self._maintenance_scope.start_task(self._notify_team_change, label="workspace-team-state")

    async def _notify_team_change(self) -> None:
        try:
            await self.container.config_service.notify_gateway_workspace_plugins(
                workspace_id=self.container.workspace_id, change_id="team-state",
            )
        except (httpx.HTTPError, ValueError, RuntimeError) as error:
            logger.warning("Gateway 未接收团队状态通知: workspace_id=%s error=%s", self.container.workspace_id, error)

    def _on_workspace_activity(self, _snapshot: object) -> None:
        if not os.environ.get("BACKYARD_BACKEND_GENERATION") or self._maintenance_scope.state != "open":
            return
        self._activity_delivery_wakeup.set()
        task = self._activity_delivery_task
        if task is None or task.done():
            self._activity_delivery_task = self._maintenance_scope.start_task(
                self._deliver_workspace_activity, label="workspace-runtime-activity-handoff",
            )

    async def _wait_for_workspace_activity(self, revision: int) -> None:
        if self._activity_delivered_revision >= revision or not os.environ.get("BACKYARD_BACKEND_GENERATION"):
            return
        task = self._activity_delivery_task
        if task is None or self._maintenance_scope.state != "open":
            raise RuntimeError("工作区尚未接入插件活动交接，无法接纳新资源")
        try:
            async with asyncio.timeout(30):
                await asyncio.shield(task)
        except TimeoutError as error:
            raise TimeoutError(
                f"等待工作区插件激活超时: workspace_id={self.container.workspace_id}, revision={revision}"
            ) from error
        if self._activity_delivered_revision < revision:
            raise RuntimeError(f"工作区活动交接尚未完成: revision={revision}")

    async def _deliver_workspace_activity(self) -> None:
        container = self.container
        generation = os.environ["BACKYARD_BACKEND_GENERATION"]
        retry_seconds = WORKSPACE_ACTIVITY_RETRY_BASE_SECONDS
        self._activity_delivery_wakeup.clear()
        while True:
            snapshot = container.workspace_residency.snapshot()
            if snapshot.activity_revision <= self._activity_delivered_revision:
                return
            request_id = f"workspace-activity-{container.workspace_id}-{snapshot.activity_revision}"
            try:
                response, _ = await container.config_service.gateway_requests.request(
                    GatewayCall.WRITE,
                    f"/api/internal/service-plugins/workspaces/{container.workspace_id}/activity",
                    json_body={
                        "activity_revision": snapshot.activity_revision,
                        "active": snapshot.gateway_active,
                    },
                    target_headers={"X-Backyard-Backend-Generation": generation},
                    request_id=request_id,
                )
                response.raise_for_status()
                receipt = APIResponse[bool].model_validate_json(response.content)
                if receipt.code != 0 or receipt.request_id != request_id or receipt.data is not True:
                    raise RuntimeError(
                        "Gateway 工作区活动交接缺少当前修订回执: "
                        f"workspace_id={container.workspace_id}, revision={snapshot.activity_revision}"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — 保留最新状态并沿原交接继续重试。
                logger.warning(
                    "Gateway 工作区活动交接失败，将重试: workspace_id=%s revision=%s error=%s",
                    container.workspace_id, snapshot.activity_revision, error,
                )
                try:
                    await asyncio.wait_for(
                        self._activity_delivery_wakeup.wait(), timeout=retry_seconds,
                    )
                except TimeoutError:
                    pass
                self._activity_delivery_wakeup.clear()
                retry_seconds = min(retry_seconds * 2, WORKSPACE_ACTIVITY_RETRY_MAX_SECONDS)
                continue
            self._activity_delivered_revision = snapshot.activity_revision
            self._activity_delivery_wakeup.clear()
            retry_seconds = WORKSPACE_ACTIVITY_RETRY_BASE_SECONDS

    def _on_workspace_usage(self, _snapshot: object) -> None:
        if self._maintenance_scope.state == "open":
            self._idle_wakeup.set()

    def _on_external_resource_activity(self, _active: frozenset[str]) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._apply_external_resource_activity)

    def _apply_external_resource_activity(self) -> None:
        if self._maintenance_scope.state == "open":
            kinds = self.container.external_resource_leases.active_kinds
            self.container.workspace_residency.set_active_kinds(plugin_resource_kinds_for_usage(kinds))

    async def _synchronize_workspace_activity(self) -> None:
        self._apply_external_resource_activity()
        self.container.workspace_residency.reconcile_idle()
        self._notify_workspace_activity()

    def _notify_workspace_activity(self) -> None:
        if os.environ.get("BACKYARD_BACKEND_GENERATION"):
            self._on_workspace_activity(self.container.workspace_residency.snapshot())

    async def _watch_workspace_idle(self) -> None:
        residency = self.container.workspace_residency
        while True:
            snapshot = residency.snapshot()
            if snapshot.active or not snapshot.gateway_active:
                self._idle_wakeup.clear()
                await self._idle_wakeup.wait()
                continue
            remaining = max(0.0, residency.idle_timeout_seconds - snapshot.idle_seconds)
            if remaining <= 0:
                if residency.idle_release_due(expected_revision=snapshot.activity_revision):
                    residency.reconcile_idle()
                continue
            self._idle_wakeup.clear()
            try:
                await asyncio.wait_for(self._idle_wakeup.wait(), timeout=remaining)
            except TimeoutError:
                pass

    async def _start_mcp(self) -> None:
        container = self.container
        with workspace_context(container.workspace_id, container.workspace_root,
                               session_catalog=container.session_catalog):
            bindings = workspace_plugin_bindings_for_root(
                container.config_service.get_snapshot().to_dict(),
                workspace_root=container.workspace_root,
            )
            bindings = gateway_workspace_bindings(bindings)
            if bindings:
                gateway_url = GatewayTransportConnection(
                    gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"),
                    config_service=container.config_service,
                ).resolve_gateway_url()
                async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
                    response = await client.post(
                        f"{gateway_url}/api/internal/service-plugins/workspaces/"
                        f"{container.workspace_id}/refresh",
                        params={"wait_for_handoff": "true"},
                        json={"bindings": [binding.model_dump(mode="json") for binding in bindings]},
                        headers={
                            "X-Local-Token": get_gateway_local_token(),
                            "X-Backyard-Backend-Generation": os.environ["BACKYARD_BACKEND_GENERATION"],
                        },
                    )
                    response.raise_for_status()
                    state = APIResponse[WorkspacePluginConfigurationDTO].model_validate_json(response.content).data
                if state is None or state.workspace_id != container.workspace_id or state.state not in {"ready", "failed"}:
                    raise RuntimeError(
                        f"Gateway 未完成原工作区插件配置交接: {state!r}"
                    )
                container.config_service.set_plugin_service_ui(state.service_ui)
                if state.state == "failed":
                    logger.error("工作区插件恢复存在失败，继续初始化独立业务: workspace_id=%s error=%s",
                        container.workspace_id, state.error)
            with _workspace_startup_stage(container, "mcp_catalog_owner.start"):
                await container.mcp_catalog_owner.start()
            with _workspace_startup_stage(container, "mcp_connections.start"):
                container.mcp_connection_service.start()
            container.config_service.set_mcp_tool_names(container.mcp_catalog_owner.get_tool_ids())
