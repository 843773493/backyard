from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.state_conflict import ClientStateConflictError
from app.core.identifier import create_prefixed_id
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.team import (
    TeamBoardDTO,
    TeamEventDTO,
    TeamListDTO,
    TeamMemberDTO,
    TeamTaskDTO,
    TeamTaskPhase,
    TeamTaskStatus,
    TeamWorkMode,
)

from .messages import (
    member_startup_message,
    task_assignment_message,
    task_update_message,
)
from .rules import (
    RESOLUTION_STATUSES,
    TASK_TRANSITIONS,
    TeamAssignmentConflict,
    TeamInputRejected,
    find_member,
    find_task,
    normalize_plan_reference,
    require_active_member,
    require_coordinator,
    required_text,
    task_can_be_cancelled,
)
from .store import TeamStoreProtocol


class TeamBoardManager:
    """串行化并持久化团队任务板；不启动 Session Job。"""

    def __init__(self, *, store: TeamStoreProtocol) -> None:
        self._store = store
        self._locks: dict[str, asyncio.Lock] = {}

    async def create(self, *, session_id: str, coordinator_thread_id: str, name: str) -> TeamBoardDTO:
        now = self._now()
        board = TeamBoardDTO(
            team_id=create_prefixed_id("team"), name=required_text(name, "name"),
            session_id=session_id, coordinator_thread_id=coordinator_thread_id,
            version=1, created_at=now, updated_at=now,
        )
        await self._store.commit(board, self._event(
            board, event_type="team.created", actor_thread_id=coordinator_thread_id,
            payload={"name": board.name},
        ))
        return self.with_members_and_recent_events(board)

    def list_for_member(self, session_id: str, thread_id: str) -> TeamListDTO:
        stored_boards = self._store.list(session_id)
        members_by_team = self._member_views_by_team(session_id, stored_boards)
        boards = [
            self._board_with_members_and_events(
                board,
                members_by_team[board.team_id],
            )
            for board in stored_boards
        ]
        return TeamListDTO(items=[board for board in boards if find_member(board, thread_id, required=False) is not None])

    def get_for_member(self, *, session_id: str, team_id: str, thread_id: str) -> TeamBoardDTO:
        board = self.with_members_and_recent_events(self._store.get(session_id, team_id))
        require_active_member(board, thread_id)
        return board

    def get_for_coordinator(self, *, session_id: str, team_id: str, thread_id: str) -> TeamBoardDTO:
        board = self.get_for_member(session_id=session_id, team_id=team_id, thread_id=thread_id)
        require_coordinator(board, thread_id)
        return board

    async def change_membership(
        self, *, session_id: str, team_id: str, coordinator_thread_id: str,
        child_thread_id: str, join: bool,
    ) -> TeamBoardDTO:
        async with self._lock(team_id):
            board = self.get_for_coordinator(session_id=session_id, team_id=team_id, thread_id=coordinator_thread_id)
            current = find_member(board, child_thread_id, required=False)
            if child_thread_id == coordinator_thread_id:
                raise ValueError("主 Thread 的团队协调者资格不可修改")
            if join == (current is not None):
                return board
            board = self._replace_board(board)
            updated, _ = await self._persist(board, self._event(
                board, event_type="member.joined" if join else "member.left",
                actor_thread_id=coordinator_thread_id, payload={"thread_id": child_thread_id},
            ))
            return updated

    async def register_created_member(
        self, *, session_id: str, team_id: str, coordinator_thread_id: str,
        child_thread_id: str, operation_id: str, role: str, work_mode: TeamWorkMode,
        prompt: str, instructions: str,
    ) -> int:
        async with self._lock(team_id):
            board = self.get_for_coordinator(session_id=session_id, team_id=team_id, thread_id=coordinator_thread_id)
            payload = {"thread_id": child_thread_id, "role": role, "work_mode": work_mode, "instructions": instructions}
            startup = member_startup_message(board=board, role=role, work_mode=work_mode, prompt=prompt, instructions=instructions)
            wakeup = self._wakeup(startup, target_thread_id=child_thread_id,
                                  source_id="team_member_startup", idempotency_key=operation_id)
            with self._store.control(session_id, read_only=True) as control, control.read_transaction():
                original = control.collaboration_fanout_for_event(operation_id)
                if original is not None:
                    event = json.loads(original.event_json)
                    event["payload"].pop("archive_boundary", None)
                    if ((event["team_id"], event["actor_thread_id"], event["payload"])
                            != (team_id, coordinator_thread_id, payload) or not original.matches_wakeup(wakeup)):
                        raise ClientStateConflictError("同一成员创建操作的启动请求冲突")
                    try:
                        current = control.team_member_revision(team_id, child_thread_id)
                    except PermissionError as error:
                        raise ClientStateConflictError("原团队成员资格已终结") from error
                    if current != original.ledger_revision:
                        raise ClientStateConflictError("原团队成员资格已变更")
                    return original.ledger_revision
            board = self._replace_board(board)
            event = TeamEventDTO(
                event_id=operation_id, team_id=team_id, session_id=session_id,
                type="member.joined", actor_thread_id=coordinator_thread_id,
                created_at=self._now(), payload=payload,
            )
            return await self._store.commit(board, event, wakeup=wakeup)

    async def created_member_result(
        self, *, session_id: str, team_id: str, coordinator_thread_id: str,
        child_thread_id: str, registration_revision: int,
    ) -> tuple[TeamBoardDTO, TeamMemberDTO]:
        def read_result() -> tuple[TeamBoardDTO, TeamMemberDTO]:
            with self._store.control(session_id, read_only=True) as control, control.read_transaction():
                try:
                    current = control.team_member_revision(team_id, child_thread_id)
                except PermissionError as error:
                    raise ClientStateConflictError("原团队成员资格已终结") from error
                if current != registration_revision:
                    raise ClientStateConflictError("原团队成员资格已变更")
                board = self.get_for_coordinator(session_id=session_id, team_id=team_id, thread_id=coordinator_thread_id)
                return board, require_active_member(board, child_thread_id)

        async with self._lock(team_id):
            return await run_sync_shielded(read_result)

    async def settle_deleted_member(
        self, session_id: str, team_id: str, thread_id: str, operation_id: str,
    ) -> None:
        def read_board() -> TeamBoardDTO | None:
            with self._store.control(session_id, read_only=True) as control, control.read_transaction() as connection:
                membership = control.team_membership(thread_id, connection=connection)
                if membership is None or membership["team_id"] != team_id:
                    return None
            return self._store.get(session_id, team_id)

        async with self._lock(team_id):
            board = await run_sync_shielded(read_board)
            if board is None:
                return
            now = self._now()
            cancelled = [
                task.task_id for task in board.tasks
                if task.assignee_thread_id == thread_id and task_can_be_cancelled(task)
            ]
            cancelled_ids = set(cancelled)
            updated = self._replace_board(board, tasks=[
                task.model_copy(update={
                    "status": "cancelled", "error": None, "updated_at": now,
                    "updated_by_thread_id": board.coordinator_thread_id,
                }) if task.task_id in cancelled_ids else task for task in board.tasks
            ])
            await self._store.commit(
                updated, self._event(
                    updated, event_type="member.left", actor_thread_id=board.coordinator_thread_id,
                    payload={"thread_id": thread_id, "delete_operation_id": operation_id,
                             "cancelled_task_ids": cancelled},
                ),
            )

    async def assign_task(
        self,
        *,
        requester_session_id: str,
        requester_thread_id: str,
        team_id: str,
        assignee_thread_id: str,
        title: str,
        description: str,
        phase: TeamTaskPhase,
        cycle: int,
        depends_on_task_ids: list[str],
        start_assignee: bool,
        plan_reference: str | None,
        source_execution_id: str | None = None,
        operation_id: str | None = None,
    ) -> tuple[TeamBoardDTO, TeamTaskDTO, int]:
        if cycle < 1:
            raise TeamInputRejected("cycle 必须大于等于 1")
        description = required_text(description, "description")
        if plan_reference is not None:
            plan_reference = normalize_plan_reference(plan_reference)
            if len(description) > 1024:
                raise TeamInputRejected("引用计划时，任务分工说明不能超过 1024 字符")
        async with self._lock(team_id):
            board = self.get_for_coordinator(
                team_id=team_id,
                session_id=requester_session_id,
                thread_id=requester_thread_id,
            )
            require_active_member(board, assignee_thread_id)
            title = required_text(title, "title")
            depends_on_task_ids = list(dict.fromkeys(depends_on_task_ids))
            if operation_id is not None:
                with self._store.control(requester_session_id, read_only=True) as control:
                    original = control.collaboration_fanout_for_event(operation_id)
                if original is not None:
                    event = json.loads(original.event_json)
                    payload = event["payload"]
                    if event["team_id"] != team_id or event["type"] != "task.assigned":
                        raise TeamAssignmentConflict("同一分派操作的团队或类型冲突")
                    prior = find_task(board, payload["task_id"])
                    if (prior.assignee_thread_id, prior.title, prior.description, prior.phase, prior.cycle,
                        prior.depends_on_task_ids, prior.plan_reference, payload["start_assignee"]) != (
                        assignee_thread_id, title, description, phase, cycle, depends_on_task_ids, plan_reference, start_assignee,
                    ):
                        raise TeamAssignmentConflict("同一分派操作的任务内容冲突")
                    return board, prior, original.ledger_revision
            tasks = {task.task_id: task for task in board.tasks}
            missing = [task_id for task_id in depends_on_task_ids if task_id not in tasks]
            if missing:
                raise TeamInputRejected(f"依赖任务不存在: {missing}")
            incomplete = [
                task_id
                for task_id in depends_on_task_ids
                if tasks[task_id].status != "completed"
            ]
            if incomplete:
                raise TeamInputRejected(f"依赖任务尚未完成: {incomplete}")
            now = self._now()
            task = TeamTaskDTO(
                task_id=create_prefixed_id("ttask"),
                title=title,
                description=description,
                plan_reference=plan_reference,
                phase=phase,
                cycle=cycle,
                assignee_thread_id=assignee_thread_id,
                status="in_progress",
                depends_on_task_ids=depends_on_task_ids,
                updated_by_thread_id=requester_thread_id,
                created_at=now,
                updated_at=now,
            )
            board = self._replace_board(board, tasks=[*board.tasks, task])
            board, revision = await self._persist(
                board,
                self._event(
                    board,
                    event_type="task.assigned", event_id=operation_id,
                    actor_thread_id=requester_thread_id,
                    payload={
                        "task_id": task.task_id,
                        "assignee_thread_id": assignee_thread_id,
                        "phase": phase,
                        "cycle": cycle,
                        "start_assignee": start_assignee,
                        "source_execution_id": source_execution_id,
                    },
                ),
                wakeup=self._wakeup(
                    task_assignment_message(board=board, task=task), target_thread_id=assignee_thread_id,
                    source_id=f"team:{team_id}:task:{task.task_id}:assignment",
                    idempotency_key=f"team-assignment:{task.task_id}",
                ) if start_assignee else None,
            )
            return board, task, revision

    async def update_task(
        self,
        *,
        requester_session_id: str,
        requester_thread_id: str,
        team_id: str,
        task_id: str,
        status: TeamTaskStatus,
        summary: str,
    ) -> tuple[TeamBoardDTO, TeamTaskDTO, int]:
        if status == "cancelled":
            raise ValueError("取消团队任务请使用 control_team_task，并提供当前执行身份")
        normalized_summary = summary.strip()
        if status in RESOLUTION_STATUSES and not normalized_summary:
            raise ValueError(f"status={status} 时 summary 不能为空")
        async with self._lock(team_id):
            board = self.get_for_member(
                team_id=team_id,
                session_id=requester_session_id,
                thread_id=requester_thread_id,
            )
            task = find_task(board, task_id)
            if requester_thread_id not in {
                board.coordinator_thread_id,
                task.assignee_thread_id,
            }:
                raise PermissionError("只能由协调者或任务负责人更新团队任务")
            if requester_thread_id != board.coordinator_thread_id:
                self.require_assignment_membership(board, task)
            if status not in TASK_TRANSITIONS[task.status]:
                raise ValueError(f"不允许的任务状态流转: {task.status} -> {status}")
            task = task.model_copy(
                update={
                    "status": status,
                    "summary": normalized_summary or task.summary,
                    "updated_by_thread_id": requester_thread_id,
                    "updated_at": self._now(),
                }
            )
            board = self._replace_task(board, task)
            board, revision = await self._persist(
                board,
                self._event(
                    board,
                    event_type="task.updated",
                    actor_thread_id=requester_thread_id,
                    payload={
                        "task_id": task_id,
                        "status": status,
                        "summary": normalized_summary,
                    },
                ),
                wakeup=self._wakeup(
                    task_update_message(board=board, task=task), target_thread_id=board.coordinator_thread_id,
                    source_id=f"team:{team_id}:task:{task_id}:update",
                    idempotency_key=f"team-update:{task_id}:{board.version}",
                ) if requester_thread_id != board.coordinator_thread_id and status in RESOLUTION_STATUSES else None,
            )
            return board, task, revision

    def require_assignment_membership(self, board: TeamBoardDTO, task: TeamTaskDTO) -> None:
        if task.assignee_thread_id == board.coordinator_thread_id:
            return
        with self._store.control(board.session_id, read_only=True) as control, control.read_transaction():
            if not control.collaboration_assignment_has_membership(
                board.team_id, task.task_id, task.assignee_thread_id,
            ):
                raise ClientStateConflictError("原派发的成员资格已终结；本次回报只保留在来源执行历史")

    async def record_task_cancelled(self, session_id: str, team_id: str, task_id: str,
                                    binding: tuple[str, str] | None, *, reason: str | None = None) -> TeamTaskDTO:
        async with self._lock(team_id):
            board = self._store.get(session_id, team_id)
            task = find_task(board, task_id)
            if not task_can_be_cancelled(task):
                return task
            changes = {} if binding is None else {"assigned_job_id": binding[0], "assigned_turn_id": binding[1]}
            task = task.model_copy(update={
                **changes, "status": "cancelled", "error": None,
                "updated_by_thread_id": board.coordinator_thread_id, "updated_at": self._now(),
            })
            board = self._replace_task(board, task)
            await self._persist(board, self._event(
                board, event_type="task.cancelled", actor_thread_id=board.coordinator_thread_id,
                payload={"task_id": task_id, **({"reason": reason} if reason is not None else {})},
            ))
            return task

    async def finalize_wakeup(self, record: CollaborationFanoutRecord, receipt: MessageRunAccepted) -> None:
        """消费原派发回执，恢复时沿用同一任务 Turn。"""
        wakeup = json.loads(record.wakeup_json)
        metadata = wakeup["metadata"]
        if metadata["source"] == "team_member_startup":
            return
        if metadata["source"] != "team_task_assignment":
            raise RuntimeError("collaboration wakeup 不是既有团队任务通知")
        if (receipt.dispatch.session_id, receipt.thread_id) != (record.session_id, wakeup["target_thread_id"]) or receipt.turn_id is None:
            raise RuntimeError("团队派发回执缺少原目标 Thread 的任务 Turn")
        board = next(board for board in json.loads(record.require_payload())["boards"]
                     if board["team_id"] == metadata["team_id"])
        await self.set_task_dispatched(
            session_id=record.session_id, team_id=metadata["team_id"], task_id=metadata["team_task_id"],
            actor_thread_id=board["coordinator_thread_id"], job_id=receipt.job_id, turn_id=receipt.turn_id,
        )

    async def set_task_dispatched(
        self,
        *,
        team_id: str,
        task_id: str,
        session_id: str,
        actor_thread_id: str,
        job_id: str,
        turn_id: str,
    ) -> None:
        async with self._lock(team_id):
            board = self._store.get(session_id, team_id)
            existing = find_task(board, task_id)
            binding = (existing.assigned_job_id, existing.assigned_turn_id)
            if existing.assigned_job_id is not None and binding != (job_id, turn_id):
                raise RuntimeError("团队任务已绑定其它 Job 或 Turn，拒绝恢复换绑")
            latest = self._store.latest_task_event(session_id, team_id, task_id) if existing.status == "failed" else None
            # 只撤销原调度失败写入；后续 task.updated 的用户结论由原事件因果保留。
            restored = latest.payload["previous"] if latest is not None and latest.type == "task.dispatch_failed" else {}
            if binding == (job_id, turn_id) and not restored:
                return
            task = TeamTaskDTO.model_validate(existing.model_dump() | restored | {
                "assigned_job_id": job_id,
                "assigned_turn_id": turn_id,
                "updated_at": self._now(),
                "updated_by_thread_id": actor_thread_id,
            })
            board = self._replace_task(board, task)
            await self._persist(
                board,
                self._event(
                    board,
                    event_type="task.dispatched",
                    actor_thread_id=actor_thread_id,
                    payload={"task_id": task_id, "job_id": job_id, "turn_id": turn_id},
                ),
            )

    async def set_task_dispatch_failure(
        self,
        *,
        team_id: str,
        task_id: str,
        session_id: str,
        actor_thread_id: str,
        error: str,
    ) -> None:
        async with self._lock(team_id):
            board = self._store.get(session_id, team_id)
            original = find_task(board, task_id)
            latest = self._store.latest_task_event(session_id, team_id, task_id)
            retrying_failure = original.status == "failed" and latest is not None and latest.type == "task.dispatch_failed"
            # 派发回执可能晚于成员回报。迟到的调度故障不能覆盖已经登记的业务结果。
            if original.status not in {"queued", "in_progress"} and not retrying_failure:
                return
            previous = latest.payload["previous"] if retrying_failure else {
                "status": original.status, "summary": original.summary, "error": original.error,
            }
            task = original.model_copy(
                update={
                    "status": "failed",
                    "error": error,
                    "summary": "目标线程 Job 启动失败",
                    "updated_at": self._now(),
                    "updated_by_thread_id": actor_thread_id,
                }
            )
            board = self._replace_task(board, task)
            await self._persist(
                board,
                self._event(
                    board,
                    event_type="task.dispatch_failed",
                    actor_thread_id=actor_thread_id,
                    payload={"task_id": task_id, "error": error, "previous": previous},
                ),
            )

    def with_members_and_recent_events(self, board: TeamBoardDTO) -> TeamBoardDTO:
        members_by_team = self._member_views_by_team(board.session_id, [board])
        return self._board_with_members_and_events(
            board,
            members_by_team[board.team_id],
        )

    def _member_views_by_team(
        self,
        session_id: str,
        boards: list[TeamBoardDTO],
    ) -> dict[str, list[TeamMemberDTO]]:
        members_by_team = {}
        for board in boards:
            if board.session_id != session_id:
                raise RuntimeError(
                    "团队列表包含其它 Session 的 board: "
                    f"requested={session_id}, board={board.session_id}"
                )
            members_by_team[board.team_id] = [TeamMemberDTO(
                thread_id=board.coordinator_thread_id, role="coordinator", source="coordinator",
                work_mode="write", instructions="负责拆分工作、修改代码并协调团队成员。",
                status="active", joined_at=board.created_at, updated_at=board.created_at,
            )]
        if not boards:
            return members_by_team

        with self._store.control(session_id, read_only=True) as control:
            with control.read_transaction():
                for row in control.list_team_memberships(include_instructions=True):
                    if row["team_id"] not in members_by_team:
                        continue
                    members_by_team[row["team_id"]].append(TeamMemberDTO.model_validate({
                        "thread_id": row["child_thread_id"], "role": row["role"], "source": "joined",
                        "work_mode": row["work_mode"], "joined_at": row["registered_at"],
                        "instructions": row["instructions"], "updated_at": row["registered_at"],
                    }))
            return members_by_team

    def _board_with_members_and_events(
        self,
        board: TeamBoardDTO,
        members: list[TeamMemberDTO],
    ) -> TeamBoardDTO:
        return board.model_copy(update={
            "members": members,
            "recent_events": self._store.recent_events(board.session_id, board.team_id),
        })

    async def _persist(self, board: TeamBoardDTO, event: TeamEventDTO,
                       *, wakeup: dict[str, object] | None = None) -> tuple[TeamBoardDTO, int]:
        revision = await self._store.commit(board, event, wakeup=wakeup)
        return self.with_members_and_recent_events(board), revision

    @staticmethod
    def _wakeup(message: PreparedInternalMessage, *, target_thread_id: str, source_id: str, idempotency_key: str) -> dict[str, object]:
        return {"target_thread_id": target_thread_id, "source_id": source_id,
                "idempotency_key": idempotency_key, "content": message.content, "metadata": dict(message.metadata)}

    def _replace_board(self, board: TeamBoardDTO, **updates: object) -> TeamBoardDTO:
        return board.model_copy(
            update={
                **updates,
                "version": board.version + 1,
                "updated_at": self._now(),
                "recent_events": [],
            }
        )

    def _replace_task(self, board: TeamBoardDTO, task: TeamTaskDTO) -> TeamBoardDTO:
        return self._replace_board(
            board,
            tasks=[task if item.task_id == task.task_id else item for item in board.tasks],
        )

    def _event(
        self,
        board: TeamBoardDTO,
        *,
        event_type: str,
        actor_thread_id: str,
        payload: dict[str, object],
        event_id: str | None = None,
    ) -> TeamEventDTO:
        return TeamEventDTO(
            event_id=event_id or create_prefixed_id("tevt"),
            team_id=board.team_id,
            session_id=board.session_id,
            type=event_type,
            actor_thread_id=actor_thread_id,
            created_at=self._now(),
            payload=payload,
        )

    def _lock(self, team_id: str) -> asyncio.Lock:
        return self._locks.setdefault(team_id, asyncio.Lock())

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)
