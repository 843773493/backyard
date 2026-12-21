"""任务板只在所属 Session control ledger 中提交，不再维护 JSON/event 双写。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    contextmanager,
)
from typing import TYPE_CHECKING, Protocol

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.exceptions import NotFoundError
from app.core.execution_admission_context import current_execution_admission
from app.core.phase_observer import observe_phase_sync
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.access import SessionControlOpener
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.session_lifecycle_gate import SessionOperationLease
from app.schemas.internal_v2.team import TeamBoardDTO, TeamEventDTO

from .rules import wakeup_follows_archive

if TYPE_CHECKING:
    from app.services.business.session_service import SessionService

TEAM_ID_PATTERN = re.compile(r"^team_[0-9a-f]{32}$")


class TeamWriteAdmission(Protocol):
    def __call__(self, session_id: str, *, new_operation: bool) -> AbstractAsyncContextManager[None]: ...


class TeamStoreProtocol(Protocol):
    def control(self, session_id: str, *, read_only: bool = False) -> AbstractContextManager[SessionControlStore]: ...

    async def commit(self, board: TeamBoardDTO, event: TeamEventDTO, *, wakeup: dict[str, object] | None = None) -> int: ...

    def get(self, session_id: str, team_id: str) -> TeamBoardDTO: ...

    def list(self, session_id: str) -> list[TeamBoardDTO]: ...

    def recent_events(self, session_id: str, team_id: str, *, limit: int = 20,
                      membership_only: bool = False) -> list[TeamEventDTO]: ...

    def latest_task_event(self, session_id: str, team_id: str, task_id: str) -> TeamEventDTO | None: ...


def _observe_read(session_id: str) -> None:
    admission = current_execution_admission()
    observe_phase_sync(admission.execution_id if admission is not None else session_id, "team.ledger.read")


class TeamStore:
    def __init__(self, *, open_control: SessionControlOpener,
                 write_admission: TeamWriteAdmission,
                 read_session_archive: Callable[[str], int],
                 assert_new_work: Callable[[str, str], None] | None = None) -> None:
        self._open_control = open_control
        self._write_admission = write_admission
        self._read_session_archive = read_session_archive
        self._assert_new_work = assert_new_work

    @contextmanager
    def control(self, session_id: str, *, read_only: bool = False) -> Iterator[SessionControlStore]:
        with self._open_control(session_id, read_only=read_only) as control:
            if (control.database_path.parent / "teams").exists():
                raise RuntimeError("旧团队 JSON 存储不受支持，禁止作为第二权威读取或迁移")
            yield control

    async def commit(self, board: TeamBoardDTO, event: TeamEventDTO,
                     *, wakeup: dict[str, object] | None = None) -> int:
        self._validate_team_id(board.team_id)
        departure = event.type == "member.left" and "delete_operation_id" in event.payload
        settlement = departure or (event.type == "task.cancelled"
                                   and event.payload.get("reason") in {"target_archived", "workspace_team_disabled"})
        async with self._write_admission(board.session_id, new_operation=not settlement):
            if self._assert_new_work is not None and not settlement:
                self._assert_new_work(board.session_id, event.actor_thread_id)
                if event.type == "member.joined":
                    target = event.payload.get("thread_id")
                elif event.type == "task.assigned":
                    target = event.payload.get("assignee_thread_id")
                else:
                    target = wakeup.get("target_thread_id") if wakeup else None
                if isinstance(target, str) and target != event.actor_thread_id:
                    self._assert_new_work(board.session_id, target)
            with self.control(board.session_id) as control:
                return control.commit_collaboration_board(
                    session_id=board.session_id, team_id=board.team_id, version=board.version,
                    board_json=board.model_copy(update={"members": [], "recent_events": []}).model_dump_json(),
                    event_json=event.model_dump_json(),
                    wakeup_json=None if wakeup is None else json.dumps(wakeup, ensure_ascii=False),
                    session_archive_sequence=self._read_session_archive(board.session_id)
                    if wakeup is not None or event.type == "task.assigned" else 0,
                )

    def get(self, session_id: str, team_id: str) -> TeamBoardDTO:
        self._validate_team_id(team_id)
        _observe_read(session_id)
        with self.control(session_id, read_only=True) as control:
            rows = control.collaboration_boards(team_id)
        if not rows:
            raise NotFoundError(f"团队不存在: {team_id}")
        return self._decode_board(session_id, *rows[0])

    def list(self, session_id: str) -> list[TeamBoardDTO]:
        _observe_read(session_id)
        with self.control(session_id, read_only=True) as control:
            rows = control.collaboration_boards()
        return [self._decode_board(session_id, team_id, raw) for team_id, raw in rows]

    @classmethod
    def _decode_board(cls, session_id: str, team_id: str, raw: str) -> TeamBoardDTO:
        cls._validate_team_id(team_id)
        board = TeamBoardDTO.model_validate(json.loads(raw))
        if (board.session_id, board.team_id) != (session_id, team_id):
            raise RuntimeError("团队权威 board owner/ID 与 ledger 不一致")
        return board

    def recent_events(self, session_id: str, team_id: str, *, limit: int = 20,
                      membership_only: bool = False) -> list[TeamEventDTO]:
        self._validate_team_id(team_id)
        _observe_read(session_id)
        with self.control(session_id, read_only=True) as control, control.read_transaction():
            events = [TeamEventDTO.model_validate_json(row) for row in control.collaboration_recent_events(
                team_id, limit, membership_only=membership_only,
            )]
        if any((event.session_id, event.team_id) != (session_id, team_id) for event in events):
            raise RuntimeError("团队事件与权威 owner/ID 不一致")
        return events

    def latest_task_event(self, session_id: str, team_id: str, task_id: str) -> TeamEventDTO | None:
        self._validate_team_id(team_id)
        _observe_read(session_id)
        with self.control(session_id, read_only=True) as control:
            row = control.collaboration_latest_task_event(team_id, task_id)
        if row is None:
            return None
        event = TeamEventDTO.model_validate_json(row)
        if (event.session_id, event.team_id, event.payload.get("task_id")) != (session_id, team_id, task_id):
            raise RuntimeError("团队任务事件与权威 owner/ID 不一致")
        return event

    @staticmethod
    def _validate_team_id(team_id: str) -> None:
        if not TEAM_ID_PATTERN.fullmatch(team_id):
            raise ValueError(f"非法 team_id: {team_id}")


def deliver_recipient(sessions: SessionService, control: SessionControlStore, record: CollaborationFanoutRecord,
                       lease: SessionOperationLease, thread_id: str, *, wakeup_target: str | None) -> None:
    if control.get_fence() != ("active", lease.captured_lifecycle_generation):
        outcome = "fence_closed"
    else:
        try:
            control.require_thread_present(record.session_id, thread_id)
        except (KeyError, SessionArchiveConflictError):
            outcome = "recipient_deleted"
        else:
            # 归档成员保留看板版本，显式唤醒还需通过执行准入。
            outcome = "delivered"
            if thread_id == wakeup_target:
                sessions.assert_new_work(record.session_id, thread_id)
                if not wakeup_follows_archive(control, sessions, record.session_id, record.ledger_revision, thread_id):
                    outcome = "fence_closed"
    control.finish_collaboration_delivery(record.ledger_revision, thread_id,
                                          fencing_token=lease.fencing_token, outcome=outcome)
