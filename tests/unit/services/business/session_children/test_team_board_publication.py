"""团队登记只接受已经发布的 Thread。"""

import asyncio
import json

import pytest

from app.abstractions.state_conflict import ClientStateConflictError
from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_service import SessionService
from app.services.business.team.board_manager import TeamBoardManager
from app.services.infrastructure.team.store import TeamStore
from tests.unit.services.business.session_children.helpers import (
    _owner_thread_factory,
    _start_real_child_creation_before_publish,
)


async def test_thread_publication_and_team_membership_commit_independently(
    session_service: SessionService,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="团队成员发布"))
    session_id = parent.session_id
    coordinator = await session_service.resolve_main_thread(session_id)
    factory = _owner_thread_factory(session_service)
    store = TeamStore(
        open_control=session_service.path_resolver.control_access.open, write_admission=session_service.session_write_admission,
        read_session_archive=session_service.path_resolver.catalog_store.latest_session_archive_sequence,
    )
    manager = TeamBoardManager(store=store)
    board = await manager.create(session_id=session_id, coordinator_thread_id=coordinator, name="独立团队登记")
    with factory.for_owner_session(session_id) as owner:
        task, resume, record = await _start_real_child_creation_before_publish(
            owner, session_id=session_id, coordinator_thread_id=coordinator,
            idempotency_key="team-board-before-publish", delegation_id="del_" + "f" * 32,
        )
        try:
            with pytest.raises(KeyError, match="未发布此子 Thread"):
                await manager.change_membership(
                    session_id=session_id, team_id=board.team_id, coordinator_thread_id=coordinator,
                    child_thread_id=record.child_thread_id, join=True,
                )
        finally:
            resume.set()
            await asyncio.wait_for(task, timeout=10)
        assert [member.thread_id for member in manager.get_for_member(
            session_id=session_id, team_id=board.team_id, thread_id=coordinator,
        ).members] == [coordinator]
        registration = dict(
            session_id=session_id, team_id=board.team_id, coordinator_thread_id=coordinator,
            child_thread_id=record.child_thread_id, operation_id=create_prefixed_id("tevt"),
            role="reviewer", work_mode="read_only", prompt="确认职责", instructions="只读",
        )
        revision = await manager.register_created_member(**registration)
        original = owner.control_store.get_collaboration_fanout(revision)
        assert json.loads(original.wakeup_json)["target_thread_id"] == record.child_thread_id
        assert original.wakeup_receipt_json is None
        assert owner.control_store.get_initial_execution_intent("team-board-before-publish").state == "pending"

        recovered = TeamBoardManager(store=store)
        assert await recovered.register_created_member(**registration) == revision
        assert owner.control_store.get_collaboration_fanout(revision) == original
        assert owner.control_store.get_collaboration_ledger_revision() == revision
        membership = {
            key: registration[key]
            for key in ("session_id", "team_id", "coordinator_thread_id", "child_thread_id")
        }
        joined, member = await recovered.created_member_result(**membership, registration_revision=revision)
        assert [entry.thread_id for entry in joined.members] == [coordinator, record.child_thread_id]
        assert (member.role, member.work_mode, member.instructions) == ("reviewer", "read_only", "只读")

        await recovered.change_membership(**membership, join=False)
        await recovered.change_membership(**membership, join=True)
        with pytest.raises(ClientStateConflictError, match="原团队成员资格已变更"):
            await recovered.register_created_member(**registration)
        with pytest.raises(ClientStateConflictError, match="原团队成员资格已变更"):
            await recovered.created_member_result(**membership, registration_revision=revision)
