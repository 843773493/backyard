"""SessionService child-thread 列表与状态读模型。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from functools import partial

import pytest

from app.core.exceptions import NotFoundError
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.identifier import create_prefixed_id
from app.core.session_control_store import SessionControlStore
from app.core.session_control_thread_catalog.activity import (
    current_activity,
    register_activity,
    settle_activity,
)
from app.core.session_control_thread_catalog.deletion import (
    ThreadDeleteIntent,
    plan_thread_delete,
    read_thread_delete_scope,
    register_thread_delete,
)
from app.core.session_control_thread_catalog.directory import DirectoryPendingError
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_service import SessionService
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from tests.unit.services.business.session_children.helpers import (
    SUBAGENT_TYPE,
    _control_for,
    _create_child_thread,
    _owner_thread_factory,
    _start_real_child_creation_before_publish,
)


@pytest.fixture
def list_child_threads(session_service: SessionService):
    return partial(session_service.list_child_threads,
                   read_residency=ThreadResidencyTracker().snapshots, waiting_for_user=lambda *_: False)


async def test_list_child_threads_is_a_guarded_sqlite_snapshot_during_real_publish(
    session_service: SessionService,
    list_child_threads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="读取与发布交错"))
    parent_thread_id = await session_service.resolve_main_thread(parent.session_id)
    factory = _owner_thread_factory(session_service)
    with factory.for_owner_session(parent.session_id) as owner:
        delegation_id = "del_" + "e" * 32
        (
            create_task,
            resume_publish,
            record,
        ) = await _start_real_child_creation_before_publish(
            owner,
            session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            idempotency_key="consumer-read-publication-race",
            delegation_id=delegation_id,
        )
        assert record.state == "preparing"

        row_loaded = threading.Event()
        resume_reader = threading.Event()
        snapshot_flags: list[bool] = []
        reader_results = []
        reader_errors: list[Exception] = []
        original_projection = SessionControlStore.list_child_thread_rows

        def pause_after_catalog_read(control, **kwargs):
            rows = original_projection(control, **kwargs)
            if (
                not resume_reader.is_set()
                and control.database_path == owner.control_store.database_path
            ):
                snapshot_flags.append(control.connection.in_transaction)
                row_loaded.set()
                if not resume_reader.wait(timeout=10):
                    raise TimeoutError("测试读取屏障未释放")
            return rows

        monkeypatch.setattr(
            SessionControlStore,
            "list_child_thread_rows",
            pause_after_catalog_read,
        )

        def read_child_threads() -> None:
            try:

                reader_results.append(asyncio.run(list_child_threads(parent.session_id)))
            except Exception as error:  # noqa: BLE001 - 将读取线程异常传回主测试线程。
                reader_errors.append(error)

        reader = threading.Thread(target=read_child_threads, name="child-list-reader")
        reader.start()
        publication_finished_while_reader_paused = False
        try:
            assert await asyncio.to_thread(row_loaded.wait, 10)
            resume_publish.set()
            try:
                await asyncio.wait_for(asyncio.shield(create_task), timeout=0.2)
                publication_finished_while_reader_paused = True
            except TimeoutError:
                pass
        finally:
            resume_reader.set()
            await asyncio.to_thread(reader.join, 10)
            resume_publish.set()
            if not create_task.done():
                try:
                    await asyncio.wait_for(create_task, timeout=10)
                except RuntimeError:
                    pass

        assert not reader.is_alive()
        assert reader_errors == []
        assert snapshot_flags == [True]
        assert not publication_finished_while_reader_paused
        assert len(reader_results) == 1
        assert reader_results[0].items == []
        result_after_publish = await list_child_threads(parent.session_id)
        assert result_after_publish.total == 1


async def test_list_child_threads_projects_control_store_state(
    session_service: SessionService,
    list_child_threads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="父会话"))
    control = _control_for(session_service, parent.session_id)
    try:
        parent_thread_id = await session_service.resolve_main_thread(parent.session_id)
        thread_id = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="projected-delegation",
            created_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            delegation_id="del_" + "b" * 32,
            title="委派：做一件事",
        )
    finally:
        control.close()

    def reject_team_read(*_args, **_kwargs):
        raise AssertionError("普通子 Thread 列表读取了团队账本")

    monkeypatch.setattr(SessionControlStore, "list_team_memberships", reject_team_read)
    result = await list_child_threads(parent.session_id)

    assert result.parent_session_id == parent.session_id
    assert result.total == 1
    item = result.items[0]
    assert item.thread_id == thread_id
    assert item.created_at.isoformat() == "2026-06-01T12:00:00+00:00"
    assert item.delegation_id == "del_" + "b" * 32
    assert item.subagent_type == SUBAGENT_TYPE
    assert item.title == "委派：做一件事"
    assert item.admission_state == "pending"
    assert item.activity.status == "pending"


async def test_list_child_threads_derives_one_authoritative_status(
    session_service: SessionService,
    list_child_threads,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="状态派生"))
    control = _control_for(session_service, parent.session_id)
    try:
        parent_thread_id = await session_service.resolve_main_thread(parent.session_id)
        pending_thread = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="pending-member",
            created_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            delegation_id="del_" + "a" * 32,
            title="待准入",
        )
        bound_thread = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="bound-member",
            created_at=datetime(2026, 6, 1, 12, 1, tzinfo=UTC),
            delegation_id="del_" + "b" * 32,
            title="绑定完成",
            admission_state="bound",
        )
        # 此处的控制库夹具只创建初始意图，不运行 Agent。显式提交已绑定任务的排队摘要。
        from app.core.session_control_thread_catalog.activity import (
            DirectoryActivity,
            register_activity,
            settle_activity,
        )

        intent = control.get_initial_execution_intent("bound-member")
        token = register_activity(control, bound_thread, intent.execution_binding_id)
        settle_activity(control, bound_thread, token, intent.execution_binding_id, DirectoryActivity(
            None, None, intent.job_id, intent.execution_binding_id, "queued", None, False, "unknown", None,
        ))
        aborted_thread = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="aborted-member",
            created_at=datetime(2026, 6, 1, 12, 2, tzinfo=UTC),
            delegation_id="del_" + "c" * 32,
            title="发布前取消",
            publish=False,
        )
        unmember_thread = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="unmember-child",
            created_at=datetime(2026, 6, 1, 12, 3, tzinfo=UTC),
            delegation_id=None,
            title=None,
        )
        assert control.get_thread_creation_record("aborted-member").state == "aborted"
        assert aborted_thread not in {
            row.thread_id for row in control.list_child_thread_rows()
        }
        with pytest.raises(KeyError):
            control.get_initial_execution_intent("aborted-member")
    finally:
        control.close()

    result = await list_child_threads(parent.session_id)

    assert result.total == 3
    assert {item.thread_id: item.activity.status for item in result.items} == {
        pending_thread: "pending",
        bound_thread: "queued",
        unmember_thread: "pending",
    }
    unmember = next(item for item in result.items if item.thread_id == unmember_thread)
    assert unmember.admission_state == "pending"


async def test_list_child_threads_empty_in_new_session(
    session_service: SessionService,
    list_child_threads,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="无子会话"))

    result = await list_child_threads(parent.session_id)

    assert result.parent_session_id == parent.session_id
    assert result.items == []
    assert result.total == 0


async def test_list_child_threads_parent_not_found(
    list_child_threads,
) -> None:
    session_id = create_prefixed_id("ses")
    with pytest.raises(NotFoundError, match=session_id):
        await list_child_threads(session_id)


async def test_list_child_threads_orders_by_created_at_desc(
    session_service: SessionService,
    list_child_threads,
) -> None:
    parent = await session_service.create(SessionCreateRequest(title="父会话"))
    control = _control_for(session_service, parent.session_id)
    try:
        parent_thread_id = await session_service.resolve_main_thread(parent.session_id)
        earlier = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="older-child",
            created_at=datetime(2020, 1, 1, tzinfo=UTC),
            delegation_id=None,
            title=None,
        )
        later = _create_child_thread(
            control,
            owner_session_id=parent.session_id,
            coordinator_thread_id=parent_thread_id,
            key="newer-child",
            created_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            delegation_id=None,
            title=None,
        )
    finally:
        control.close()

    result = await list_child_threads(parent.session_id)

    assert [item.thread_id for item in result.items] == [later, earlier]
    # 无 member 的 child row 仍可见，并保留 owner 创建的 pending intent。
    assert result.items[0].admission_state == "pending"
    assert result.items[0].activity.status == "pending"


async def test_directory_cursor_tracks_members_and_order_only(session_service, list_child_threads):
    gateway = "gateway_" + "a" * 32
    parent = await session_service.create(SessionCreateRequest(title="同刻目录续读"))
    session = parent.session_id
    main = await session_service.resolve_main_thread(session)
    control = _control_for(session_service, session)
    binding = set_current_gateway_id(gateway)
    try:
        ids = sorted((_create_child_thread(
            control, owner_session_id=session, coordinator_thread_id=main, key=f"same-time-{i}",
            created_at=datetime(2026, 6, 1, tzinfo=UTC), delegation_id=None, title=None,
        ) for i in range(3)), reverse=True)
        page = await list_child_threads(session, limit=2)
        assert [item.thread_id for item in page.items] == ids[:2]
        assert page.next_cursor
        last = ids[-1]
        _, report, state = current_activity(control, last)
        token = register_activity(control, last, report)
        with pytest.raises(DirectoryPendingError, match="等待执行结算"):
            await list_child_threads(session, cursor=page.next_cursor)
        assert (await list_child_threads(session, thread_ids=ids[:1])).total == 1
        settle_activity(control, last, token, report, state._replace(paused=True))
        tail = await list_child_threads(session, cursor=page.next_cursor)
        assert [(item.thread_id, item.activity.status) for item in tail.items] == [(last, "paused")]
        assert tail.next_cursor is None

        token = register_activity(control, last, report)
        settle_activity(control, last, token, report, state._replace(accepted_at="2026-06-01T00:00:00.000001+00:00"))
        with pytest.raises(RuntimeError, match="stale_thread_directory_cursor"):
            await list_child_threads(session, cursor=page.next_cursor)
        page = await list_child_threads(session, limit=1)
        assert page.items[0].thread_id == last
        archive = control.begin_thread_archive(
            session, last, identity=(gateway, "local", "archive"), session_revision=parent.node_revision,
            thread_revision=control.get_thread_catalog_revision(), archived=True,
        )
        control.update_thread_archive(archive["sequence"], state="committed")
        with pytest.raises(RuntimeError, match="stale_thread_directory_cursor"):
            await list_child_threads(session, cursor=page.next_cursor)
        assert (await list_child_threads(session, report_thread_id=last)).items[0].thread_id == last
        page = await list_child_threads(session, limit=1)
        assert page.total == 2
        intent = ThreadDeleteIntent(
            (gateway, "local", "delete"), ids[1], parent.node_revision, control.get_thread_catalog_revision(), None,
        )
        plan = plan_thread_delete(scope=read_thread_delete_scope(control, intent), rejection=None)
        receipt = register_thread_delete(control, plan=plan, retired_queue_revision=0)
        assert receipt.state == "deleting"
        with pytest.raises(RuntimeError, match="stale_thread_directory_cursor"):
            await list_child_threads(session, cursor=page.next_cursor)
        assert (await list_child_threads(session)).total == 1
    finally:
        reset_current_gateway_id(binding)
        control.close()
