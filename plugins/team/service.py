from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict
from typing import TYPE_CHECKING

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_subagent import (
    OwnerThreadCreationFactoryProtocol,
)
from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.core.execution_admission_context import current_execution_admission
from app.core.job_context import get_current_model_plan_binding
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.session_control_store.contracts import ThreadSelection
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_queue import TurnExecutionState
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.schemas.internal_v2.common import ControlAction
from app.schemas.internal_v2.execution_control import ThreadResumeControlRequest
from app.schemas.internal_v2.job import JobControlRequest
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.team import (
    SessionTeamDirectoryDTO,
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
    TeamThreadDTO,
    TeamWorkMode,
)
from app.services.orchestration.delegated_result_delivery import read_delegation_tree

from .board_manager import TeamBoardManager
from .fanout_service import TeamAdmissionClosedError, TeamFanoutProtocol
from .rules import (
    TASK_TRANSITIONS,
    TeamInputRejected,
    find_task,
    require_active_member,
    required_text,
    task_can_be_cancelled,
    wakeup_follows_archive,
)
from .store import TeamStoreProtocol

if TYPE_CHECKING:
    from app.services.business.session_service import SessionService
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.orchestration.session_stop import SessionStopService

logger = logging.getLogger(__name__)


class TeamCoordinationService:
    """同一 Session 的成员 publication、任务面板与精确线程通知。"""

    def __init__(self, *, store: TeamStoreProtocol, session_service: SessionService,
                 fanout: TeamFanoutProtocol,
                 thread_creation_factory: OwnerThreadCreationFactoryProtocol,
                 saver: RolloutCheckpointSaver, jobs: JobServiceProtocol,
                 controls: SessionStopService) -> None:
        self._store = store
        self._boards = TeamBoardManager(store=store)
        self.finalize_wakeup = self._boards.finalize_wakeup
        self._sessions = session_service
        self._fanout = fanout
        self._factory = thread_creation_factory
        self._saver, self._jobs, self._controls = saver, jobs, controls

    def require_ready(self) -> None:
        self._fanout.require_ready()

    async def create_team(self, *, requester_session_id: str, requester_thread_id: str, name: str) -> TeamBoardDTO:
        self._fanout.require_ready()
        session = await self._sessions.get(requester_session_id)
        if requester_thread_id != session.thread_id:
            raise PermissionError("只有当前 Session 的 main thread 可以创建团队")
        self._factory.validate_owner_thread(requester_session_id, requester_thread_id)
        return await self._boards.create(session_id=requester_session_id, coordinator_thread_id=requester_thread_id, name=name)

    async def list_teams(self, *, requester_session_id: str, requester_thread_id: str) -> TeamListDTO:
        self._factory.validate_owner_thread(requester_session_id, requester_thread_id)
        return self._boards.list_for_member(requester_session_id, requester_thread_id)

    async def list_summaries(
        self, *, requester_session_id: str, requester_thread_id: str,
    ) -> list[TeamBoardSummaryDTO]:
        directory = await run_sync_shielded(self._directory, requester_session_id, requester_thread_id, include_details=True, include_candidates=False)
        return directory.items

    async def list_directory(self, session_id: str, *, include_details: bool) -> SessionTeamDirectoryDTO:
        main = (await self._sessions.get(session_id)).thread_id
        return await run_sync_shielded(self._directory, session_id, main, include_details=include_details, include_candidates=include_details)

    def _directory(self, session_id: str, thread_id: str, *, include_details: bool,
                   include_candidates: bool) -> SessionTeamDirectoryDTO:
        self._factory.validate_owner_thread(session_id, thread_id)
        position = self._sessions.directory_position(session_id, "teams")
        with self._store.control(session_id, read_only=True) as control, control.read_transaction() as connection:
            # 成员显示名和可加入的线程同团队快照一起读取，无需装载 Thread 运行态与报告。
            threads = [TeamThreadDTO(thread_id=row.thread_id, title=row.title)
                       for row in control.list_child_thread_rows(include_archived=False)] if include_candidates else []
            boards = {}
            blocking_tasks = {}
            for raw in control.collaboration_board_summaries(
                thread_id=thread_id, include_tasks=include_details,
            ):
                summary = json.loads(raw)
                board = TeamBoardSummaryDTO.model_validate(summary)
                boards[board.team_id] = board
                if include_details:
                    blocking_tasks[board.team_id] = control.team_departure_blockers(connection, summary)
            for board in boards.values():
                if board.session_id != session_id:
                    raise RuntimeError("团队列表包含其它 Session 的 board")
                board.members.append(TeamMemberSummaryDTO(thread_id=board.coordinator_thread_id, role="coordinator", work_mode="write"))
            if boards and include_details:
                for member in control.list_team_memberships(team_ids=tuple(boards)):
                    board = boards[member["team_id"]]
                    if member["coordinator_thread_id"] != board.coordinator_thread_id:
                        raise RuntimeError("团队成员的冻结协调线程不一致")
                    member_id = member["child_thread_id"]
                    blocker = blocking_tasks[board.team_id].get(member_id)
                    board.members.append(TeamMemberSummaryDTO(
                        thread_id=member_id, role=member["role"], work_mode=member["work_mode"],
                        blocking_task_id=blocker[1][0] if blocker else None,
                    ))
        visible_threads = {thread_id, *(row.thread_id for row in threads)} if include_candidates else None
        by_thread = defaultdict(set)
        for board in boards.values():
            for task in board.tasks:
                task.cancellable = task_can_be_cancelled(task)
                if (task.assigned_turn_id is not None and task.cancellable
                        and (visible_threads is None or task.assignee_thread_id in visible_threads)):
                    by_thread[task.assignee_thread_id].add(task.assigned_turn_id)
        states = {owner: self._saver.turn_execution_states(session_id, owner, turns) for owner, turns in by_thread.items()}
        for board in boards.values():
            for task in board.tasks:
                if task.assigned_turn_id is None:
                    continue
                state = states.get(task.assignee_thread_id, {}).get(task.assigned_turn_id)
                if state is None:
                    continue
                task.execution_id = state.execution_id
                task.pause_id = state.pause_id
                task.execution_state = self._execution_state(state)
                if task.execution_state == "running":
                    board.running_count += 1
                elif task.execution_state == "queued":
                    board.queued_count += 1
                elif task.execution_state == "paused":
                    board.paused_count += 1
            if not include_details:
                board.tasks = []
        return SessionTeamDirectoryDTO(session_id=session_id, items=list(boards.values()), threads=threads, **position)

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

    async def wakeup_dispatch_reason(
        self, session_id: str, thread_id: str, *, revision: int, job_id: str, turn_id: str | None,
    ) -> str | None:
        """领取团队工作时核对原通知和资格。"""
        def check_wakeup() -> str | None:
            with self._store.control(session_id, read_only=True) as control, control.read_transaction():
                record = control.get_collaboration_fanout(revision)
                if record.wakeup_json is None:
                    raise RuntimeError("原团队派发缺少冻结通知")
                wakeup = json.loads(record.wakeup_json)
                metadata = wakeup["metadata"]
                if wakeup["target_thread_id"] != thread_id or turn_id is None:
                    raise RuntimeError("队列中的团队工作与原派发目标不一致")
                if record.wakeup_receipt_json is not None:
                    receipt = MessageRunAccepted.model_validate_json(record.wakeup_receipt_json)
                    if (receipt.job_id, receipt.turn_id) != (job_id, turn_id):
                        raise RuntimeError("队列中的团队工作与原派发回执不一致")
                if not wakeup_follows_archive(control, self._sessions, session_id, revision, thread_id):
                    return "目标已归档，原团队通知不再派发"
                team_id = metadata["team_id"]
                if metadata["source"] == "team_member_startup":
                    try:
                        active_revision = control.team_member_revision(team_id, thread_id)
                    except PermissionError:
                        return "原启动任务的成员资格已终结"
                    return None if active_revision == revision else "原启动任务的成员资格已变化"
                task_id = metadata["team_task_id"]
                activity = control.collaboration_task_activity(team_id, task_id)
                if metadata["source"] != "team_task_assignment":
                    raise RuntimeError("队列引用的团队通知类型无效")
                # 原 Job 可能先取得空闲槽，队列回执再随正常 fanout 流程提交。
                if (activity["thread_id"] != thread_id
                        or activity["turn_id"] not in {None, turn_id}
                        or activity["status"] in {"completed", "cancelled"}):
                    return "原团队任务已结算或派发绑定已变化"
                if not control.collaboration_assignment_has_membership(team_id, task_id, thread_id):
                    return "原团队任务的成员资格已终结"
            return None

        try:
            self._fanout.require_ready()
            reason = await run_sync_shielded(check_wakeup)
            self._fanout.require_ready()
        except ClientStateConflictError as error:
            return str(error)
        return reason

    async def control_task(
        self, *, session_id: str, thread_id: str, team_id: str, task_id: str,
        action: TeamTaskControlAction, expected_execution_id: str | None, expected_pause_id: str | None = None,
    ) -> TeamTaskDTO:
        self._fanout.require_ready()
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
        elif action == "pause":
            # 团队动作只控制所选任务，不能让延迟请求暂停成员的下一项工作。
            await self._jobs.control(state.job_id, JobControlRequest(action=ControlAction.pause))
        else:
            if not expected_pause_id or state.pause_id != expected_pause_id:
                raise ClientStateConflictError("团队任务暂停已变化，请刷新后重试")
            await self._controls.control_execution(session_id, task.assignee_thread_id, ThreadResumeControlRequest(
                action="resume", expected_execution_id=state.pause_execution_id, expected_pause_id=expected_pause_id,
            ))
        return task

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
        self._fanout.require_ready()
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

    async def settle_thread_departures(
        self, session_id: str, *, read_committed: Callable[[str, tuple[str, ...]], dict[str, str]],
    ) -> None:
        def read_departures() -> list[tuple[str, str, str]]:
            with self._store.control(session_id, read_only=True) as control:
                teams = {
                    str(member["child_thread_id"]): str(member["team_id"])
                    for member in control.list_team_memberships()
                }
            if not teams:
                return []
            return [
                (teams[thread_id], thread_id, operation_id)
                for thread_id, operation_id in read_committed(session_id, tuple(teams)).items()
            ]

        async with self._sessions.session_read_admission(session_id):
            departures = await run_sync_shielded(read_departures)
        for team_id, thread_id, operation_id in departures:
            await self._boards.settle_deleted_member(session_id, team_id, thread_id, operation_id)

    async def settle_thread_archives(self, session_id: str) -> None:
        def archived_assignments() -> list[tuple[str, str]]:
            candidates = [(board.team_id, task) for board in self._store.list(session_id)
                          for task in board.tasks if task_can_be_cancelled(task)]
            if not candidates:
                return []
            with self._store.control(session_id, read_only=True) as control, control.read_transaction():
                session_archive = self._sessions.latest_session_archive_sequence(session_id)
                return [
                    (team_id, task.task_id) for team_id, task in candidates
                    if not control.collaboration_target_follows_latest_archive(
                        control.collaboration_assignment_revision(team_id, task.task_id), task.assignee_thread_id,
                        session_archive_sequence=session_archive,
                    )
                ]

        async with self._sessions.session_read_admission(session_id):
            assignments = await run_sync_shielded(archived_assignments)
        for team_id, task_id in assignments:
            await self._boards.record_task_cancelled(session_id, team_id, task_id, binding=None, reason="target_archived")

    async def board_activity(self, *, requester_session_id: str, requester_thread_id: str, team_id: str) -> dict[str, object]:
        async with self._sessions.session_read_admission(requester_session_id):
            return await run_sync_shielded(self._board_activity, requester_session_id, requester_thread_id, team_id)

    def _board_activity(self, session_id: str, thread_id: str, team_id: str) -> dict[str, object]:
        board = self._boards.get_for_member(session_id=session_id, thread_id=thread_id, team_id=team_id)
        payload = board.model_dump(mode="json")
        roots = {member.thread_id for member in board.members if member.thread_id != board.coordinator_thread_id}
        if thread_id != board.coordinator_thread_id:
            roots.intersection_update({thread_id})
        with self._store.control(session_id, read_only=True) as control, control.read_transaction():
            payload["delegations"] = read_delegation_tree(control, self._saver, session_id, roots) if roots else []
            live = {row.thread_id for row in control.list_child_thread_rows(include_archived=False)}
        live.add(board.coordinator_thread_id)
        turns = defaultdict(set)
        for task in board.tasks:
            if task.assigned_turn_id and task.assignee_thread_id in live:
                turns[task.assignee_thread_id].add(task.assigned_turn_id)
        states = {owner: self._saver.turn_execution_states(session_id, owner, ids) for owner, ids in turns.items()}
        for row in payload["tasks"]:
            state = states.get(row["assignee_thread_id"], {}).get(row["assigned_turn_id"])
            if state is not None:
                row.update(execution_id=state.execution_id, execution_state=self._execution_state(state),
                           execution_outcome=state.outcome, pause_id=state.pause_id)
        return payload

    async def get_board(self, *, requester_session_id: str, requester_thread_id: str, team_id: str) -> TeamBoardDTO:
        return await run_sync_shielded(self._boards.get_for_member, session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)

    async def create_member(self, *, requester_session_id: str, requester_thread_id: str,
                            requester_agent_id: str, requester_job_id: str, requester_tool_call_id: str,
                            team_id: str, role: str, startup_prompt: str, instructions: str,
                            work_mode: TeamWorkMode) -> TeamMemberOperationDTO:
        self._fanout.require_ready()
        self._boards.get_for_coordinator(session_id=requester_session_id, thread_id=requester_thread_id, team_id=team_id)
        normalized_role = required_text(role, "role")
        prompt = required_text(startup_prompt, "startup_prompt")
        identity = json.dumps((requester_session_id, requester_job_id, requester_tool_call_id))
        operation_id = "tevt_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        plan = get_current_model_plan_binding()
        if plan is None:
            raise RuntimeError("创建团队成员需要原执行冻结的模型方案")
        with self._factory.for_owner_session(requester_session_id) as owner:
            async def create_thread():
                return await owner.create(
                    idempotency_key=operation_id, session_id=requester_session_id,
                    thread_id=None, delegation_id=None, initial_state="idle",
                    session_metadata={
                        "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                        "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                        "task_seed": None, "task_reference": None,
                    },
                    artifact_manifest={}, request_intent={"display_title": normalized_role},
                    selection=ThreadSelection(requester_agent_id, str(plan["model_plan_id"])),
                )
            created = await self._jobs.run_session_preparation(
                requester_session_id, create_thread, thread_id=requester_thread_id,
                require_open_admission=False,
            )
        revision = await self._boards.register_created_member(
            session_id=requester_session_id, team_id=team_id, coordinator_thread_id=requester_thread_id,
            child_thread_id=created.child_thread_id, operation_id=operation_id,
            role=normalized_role, work_mode=work_mode, prompt=prompt, instructions=instructions,
        )
        job_id = await self._fanout.dispatch(requester_session_id, revision)
        if job_id is None:
            raise ClientStateConflictError("原团队成员启动任务已取消")
        board, member = await self._boards.created_member_result(
            session_id=requester_session_id, team_id=team_id, coordinator_thread_id=requester_thread_id,
            child_thread_id=created.child_thread_id, registration_revision=revision,
        )
        return TeamMemberOperationDTO(
            board=board, member=member, child_thread_id=created.child_thread_id,
            child_admission_state="bound",
        )

    async def assign_task(self, *, requester_session_id: str, requester_thread_id: str, team_id: str,
                          assignee_thread_id: str, title: str, description: str, phase: TeamTaskPhase,
                          cycle: int, depends_on_task_ids: list[str], start_assignee: bool,
                          plan_reference: str | None = None,
                          requester_tool_call_id: str | None = None) -> TeamTaskOperationDTO:
        self._fanout.require_ready()
        if start_assignee and assignee_thread_id == requester_thread_id:
            raise TeamInputRejected("当前线程登记自行执行的任务时必须使用 start_assignee=false")
        admission = current_execution_admission()
        source_execution_id = None
        if admission is not None:
            if (admission.session_id, admission.thread_id) != (requester_session_id, requester_thread_id):
                raise RuntimeError("团队分派的当前执行与原协调者不一致")
            source_execution_id = admission.execution_id
        operation_id = None
        if requester_tool_call_id is not None:
            if admission is None:
                raise RuntimeError("工具分派缺少原执行准入")
            identity = json.dumps(("task", requester_session_id, admission.job_id, requester_tool_call_id))
            operation_id = "tevt_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        board, task, revision = await self._boards.assign_task(
            operation_id=operation_id,
            requester_session_id=requester_session_id, requester_thread_id=requester_thread_id,
            team_id=team_id, assignee_thread_id=assignee_thread_id, title=title, description=description,
            phase=phase, cycle=cycle, depends_on_task_ids=depends_on_task_ids, start_assignee=start_assignee,
            plan_reference=plan_reference, source_execution_id=source_execution_id,
        )
        job_id = None
        if start_assignee:
            try:
                job_id = await self._fanout.dispatch(requester_session_id, revision)
            except TeamAdmissionClosedError:
                raise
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
        self._fanout.require_ready()
        board, task, revision = await self._boards.update_task(
            requester_session_id=requester_session_id, requester_thread_id=requester_thread_id,
            team_id=team_id, task_id=task_id, status=status, summary=summary,
        )
        job_id = await self._fanout.dispatch(requester_session_id, revision)
        return TeamTaskOperationDTO(board=board, task=task, dispatched_job_id=job_id)
