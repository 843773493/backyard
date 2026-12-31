from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from urllib.error import URLError

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.terminal.execution_monitor import (
    TerminalExecutionMonitorClientProtocol,
)
from app.abstractions.terminal.resources import (
    TerminalCompletionSuperseded,
    TerminalPluginDisabled,
    TerminalRequestError,
)
from app.abstractions.workspace_resources import (
    ResourceAlreadyDeleted,
    ResourceChanges,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.prompting.factory import internal_message_factory
from app.services.business.workspace_resources.owner import ResourceConflict
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

logger = logging.getLogger(__name__)

MONITOR_CLOSE_WAIT_SECONDS = 30.0


class TerminalCompletionNotificationService:
    def __init__(
        self,
        *,
        terminal_client: TerminalExecutionMonitorClientProtocol,
        result_dispatcher: RuntimeSourceDispatcher,
        saver: RolloutCheckpointSaver,
        reconcile_interval_seconds: float = 60,
        reconnect_delay_seconds: float = 5,
    ) -> None:
        if reconcile_interval_seconds <= 0 or reconnect_delay_seconds <= 0:
            raise ValueError("终端对账与重连间隔必须大于 0")
        self._terminal_client = terminal_client
        self._result_dispatcher = result_dispatcher
        self._saver = saver
        self._reconcile_interval_seconds = reconcile_interval_seconds
        self._reconnect_delay_seconds = reconnect_delay_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_requested = False

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("TerminalCompletionNotificationService 已经启动")
        self._stop_requested = False
        self._task = asyncio.create_task(
            self._run(),
            name="terminal-completion-notification-monitor",
        )
        self._task.add_done_callback(self._report_failure)

    async def shutdown(self) -> None:
        task = self._task
        if task is None:
            return
        if not self._stop_requested:
            self._stop_requested = True
            task.cancel()
        # 只观察原监控；观察者取消不能再次打断正在结算的扫描。
        # TODO(5.4)：不合作扫描终止及整个 shutdown 硬期限仍须原执行 owner 核实。
        done, _pending = await asyncio.wait((task,), timeout=MONITOR_CLOSE_WAIT_SECONDS)
        if not done:
            raise TimeoutError(
                f"终端完成监控关闭等待超过 {MONITOR_CLOSE_WAIT_SECONDS:g} 秒；"
                f"原扫描仍由 owner 持有，尚未报告排空: task={task.get_name()}"
            )
        if self._task is task:
            self._task = None
        if not task.cancelled():
            task.result()

    async def scan_once(self, resource_ids: ResourceChanges = None) -> None:
        errors: list[Exception] = []
        terminal_resources = await self._terminal_client.list_resources(resource_ids=resource_ids, include_deleted=True)
        for terminal_resource in terminal_resources:
            if not self._is_candidate(terminal_resource):
                continue
            try:
                await self._dispatch_terminal(terminal_resource)
            except (SessionDeletionPendingError, NotFoundError) as error:
                logger.info("Terminal 目标 Session 或 Thread 已释放，跳过完成通知: %s", error)
            except (ResourceAlreadyDeleted, TerminalCompletionSuperseded) as error:
                logger.info("Terminal 完成事件已失效，跳过原完成通知: %s", error)
            except (ConnectionError, TimeoutError, URLError, ResourceConflict) as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup("Terminal owner 扫描存在未收敛操作", errors)

    async def _dispatch_terminal(self, terminal_resource: dict[str, object]) -> None:
        terminal_id = self._required_string(terminal_resource, "terminal_id")
        command = self._terminal_client.command_source(terminal_id)
        owner_session_id, thread_id = command.session_id, command.thread_id
        source_execution_id = command.execution_id
        completion_event_id = self._required_string(
            terminal_resource, "completion_event_id"
        )
        command_start_sequence = terminal_resource.get("command_start_sequence")
        if type(command_start_sequence) is not int or command_start_sequence < 0:
            raise TypeError(
                f"终端 completion 记录缺少真实命令 generation: {terminal_resource}"
            )
        async with self._terminal_client.operation(
            session_id=owner_session_id,
            thread_id=thread_id,
            holder_id=f"terminal-monitor:{terminal_id}",
            operation_id=completion_event_id, source_execution_id=source_execution_id,
        ) as operation:
            claim = await operation.claim_terminal_completion_notification(
                terminal_id,
                completion_event_id=completion_event_id,
                command_start_sequence=command_start_sequence,
            )
            if claim.get("claimed") is not True:
                return
        # Session gate 不可重入。持久 claim 先落盘并退出短 operation，
        # source/wakeup 再走自身唯一准入，最后按原 event/generation 结清。
        dispatched = False

        async def finish() -> None:
            async with self._terminal_client.operation(
                session_id=owner_session_id,
                thread_id=thread_id,
                holder_id=f"terminal-monitor:{terminal_id}",
                operation_id=completion_event_id, source_execution_id=source_execution_id,
            ) as completion:
                await completion.finish_terminal_completion_notification(
                    terminal_id,
                    completion_event_id=completion_event_id,
                    command_start_sequence=command_start_sequence,
                    dispatched=dispatched,
                )

        try:
            # 通知提交和 PTY 确认之间可能被中断。已有回执沿原队列恢复，不重新拼消息。
            if await self._result_dispatcher.recover_background_result(
                owner_session_id, thread_id, idempotency_key=completion_event_id,
            ):
                dispatched = True
                return
            source = await asyncio.to_thread(
                self._saver.execution_queue_input, owner_session_id, thread_id, source_execution_id,
            )
            if source is None:
                raise ResourceConflict("终端完成通知缺少原执行的请求身份")
            gateway_token = set_current_gateway_id(source.gateway_id)
            request_token = set_current_request_id(source.request_id)
            try:
                terminal = claim["terminal"]
                if not isinstance(terminal, dict):
                    raise TypeError("终端完成通知缺少领取时的命令事实")
                if terminal["status"] == "deleted":
                    code = terminal.get("last_command_exit_code")
                    outcome = f"退出码为 {code}" if type(code) is int else "退出码未知"
                    control = f"后台终端命令已经结束，{outcome}。终端已删除，无法再读取输出。不要自动重复执行原命令。"
                else:
                    control = (
                        "后台终端命令已经结束。使用 write_stdin 读取 uri="
                        f"{self._terminal_client.terminal_uri(terminal_id)} 的最终未消费输出，并根据结果继续完成当前任务。"
                        "不要仅根据完成通知推断命令成功。"
                    )
                await self._submit_follow_up(
                    owner_session_id, thread_id, terminal_id, completion_event_id, command_start_sequence,
                    source_execution_id, control,
                )
                dispatched = True
            finally:
                reset_current_request_id(request_token)
                reset_current_gateway_id(gateway_token)
        finally:
            try:
                await run_cleanup_shielded(finish)
            except TerminalCompletionSuperseded as error:
                # 新代不持有旧 claim；仍让上面的派发错误原样交回监控。
                logger.info("Terminal 完成事件已失效，原 claim 无需结清: %s", error)

    async def _submit_follow_up(
        self, session_id: str, thread_id: str, terminal_id: str,
        completion_event_id: str, command_start_sequence: int, source_execution_id: str, control: str,
    ) -> None:
        await self._result_dispatcher.submit_background_result(
            session_id,
            thread_id,
            internal_message_factory.build(
                kind="terminal_execution_completed",
                control=control,
                metadata={
                    "terminal_completion_event_id": completion_event_id,
                    "terminal_id": terminal_id,
                    "command_start_sequence": command_start_sequence,
                    "source_execution_id": source_execution_id,
                },
            ),
            source_id=f"terminal:{terminal_id}:completion",
            idempotency_key=completion_event_id,
            batch=f"terminal:{source_execution_id}",
            source_execution_id=source_execution_id,
        )

    async def _run(self) -> None:
        while True:
            try:
                await self._observe()
            except asyncio.CancelledError:
                raise
            except TerminalPluginDisabled:
                # 配置关闭是正常准入状态；保留原资源事实，等待用户显式开启后再观察。
                pass
            except (
                ConnectionError,
                TimeoutError,
                URLError,
                TerminalRequestError,
                ResourceConflict,
                ExceptionGroup,
            ) as error:
                if isinstance(error, TerminalRequestError) and error.status not in {409, 502, 503, 504}:
                    raise
                # 关闭后没有下一轮；原扫描失败必须交回关闭方，不能按稍后重试结算成功。
                if self._stop_requested:
                    raise
                logger.warning(
                    "终端 owner 监控存在未收敛操作，将重试: %s",
                    error,
                )
            # 原owner可能保护收尾并消耗取消；关闭请求不能因此接纳下一轮扫描。
            if self._stop_requested:
                return
            await asyncio.sleep(self._reconnect_delay_seconds)

    async def _observe(self) -> None:
        loop = asyncio.get_running_loop()
        # 订阅首帧表明资源服务已就绪。等待休眠中的工作区时不启动周期对账。
        reconcile_at: float | None = None
        async with aclosing(self._terminal_client.runtime_changes()) as changes:
            pending = asyncio.create_task(anext(changes))
            try:
                while not self._stop_requested:
                    timeout = None if reconcile_at is None else max(0, reconcile_at - loop.time())
                    done, _ = await asyncio.wait((pending,), timeout=timeout)
                    resource_ids = None
                    if done:
                        resource_ids = pending.result()
                        pending = asyncio.create_task(anext(changes))
                    if reconcile_at is None:
                        reconcile_at = loop.time() + self._reconcile_interval_seconds
                    # 连续变化不推迟全量对账；平时仅处理变化的摘要，不扫描其它终端或孤儿。
                    if loop.time() >= reconcile_at:
                        resource_ids = None
                    try:
                        await self.scan_once(resource_ids)
                    except ResourceConflict as error:
                        if self._stop_requested:
                            raise
                        # 对账时目录发生变化不影响插件连接，保留前台命令的完成唤醒。
                        logger.warning("终端状态已变化，将重新对账: %s", error)
                        retry_at = loop.time() + self._reconnect_delay_seconds
                        reconcile_at = retry_at if resource_ids is None else min(reconcile_at, retry_at)
                    else:
                        if resource_ids is None:
                            reconcile_at = loop.time() + self._reconcile_interval_seconds
            finally:
                pending.cancel()
                await run_cleanup_shielded(lambda: asyncio.gather(pending, return_exceptions=True))

    @staticmethod
    def _is_candidate(terminal_resource: dict[str, object]) -> bool:
        return (
            terminal_resource.get("status") in {"running", "completed", "deleted"}
            and terminal_resource.get("reconciliation_status") == "verified"
            and terminal_resource.get("model_backgrounded") is True
            and terminal_resource.get("last_command_status") == "completed"
            and (
                terminal_resource.get("completion_notification_dispatching") is True
                or terminal_resource.get("completion_observed_by_model") is not True
            )
            and terminal_resource.get("completion_notification_dispatched") is not True
        )

    @staticmethod
    def _required_string(terminal_resource: dict[str, object], field_name: str) -> str:
        value = terminal_resource.get(field_name)
        if not isinstance(value, str) or not value:
            raise TypeError(
                f"终端 completion 记录缺少 {field_name}: {terminal_resource}"
            )
        return value

    @staticmethod
    def _report_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.critical(
                "终端完成通知 监控异常退出",
                exc_info=(type(error), error, error.__traceback__),
            )


__all__ = ["TerminalCompletionNotificationService"]
