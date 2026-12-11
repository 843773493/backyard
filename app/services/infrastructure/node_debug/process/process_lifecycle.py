from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Literal

from websockets.exceptions import WebSocketException

from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.node_debug import NodeDebugRunClaim
from app.services.infrastructure.node_debug.process.launch_claim import (
    NodeDebugClaimRecoveryDecision,
    claim_marked,
)
from app.services.infrastructure.node_debug.runtime_state import (
    LIVE_NODE_DEBUG_RUNTIME_STATUSES,
    NodeDebugActionAppender,
    NodeDebugClaimPhaseMarker,
    NodeDebugLaunchClaimReader,
    NodeDebugLaunchClaimWriter,
    NodeDebugPendingActionAppender,
    NodeDebugPluginRuntimeProtocol,
    NodeDebugProcessLeaseSettler,
    NodeDebugRuntime,
    NodeDebugSessionManifestWriter,
    NodeDebugStopSnapshotClearer,
    confirm_target_exit,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugRunOwner,
)

RecoverNodeDebugRun = Callable[[NodeDebugRunClaim, bool], Awaitable[NodeDebugClaimRecoveryDecision]]


async def stop_and_verify_exit(
    plugin: NodeDebugPluginRuntimeProtocol, *, run_id: str, process_instance_id: str | None,
) -> tuple[int | None, str | None]:
    """返回原 run 的退出码及失败原因。信号退出也可以没有退出码。"""
    def exit_not_confirmed(result: dict[str, object]) -> str | None:
        if (not process_instance_id or result.get("run_id") != run_id
                or result.get("process_instance_id") != process_instance_id):
            return "回执不属于原run"
        if result.get("status") != "exited":
            return f"未确认目标进程退出: status={result.get('status')!r}"
        return None

    try:
        result = await plugin.stop()
        stop_failure = exit_not_confirmed(result)
    except (OSError, WebSocketException) as error:
        stop_failure = type(error).__name__
    if stop_failure is not None:
        # 未获终态不证明停止未执行。只从原绑定查同一实例，不能再发 stop。
        try:
            result = await plugin.status()
            status_failure = exit_not_confirmed(result)
        except (OSError, WebSocketException, RuntimeError, TypeError) as error:
            status_failure = type(error).__name__
        if status_failure is not None:
            return None, f"停止结果未知: stop={stop_failure}, status={status_failure}"
    code = result.get("exit_code")
    return (code if type(code) is int else None), None


class NodeDebugProcessLifecycle:
    """由原 Debug 插件 run owner 停止与恢复目标进程。"""

    def __init__(
        self,
        *,
        runtimes: Mapping[NodeDebugRunOwner, NodeDebugRuntime],
        read_launch_claim: NodeDebugLaunchClaimReader,
        write_launch_claim: NodeDebugLaunchClaimWriter,
        mark_claim_phase: NodeDebugClaimPhaseMarker,
        settle_process_lease: NodeDebugProcessLeaseSettler,
        append_action: NodeDebugActionAppender,
        append_pending_action: NodeDebugPendingActionAppender,
        write_session_manifest: NodeDebugSessionManifestWriter,
        clear_stop_snapshot: NodeDebugStopSnapshotClearer,
        recover_run: RecoverNodeDebugRun,
    ) -> None:
        self._runtimes = runtimes
        self._read_launch_claim = read_launch_claim
        self._write_launch_claim = write_launch_claim
        self._mark_claim_phase = mark_claim_phase
        self._settle_process_lease = settle_process_lease
        self._append_action = append_action
        self._append_pending_action = append_pending_action
        self._write_session_manifest = write_session_manifest
        self._clear_stop_snapshot = clear_stop_snapshot
        self._recover_run = recover_run

    async def assert_claim_recoverable(self, owner: NodeDebugRunOwner) -> None:
        decision = await self.reconcile_persisted_claim(owner)
        if decision is not None and decision.outcome == "execution_lost":
            raise RuntimeError(
                "原调试实例结果未知，结清前拒绝启动新实例: "
                f"session_id={owner[0]}, thread_id={owner[1]}, reason={decision.reason}"
            )

    async def reconcile_persisted_claim(
        self, owner: NodeDebugRunOwner, *, stop: bool = False,
    ) -> NodeDebugClaimRecoveryDecision | None:
        if self._runtimes.get(owner) is not None:
            return None
        claim = await run_sync_shielded(self._read_launch_claim, owner)
        if claim is None or claim.phase == "settled":
            return None
        if claim.phase == "execution_lost" and not stop:
            return NodeDebugClaimRecoveryDecision("execution_lost", claim.reconcile_reason or "原 Debug run 已失效")
        # 本地初始化或通信失败不属于原插件给出的运行事实，不能改写持久 claim。
        decision = await self._recover_run(claim, stop)
        if decision.outcome == "running":
            return decision
        if decision.outcome == "settled":
            await self._settle_process_lease(
                owner=owner,
                process_instance_id=claim.process_instance_id,
            )
            await self._write_launch_claim(claim_marked(claim, phase="settled"))
            await self._record_claim_action(owner, "execution_settled", decision.reason)
            return decision
        if stop:
            # 删除排空只需要解除调试占用，不要求核实 run 为何失联：原插件已无该 run
            # 时继续保留 active claim 会让删除永久停在 repair_required。物理隔离仍由
            # 目录 rename 兜底——目标进程若真在运行并持有句柄，隔离会显式失败。
            settled_reason = f"删除排空：{decision.reason}"
            await self._settle_process_lease(
                owner=owner,
                process_instance_id=claim.process_instance_id,
            )
            await self._write_launch_claim(claim_marked(claim, phase="settled"))
            await self._record_claim_action(owner, "execution_settled", settled_reason)
            return NodeDebugClaimRecoveryDecision("settled", settled_reason)
        if claim.phase != "execution_lost" or claim.reconcile_reason != decision.reason:
            await self._write_launch_claim(
                claim_marked(claim, phase="execution_lost", reason=decision.reason)
            )
            await self._record_claim_action(
                owner, "execution_lost", decision.reason, result="error",
            )
        return decision

    async def _record_claim_action(
        self,
        owner: NodeDebugRunOwner,
        action: str,
        message: str,
        *,
        result: Literal["success", "error"] = "success",
    ) -> None:
        session_id, thread_id = owner
        if session_id is None:
            return  # Workspace 的恢复结果由配置下冻结的 claim 表达，不写 Thread manifest。
        await run_sync_shielded(
            self._append_pending_action,
            session_id,
            thread_id,
            action,
            message,
            actor="system",
            tool_name=None,
            tool_call_id=None,
            result=result,
        )
        self._write_session_manifest(session_id, thread_id)

    async def stop_runtime(
        self,
        runtime: NodeDebugRuntime,
        *,
        clear_error: bool = True,
        actor: Literal["human", "ai", "system"] = "system",
    ) -> Literal["stopped", "reconcile_required"]:
        already_settled = runtime.plugin_runtime is None and runtime.target_exited
        if not already_settled and runtime.plugin_runtime is None:
            claim = await run_sync_shielded(
                self._read_launch_claim, runtime.owner,
            )
            already_settled = (
                claim is not None
                and claim.phase == "settled"
                and claim.run_id == runtime.run_id
                and claim.process_instance_id == runtime.process_instance_id
            )
        async with runtime.state_lock:
            if runtime.status in LIVE_NODE_DEBUG_RUNTIME_STATUSES:
                runtime.status = "stopping"
            runtime.closing = True
        if already_settled:
            failure_reason = None
        else:
            await self._mark_claim_phase(runtime, "stopping", "等待 Debug 插件核实目标进程退出")
            failure_reason = await self.terminate_and_verify(runtime)
        if failure_reason is None:
            if runtime.plugin_runtime is not None:
                await runtime.plugin_runtime.close()
                runtime.plugin_runtime = None
            runtime.inspector.socket = None
        tasks = (runtime.inspector.receiver_task, runtime.process_task)
        current_task = asyncio.current_task()
        for task in tasks:
            if task is not None and task is not current_task and not task.done():
                task.cancel()
        pending = [task for task in tasks if task is not None and task is not current_task]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        async with runtime.state_lock:
            self._clear_stop_snapshot(runtime)
        if failure_reason is None:
            await self._mark_claim_phase(runtime, "settled", "Debug 插件已确认目标进程退出")
            async with runtime.state_lock:
                if clear_error:
                    runtime.error_message = None
            return "stopped"
        await self._mark_claim_phase(runtime, "stopping", failure_reason)
        async with runtime.state_lock:
            runtime.status = "reconcile_required"
            runtime.error_message = f"停止调试进程失败，目标状态仍可通过原插件查询: {failure_reason}"
            self._append_action(
                runtime, "stop_result_unknown", runtime.error_message,
                actor=actor, result="error",
            )
        return "reconcile_required"

    async def terminate_and_verify(self, runtime: NodeDebugRuntime) -> str | None:
        if runtime.plugin_runtime is None:
            return "当前Backend没有原Debug插件run连接；拒绝按本机PID停止目标"
        code, failure_reason = await stop_and_verify_exit(
            runtime.plugin_runtime, run_id=runtime.run_id, process_instance_id=runtime.process_instance_id,
        )
        if failure_reason is None:
            confirm_target_exit(runtime, code)
        return failure_reason
