from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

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

if TYPE_CHECKING:
    from asyncio import Future

    from app.schemas.gateway.service_plugin import PluginState
    from app.services.orchestration.resource_activation.coordinator import (
        ResourceActivationContribution,
    )


class TeamFanoutRuntime(Protocol):
    def start(self, on_state_change: Callable[[], None] | None = None) -> Future[None]: ...

    async def stop(self) -> None: ...

    def status(self) -> tuple[PluginState, str | None]: ...

    def result_is_current(self, session_id: str, thread_id: str, source_id: str) -> bool: ...

    def forget_session(self, session_id: str) -> None: ...


class WorkspaceTeamProtocol(Protocol):
    @property
    def service(self) -> TeamCoordinationProtocol: ...

    @property
    def fanout(self) -> TeamFanoutRuntime: ...

    def resource_contribution(self, session_id: str, thread_id: str) -> ResourceActivationContribution: ...

    def revoke_admission(self) -> None: ...

    async def close_admission(self) -> None: ...

    async def stop(self) -> None: ...


@runtime_checkable
class TeamCoordinationProtocol(Protocol):
    def require_ready(self) -> None: ...

    async def wakeup_dispatch_reason(
        self, session_id: str, thread_id: str, *, revision: int, job_id: str, turn_id: str | None,
    ) -> str | None: ...

    async def change_membership(self, *, session_id: str, team_id: str, child_thread_id: str, join: bool) -> TeamBoardDTO: ...

    async def recent_membership_changes(self, session_id: str, team_id: str) -> list[TeamEventDTO]: ...

    async def create_team(self, *, requester_session_id: str, requester_thread_id: str, name: str) -> TeamBoardDTO: ...

    async def list_teams(self, *, requester_session_id: str, requester_thread_id: str) -> TeamListDTO: ...

    async def board_activity(self, *, requester_session_id: str, requester_thread_id: str, team_id: str) -> dict[str, object]: ...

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
        action: TeamTaskControlAction, expected_execution_id: str | None, expected_pause_id: str | None = None,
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
        requester_tool_call_id: str | None = None,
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
