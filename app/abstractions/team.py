from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from typing import Protocol, runtime_checkable

from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.schemas.internal_v2.team import (
    SessionTeamDirectoryDTO,
    TeamBoardDTO,
    TeamBoardSummaryDTO,
    TeamEventDTO,
    TeamListDTO,
    TeamMemberOperationDTO,
    TeamTaskControlAction,
    TeamTaskDTO,
    TeamTaskOperationDTO,
    TeamTaskPhase,
    TeamTaskStatus,
    TeamWorkMode,
)


@runtime_checkable
class TeamStoreProtocol(Protocol):
    def control(self, session_id: str, *, read_only: bool = False) -> AbstractContextManager[SessionControlStore]: ...

    async def commit(self, board: TeamBoardDTO, event: TeamEventDTO, *, wakeup: dict[str, object] | None = None) -> int: ...

    def get(self, session_id: str, team_id: str) -> TeamBoardDTO: ...

    def list(self, session_id: str) -> list[TeamBoardDTO]: ...

    def recent_events(self, session_id: str, team_id: str, *, limit: int = 20,
                      membership_only: bool = False) -> list[TeamEventDTO]: ...

    def latest_task_event(self, session_id: str, team_id: str, task_id: str) -> TeamEventDTO | None: ...


class TeamFanoutProtocol(Protocol):
    def require_ready(self) -> None: ...

    async def reconcile(self, session_id: str) -> None: ...

    async def dispatch(self, session_id: str, revision: int) -> str | None: ...

    async def cancel_assignment(
        self, session_id: str, team_id: str, task_id: str,
        cancel: Callable[[CollaborationFanoutRecord, RuntimeExecutionWakeup | None], Awaitable[None]],
    ) -> None: ...


@runtime_checkable
class TeamCoordinationProtocol(Protocol):
    async def create_team(self, *, requester_session_id: str, requester_thread_id: str, name: str) -> TeamBoardDTO: ...

    async def list_teams(self, *, requester_session_id: str, requester_thread_id: str) -> TeamListDTO: ...

    async def get_board(
        self,
        *,
        requester_session_id: str,
        requester_thread_id: str,
        team_id: str,
    ) -> TeamBoardDTO: ...

    async def list_summaries(
        self, *, requester_session_id: str, requester_thread_id: str,
    ) -> list[TeamBoardSummaryDTO]: ...

    async def list_directory(self, session_id: str, *, include_details: bool) -> SessionTeamDirectoryDTO: ...

    async def control_task(
        self, *, session_id: str, thread_id: str, team_id: str, task_id: str,
        action: TeamTaskControlAction, expected_execution_id: str | None,
    ) -> TeamTaskDTO: ...

    async def create_member(
        self,
        *,
        requester_session_id: str,
        requester_thread_id: str,
        requester_agent_id: str,
        requester_job_id: str,
        requester_tool_call_id: str,
        team_id: str,
        role: str,
        startup_prompt: str,
        instructions: str,
        work_mode: TeamWorkMode,
    ) -> TeamMemberOperationDTO: ...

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
        plan_reference: str | None = None,
    ) -> TeamTaskOperationDTO: ...

    async def update_task(
        self,
        *,
        requester_session_id: str,
        requester_thread_id: str,
        team_id: str,
        task_id: str,
        status: TeamTaskStatus,
        summary: str,
    ) -> TeamTaskOperationDTO: ...
