from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.session_subagent import OwnerThreadCreationFactoryProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.team import TeamStoreProtocol
from app.core.identifier import create_prefixed_id
from app.core.session_control_store import SessionControlStore
from app.schemas.internal_v2.team import (
    TeamBoardDTO,
    TeamEventDTO,
    TeamListDTO,
    TeamMemberDTO,
    TeamTaskDTO,
    TeamTaskPhase,
    TeamTaskStatus,
)

from .messages import task_assignment_message, task_update_message
from .rules import (
    RESOLUTION_STATUSES,
    TASK_TRANSITIONS,
    find_member,
    find_task,
    normalize_plan_reference,
    require_active_member,
    require_coordinator,
    required_text,
    task_can_be_cancelled,
)


class TeamBoardManager:
    """串行化并持久化团队任务板；不启动 Session Job。"""

    def __init__(self, *, store: TeamStoreProtocol, factory: OwnerThreadCreationFactoryProtocol) -> None:
        self._store = store
        self._factory = factory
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

    def prepare_thread_departure(
        self, control: SessionControlStore, session_id: str, thread_id: str, operation_id: str,
    ) -> Callable[[sqlite3.Connection], None] | None:
        with control.read_transaction() as connection:
            membership = control.team_membership_admission(thread_id, connection=connection)
            if membership is None:
                return None
            team_id = membership["team_id"]
            (board_json,) = control.collaboration_boards(team_id)
            board = TeamBoardDTO.model_validate_json(board_json)
            if (board.session_id, board.team_id) != (session_id, team_id):
                raise RuntimeError("团队 board 与删除目标归属不符")
            control.check_team_departure(connection, board.model_dump(mode="json"), thread_id, membership["admission_state"])
        updated = self._replace_board(board)
        event = self._event(updated, event_type="member.left", actor_thread_id=board.coordinator_thread_id,
                            payload={"thread_id": thread_id, "delete_operation_id": operation_id})

        def settle(connection: sqlite3.Connection) -> None:
            control.commit_collaboration_board(
                session_id=session_id, team_id=team_id, version=updated.version,
                board_json=updated.model_dump_json(), event_json=event.model_dump_json(), connection=connection,
            )

        return settle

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
    ) -> tuple[TeamBoardDTO, TeamTaskDTO, int]:
        if cycle < 1:
            raise ValueError("cycle 必须大于等于 1")
        description = required_text(description, "description")
        if plan_reference is not None:
            plan_reference = normalize_plan_reference(plan_reference)
            if len(description) > 1024:
                raise ValueError("引用计划时，任务分工说明不能超过 1024 字符")
        async with self._lock(team_id):
            board = self.get_for_coordinator(
                team_id=team_id,
                session_id=requester_session_id,
                thread_id=requester_thread_id,
            )
            require_active_member(board, assignee_thread_id)
            tasks = {task.task_id: task for task in board.tasks}
            missing = [task_id for task_id in depends_on_task_ids if task_id not in tasks]
            if missing:
                raise ValueError(f"依赖任务不存在: {missing}")
            incomplete = [
                task_id
                for task_id in depends_on_task_ids
                if tasks[task_id].status != "completed"
            ]
            if incomplete:
                raise ValueError(f"依赖任务尚未完成: {incomplete}")
            now = self._now()
            task = TeamTaskDTO(
                task_id=create_prefixed_id("ttask"),
                title=required_text(title, "title"),
                description=description,
                plan_reference=plan_reference,
                phase=phase,
                cycle=cycle,
                assignee_thread_id=assignee_thread_id,
                status="in_progress",
                depends_on_task_ids=list(dict.fromkeys(depends_on_task_ids)),
                updated_by_thread_id=requester_thread_id,
                created_at=now,
                updated_at=now,
            )
            board = self._replace_board(board, tasks=[*board.tasks, task])
            board, revision = await self._persist(
                board,
                self._event(
                    board,
                    event_type="task.assigned",
                    actor_thread_id=requester_thread_id,
                    payload={
                        "task_id": task.task_id,
                        "assignee_thread_id": assignee_thread_id,
                        "phase": phase,
                        "cycle": cycle,
                        "start_assignee": start_assignee,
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
        with self._factory.for_owner_session(board.session_id, read_only=True) as owner, owner.control_store.read_transaction():
            control = owner.control_store
            revision = control.collaboration_assignment_revision(board.team_id, task.task_id)
            current = next((row for row in control.list_team_memberships()
                            if row["child_thread_id"] == task.assignee_thread_id and row["team_id"] == board.team_id), None)
            if current is None or int(current["registered_revision"]) > revision:
                raise ClientStateConflictError("原派发的成员资格已终结；本次回报只保留在来源执行历史")

    async def record_task_cancelled(self, session_id: str, team_id: str, task_id: str,
                                    binding: tuple[str, str] | None) -> TeamTaskDTO:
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
                payload={"task_id": task_id},
            ))
            return task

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
            retrying_failure = latest is not None and latest.type == "task.dispatch_failed"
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
        coordinators_by_team = {}
        members_by_team = {}
        for board in boards:
            if board.session_id != session_id:
                raise RuntimeError(
                    "团队列表包含其它 Session 的 board: "
                    f"requested={session_id}, board={board.session_id}"
                )
            coordinators_by_team[board.team_id] = board.coordinator_thread_id
            members_by_team[board.team_id] = [TeamMemberDTO(
                thread_id=board.coordinator_thread_id, role="coordinator", source="coordinator",
                work_mode="write", instructions="负责拆分工作、修改代码并协调团队成员。",
                status="active", joined_at=board.created_at, updated_at=board.created_at,
            )]
        if not boards:
            return members_by_team

        with self._factory.for_owner_session(session_id, read_only=True) as thread_owner:
            control = thread_owner.control_store
            with control.read_transaction():
                memberships = control.list_team_memberships()
                delegated = {row["delegation_id"] for row in memberships if row["delegation_id"] is not None}
                for row in memberships:
                    if row["delegation_id"] is not None or row["team_id"] not in members_by_team:
                        continue
                    members_by_team[row["team_id"]].append(TeamMemberDTO.model_validate({
                        "thread_id": row["child_thread_id"], "role": row["role"], "source": "joined",
                        "work_mode": row["work_mode"], "joined_at": row["registered_at"],
                        "updated_at": row["registered_at"],
                    }))
                for row in control.list_collaboration_members(
                    coordinator_session_id=session_id
                ):
                    if row.state == "registering" or (row.state == "published" and row.delegation_id not in delegated):
                        continue
                    seed = json.loads(row.task_seed)
                    context = seed["trusted_context"]
                    team_id = context.get("team_id")
                    if not isinstance(team_id, str) or team_id not in coordinators_by_team:
                        continue
                    coordinator_thread_id = coordinators_by_team[team_id]
                    if row.coordinator_thread_id != coordinator_thread_id or context["coordinator_thread_id"] != coordinator_thread_id:
                        raise RuntimeError(f"团队成员的冻结协调线程不一致: {row.delegation_id}")
                    if row.child_thread_id is None:
                        if row.state == "published":
                            raise RuntimeError(f"published 团队成员缺少 child thread: {row.delegation_id}")
                        continue
                    if row.state == "cancelled":
                        status = "cancelled"
                        updated_at = row.updated_at
                    elif row.state == "published":
                        intent = control.get_initial_execution_intent(
                            row.creation_idempotency_key
                        )
                        if intent.thread_id != row.child_thread_id:
                            raise RuntimeError(
                                "published 团队成员与 initial execution intent 不一致: "
                                f"delegation_id={row.delegation_id}, "
                                f"member_thread_id={row.child_thread_id}, "
                                f"intent_thread_id={intent.thread_id}"
                            )
                        control.validate_initial_execution_readiness(intent)
                        status = "active" if intent.state == "bound" else "pending"
                        updated_at = intent.intent_updated_at
                    else:
                        raise RuntimeError(
                            "团队成员状态非法（fail closed）: "
                            f"delegation_id={row.delegation_id}, state={row.state!r}"
                        )
                    members_by_team[team_id].append(TeamMemberDTO(
                        thread_id=row.child_thread_id, delegation_id=row.delegation_id,
                        role=row.role, source="delegated", work_mode=context["work_mode"],
                        instructions=seed.get("untrusted_instructions", ""), status=status,
                        joined_at=row.registered_at, updated_at=updated_at,
                    ))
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
    ) -> TeamEventDTO:
        return TeamEventDTO(
            event_id=create_prefixed_id("tevt"),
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
