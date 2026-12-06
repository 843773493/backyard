from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from boxteam_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_read import SessionReaderProtocol
from app.abstractions.session_subagent import (
    OwnerThreadCreationFactoryProtocol,
    SessionSubagentProtocol,
)
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.team import TeamFanoutProtocol, TeamStoreProtocol
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.execution_queue import TurnExecutionState
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.schemas.internal_v2.execution_control import ThreadExecutionControlRequest
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.team import (
    TeamBoardDTO,
    TeamBoardSummaryDTO,
    TeamEventDTO,
    TeamListDTO,
    TeamMemberOperationDTO,
    TeamMemberSummaryDTO,
    TeamTaskControlAction,
    TeamTaskDTO,
    TeamTaskExecutionState,
    TeamTaskOperationDTO,
    TeamTaskPhase,
    TeamTaskStatus,
    TeamWorkMode,
)
from app.services.business.communication.admission import DirectedDelivery

from .board_manager import TeamBoardManager
from .messages import trusted_team_context
from .rules import (
    TASK_TRANSITIONS,
    find_task,
    require_active_member,
    required_text,
    task_can_be_cancelled,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.orchestration.session_stop import SessionStopService

logger = logging.getLogger(__name__)


class TeamCoordinationService:
    """同一 Session 的成员 publication、任务面板与精确线程通知。"""

    def __init__(self, *, store: TeamStoreProtocol, session_service: SessionReaderProtocol,
                 fanout: TeamFanoutProtocol,
                 session_subagent_service: SessionSubagentProtocol,
                 thread_creation_factory: OwnerThreadCreationFactoryProtocol,
                 saver: RolloutCheckpointSaver, jobs: JobServiceProtocol,
                 controls: SessionStopService, communication: SessionCommunicationProtocol) -> None:
        self._store = store
        self._boards = TeamBoardManager(store=store, factory=thread_creation_factory)
        self._sessions = session_service
        self._fanout = fanout
        self._subagents = session_subagent_service
        self._factory = thread_creation_factory
        self._saver, self._jobs, self._controls, self._communication = saver, jobs, controls, communication

    async def create_team(self, *, requester_session_id: str, requester_thread_id: str, name: str) -> TeamBoardDTO:
        session = await self._sessions.get(requester_session_id)
        if requester_thread_id != session.thread_id:
            raise PermissionError("只有当前 Session 的 main thread 可以创建团队")
        self._factory.validate_owner_thread(requester_session_id, requester_thread_id)
        return await self._boards.create(session_id=requester_session_id, coordinator_thread_id=requester_thread_id, name=name)

    async def list_teams(self, *, requester_session_id: str, requester_thread_id: str) -> TeamListDTO:
        self._factory.validate_owner_thread(requester_session_id, requester_thread_id)
        return self._boards.list_for_member(requester_session_id, requester_thread_id)

    async def list_summaries(
        self, *, requester_session_id: str, requester_thread_id: str, include_details: bool = True,
        visible_threads: frozenset[str] | None = None,
    ) -> list[TeamBoardSummaryDTO]:
        return await run_sync_shielded(self._list_summaries, requester_session_id, requester_thread_id, include_details, visible_threads)

    def _list_summaries(self, session_id: str, thread_id: str, include_details: bool,
                        visible_threads: frozenset[str] | None) -> list[TeamBoardSummaryDTO]:
        self._factory.validate_owner_thread(session_id, thread_id)
        with self._factory.for_owner_session(session_id, read_only=True) as owner, owner.control_store.read_transaction():
            boards = {}
            for raw in owner.control_store.collaboration_board_summaries(include_tasks=include_details):
                board = TeamBoardSummaryDTO.model_validate_json(raw)
                boards[board.team_id] = board
            for board in boards.values():
                if board.session_id != session_id:
                    raise RuntimeError("团队列表包含其它 Session 的 board")
                board.members.append(TeamMemberSummaryDTO(thread_id=board.coordinator_thread_id, role="coordinator", work_mode="write"))
            if boards and (include_details or any(board.coordinator_thread_id != thread_id for board in boards.values())):
                for member in owner.control_store.list_team_memberships():
                    board = boards[member["team_id"]]
                    if member["coordinator_thread_id"] != board.coordinator_thread_id:
                        raise RuntimeError("团队成员的冻结协调线程不一致")
                    board.members.append(TeamMemberSummaryDTO(thread_id=member["child_thread_id"], role=member["role"], work_mode=member["work_mode"]))
        visible = [board for board in boards.values() if any(member.thread_id == thread_id for member in board.members)]
        by_thread = defaultdict(set)
        for board in visible:
            for task in board.tasks:
                if (task.assigned_turn_id is not None and task_can_be_cancelled(task)
                        and (visible_threads is None or task.assignee_thread_id in visible_threads)):
                    by_thread[task.assignee_thread_id].add(task.assigned_turn_id)
        states = {owner: self._saver.turn_execution_states(session_id, owner, turns) for owner, turns in by_thread.items()}
        for board in visible:
            for task in board.tasks:
                if task.assigned_turn_id is None:
                    continue
                state = states.get(task.assignee_thread_id, {}).get(task.assigned_turn_id)
                if state is None:
                    continue
                task.execution_id = state.execution_id
                task.execution_state = self._execution_state(state)
                if task.execution_state == "running":
                    board.running_count += 1
                elif task.execution_state == "queued":
                    board.queued_count += 1
                elif task.execution_state == "paused":
                    board.paused_count += 1
            if not include_details:
                board.tasks = []
                board.members = [member for member in board.members if member.thread_id == board.coordinator_thread_id]
        return visible

    @staticmethod
    def _execution_state(state: TurnExecutionState) -> TeamTaskExecutionState:
        if state.pause_execution_id is not None and state.outcome in {"unknown", "execution_lost"}:
            return "paused"
        if state.phase == "terminal":
            return "finished"
        return "queued" if state.phase == "queued" else "running"

    async def _task_execution(self, session_id: str, task: TeamTaskDTO, turn_id: str) -> TurnExecutionState:
        states = await run_sync_shielded(
            self._saver.turn_execution_states, session_id, task.assignee_thread_id, (turn_id,),
        )
        return states[turn_id]

    async def control_task(
        self, *, session_id: str, thread_id: str, team_id: str, task_id: str,
        action: TeamTaskControlAction, expected_execution_id: str | None,
    ) -> TeamTaskDTO:
        if action == "cancel":
            async def cancel() -> None:
                nonlocal result
                result = await self._cancel_task(session_id, thread_id, team_id, task_id, expected_execution_id)

            result: TeamTaskDTO
            await run_cleanup_shielded(cancel)
            return result
        board = self._boards.get_for_coordinator(session_id=session_id, thread_id=thread_id, team_id=team_id)
        task = find_task(board, task_id)
        require_active_member(board, task.assignee_thread_id)
        self._boards.require_assignment_membership(board, task)
        if not TASK_TRANSITIONS[task.status] or task.assigned_turn_id is None or expected_execution_id is None:
            raise ClientStateConflictError("团队任务没有可控制的执行")
        state = await self._task_execution(session_id, task, task.assigned_turn_id)
        current = self._execution_state(state)
        if state.execution_id != expected_execution_id or current != ("paused" if action == "resume" else "running"):
            raise ClientStateConflictError("团队任务执行状态已变化，请刷新后重试")
        if action == "interrupt":
            await self._controls.interrupt(session_id, thread_id=task.assignee_thread_id, execution_id=expected_execution_id)
        else:
            await self._controls.control_execution(session_id, task.assignee_thread_id, ThreadExecutionControlRequest(
                action=action, expected_execution_id=state.pause_execution_id if action == "resume" else expected_execution_id,
            ))
        return task

    async def steer_task(
        self, *, source: ExecutionAdmission, tool_call_id: str, team_id: str, task_id: str,
        expected_execution_id: str, text: str,
    ) -> dict[str, object]:
        return await self._communication.steer_team_task(
            session_id=source.session_id, thread_id=source.thread_id, team_id=team_id, task_id=task_id,
            operation_id=f"team-steer:{source.execution_id}:{tool_call_id}",
            directed=DirectedDelivery("steer", expected_execution_id, source.execution_id),
            text=required_text(text, "text"),
        )

    async def _cancel_task(self, session_id: str, thread_id: str, team_id: str,
                           task_id: str, expected_execution_id: str | None) -> TeamTaskDTO:
        task: TeamTaskDTO
        binding: tuple[str, str] | None = None
        execution: TurnExecutionState | None = None
        wait_for_job = False
        was_terminal = False

        async def cancel(record: CollaborationFanoutRecord, submitted: RuntimeExecutionWakeup | None) -> None:
            nonlocal task, binding, execution, wait_for_job, was_terminal
            board = self._boards.get_for_coordinator(session_id=session_id, thread_id=thread_id, team_id=team_id)
            task = find_task(board, task_id)
            if task.status == "cancelled":
                return
            if not task_can_be_cancelled(task):
                raise ClientStateConflictError("团队任务已结算")
            job_id, turn_id = task.assigned_job_id, task.assigned_turn_id
            if record.wakeup_receipt_json is not None:
                receipt = MessageRunAccepted.model_validate_json(record.wakeup_receipt_json)
                job_id, turn_id = receipt.job_id, receipt.turn_id
            elif submitted is not None:
                queue = await run_sync_shielded(
                    self._saver.execution_queue_record, session_id, task.assignee_thread_id, submitted.job_id,
                )
                job_id, turn_id = submitted.job_id, queue.cursor.admission.turn_id
            if job_id is None and turn_id is None:
                if expected_execution_id is not None:
                    raise ClientStateConflictError("团队任务没有该执行，请刷新后重试")
                task = await self._boards.record_task_cancelled(session_id, team_id, task_id, None)
                return
            if job_id is None or turn_id is None:
                raise RuntimeError("原团队任务派发缺少完整绑定")
            require_active_member(board, task.assignee_thread_id)
            self._boards.require_assignment_membership(board, task)
            binding = (job_id, turn_id)
            async with self._jobs.thread_input_admission(session_id, task.assignee_thread_id):
                execution = await self._task_execution(session_id, task, turn_id)
                if execution.execution_id != expected_execution_id:
                    if task.assigned_turn_id is None:
                        # 原 Job 已准入但面板回执尚未提交。刷新应能看到实际目标。
                        await self._boards.set_task_dispatched(
                            session_id=session_id, team_id=team_id, task_id=task_id, actor_thread_id=thread_id,
                            job_id=job_id, turn_id=turn_id,
                        )
                    raise ClientStateConflictError("团队任务执行已变化，请刷新后重试")
                if execution.outcome == "execution_lost" and execution.pause_execution_id == execution.execution_id:
                    await run_sync_shielded(self._saver.mark_job_terminal_status, session_id=session_id,
                                            thread_id=task.assignee_thread_id, job_id=execution.job_id, status="cancelled")
                elif execution.phase != "terminal":
                    await self._jobs.cancel_task_job(session_id, execution.job_id)
                    wait_for_job = True
                else:
                    # 打断或异常退出后仍可取消未结工作项，保留执行 owner 的原终态。
                    was_terminal = True

        await self._fanout.cancel_assignment(session_id, team_id, task_id, cancel)
        if execution is None or binding is None:
            return task
        if wait_for_job:
            await self._jobs.settle_task_job_cancellation(execution.job_id)
        async with self._jobs.thread_input_admission(session_id, task.assignee_thread_id):
            settled = await self._task_execution(session_id, task, binding[1])
            if settled.execution_id != execution.execution_id or (
                settled.outcome != "cancelled" and not (was_terminal and settled.phase == "terminal")
            ):
                raise ClientStateConflictError("取消前原执行已结算")
            if settled.pause_execution_id is not None:
                # 继续已入队但暂停门尚未释放时，门仍指向本 Turn 的前一次执行。
                await self._jobs.release_task_execution_pause(session_id, task.assignee_thread_id, settled.pause_execution_id)
            return await self._boards.record_task_cancelled(session_id, team_id, task_id, binding)

    async def change_membership(
        self, *, session_id: str, team_id: str, child_thread_id: str, join: bool,
    ) -> TeamBoardDTO:
        coordinator_thread_id = (await self._sessions.get(session_id)).thread_id
        self._factory.validate_owner_thread(session_id, child_thread_id)
        result = await self._boards.change_membership(
            session_id=session_id, team_id=team_id, coordinator_thread_id=coordinator_thread_id,
            child_thread_id=child_thread_id, join=join,
        )
        await self._fanout.reconcile(session_id)
        return result

    async def recent_membership_changes(self, session_id: str, team_id: str) -> list[TeamEventDTO]:
        return await run_sync_shielded(self._store.recent_events, session_id, team_id, membership_only=True)

    async def get_board(self, *, requester_session_id: str, requester_thread_id: str, team_id: str) -> TeamBoardDTO:
        return await run_sync_shielded(self._boards.get_for_member, session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)

    async def create_member(self, *, requester_session_id: str, requester_thread_id: str,
                            requester_agent_id: str, requester_job_id: str, requester_tool_call_id: str,
                            team_id: str, role: str, startup_prompt: str, instructions: str,
                            work_mode: TeamWorkMode) -> TeamMemberOperationDTO:
        board = self._boards.get_for_coordinator(session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)
        normalized_role = required_text(role, "role")
        accepted = await self._subagents.delegate(
            parent_session_id=requester_session_id, parent_thread_id=requester_thread_id,
            parent_agent_id=requester_agent_id, parent_job_id=requester_job_id,
            parent_tool_call_id=requester_tool_call_id, description=required_text(startup_prompt, "startup_prompt"),
            subagent_type="general-purpose", title=f"{normalized_role} · {board.name}",
            trusted_context=trusted_team_context(team_id=team_id, coordinator_thread_id=board.coordinator_thread_id,
                                                role=normalized_role, work_mode=work_mode),
            untrusted_instructions=instructions,
            collaboration_member={"role": normalized_role},
        )
        board = self._boards.get_for_coordinator(session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)
        return TeamMemberOperationDTO(
            board=board, member=require_active_member(board, accepted.child_thread_id),
            child_thread_id=accepted.child_thread_id, child_delegation_id=accepted.delegation_id,
            child_admission_state=accepted.admission_state,
        )

    async def assign_task(self, *, requester_session_id: str, requester_thread_id: str, team_id: str,
                          assignee_thread_id: str, title: str, description: str, phase: TeamTaskPhase,
                          cycle: int, depends_on_task_ids: list[str], start_assignee: bool,
                          plan_reference: str | None = None) -> TeamTaskOperationDTO:
        if start_assignee and assignee_thread_id == requester_thread_id:
            raise ValueError("当前线程登记自行执行的任务时必须使用 start_assignee=false")
        board, task, revision = await self._boards.assign_task(
            requester_session_id=requester_session_id, requester_thread_id=requester_thread_id,
            team_id=team_id, assignee_thread_id=assignee_thread_id, title=title, description=description,
            phase=phase, cycle=cycle, depends_on_task_ids=depends_on_task_ids, start_assignee=start_assignee,
            plan_reference=plan_reference,
        )
        job_id = None
        if start_assignee:
            try:
                job_id = await self._fanout.dispatch(requester_session_id, revision)
            except Exception as error:
                detail = (
                    f"团队任务已记录，目标线程调度失败: session_id={requester_session_id}, "
                    f"team_id={team_id}, task_id={task.task_id}, "
                    f"stage=task_dispatch, error={type(error).__name__}"
                )
                for name in ("errno", "winerror", "sqlite_errorcode"):
                    if isinstance(code := getattr(error, name, None), int):
                        detail += f", {name}={code}"
                logger.error("%s；完整诊断见异常链", detail, exc_info=error)
                await self._boards.set_task_dispatch_failure(
                    session_id=requester_session_id, team_id=team_id, task_id=task.task_id,
                    actor_thread_id=requester_thread_id, error=detail,
                )
                raise RuntimeError(detail) from error
            board = self._boards.get_for_coordinator(session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)
            task = find_task(board, task.task_id)
        return TeamTaskOperationDTO(board=board, task=task, dispatched_job_id=job_id)

    async def update_task(self, *, requester_session_id: str, requester_thread_id: str, team_id: str,
                          task_id: str, status: TeamTaskStatus, summary: str) -> TeamTaskOperationDTO:
        board, task, revision = await self._boards.update_task(
            requester_session_id=requester_session_id, requester_thread_id=requester_thread_id,
            team_id=team_id, task_id=task_id, status=status, summary=summary,
        )
        job_id = await self._fanout.dispatch(requester_session_id, revision)
        return TeamTaskOperationDTO(board=board, task=task, dispatched_job_id=job_id)

    async def finalize_wakeup(self, record: CollaborationFanoutRecord, receipt: MessageRunAccepted) -> None:
        """消费原派发回执，恢复时沿用同一任务 Turn。"""
        wakeup = json.loads(record.wakeup_json)
        metadata = wakeup["metadata"]
        if metadata["source"] == "team_task_update":
            return
        if metadata["source"] != "team_task_assignment":
            raise RuntimeError("collaboration wakeup 不是既有团队任务通知")
        if (receipt.dispatch.session_id, receipt.thread_id) != (record.session_id, wakeup["target_thread_id"]) or receipt.turn_id is None:
            raise RuntimeError("团队派发回执缺少原目标 Thread 的任务 Turn")
        board = next(board for board in json.loads(record.payload_json)["boards"]
                     if board["team_id"] == metadata["team_id"])
        await self._boards.set_task_dispatched(
            session_id=record.session_id, team_id=metadata["team_id"], task_id=metadata["team_task_id"],
            actor_thread_id=board["coordinator_thread_id"], job_id=receipt.job_id, turn_id=receipt.turn_id,
        )
