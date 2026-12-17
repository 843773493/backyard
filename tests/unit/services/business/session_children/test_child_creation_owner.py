"""普通委派只接受本 Session 的原发起地址。"""

import pytest

from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_service import SessionService
from tests.unit.services.business.session_children.helpers import (
    _create_real_delegated_child,
    _owner_thread_factory,
)


async def test_child_creation_rejects_foreign_coordinator_identity(
    session_service: SessionService,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="父会话"))
    coordinator = await session_service.resolve_main_thread(parent.session_id)
    factory = _owner_thread_factory(session_service)
    with factory.for_owner_session(parent.session_id) as owner:
        owned = {
            "session_id": parent.session_id,
            "coordinator_thread_id": coordinator,
            "delegation_id": "del_" + "b" * 32,
        }
        child = await _create_real_delegated_child(owner, **owned, idempotency_key="own-coordinator")
        with pytest.raises(RuntimeError, match="owner/task reference"):
            await _create_real_delegated_child(
                owner, **(owned | {"delegation_id": "del_" + "d" * 32}),
                idempotency_key="foreign-coordinator",
                reference_session_id=create_prefixed_id("ses"),
            )
        control = owner.control_store
        assert [row.thread_id for row in control.list_child_thread_rows()] == [child.child_thread_id]
        assert control.get_initial_execution_intent("own-coordinator").thread_id == child.child_thread_id
        assert not control.list_team_memberships()
        with pytest.raises(KeyError):
            control.get_thread_creation_record("foreign-coordinator")
        with pytest.raises(KeyError):
            control.get_initial_execution_intent("foreign-coordinator")
