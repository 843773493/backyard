"""协作同库 mutation、cold pending、恢复与真实 activation owner 联验。"""

from __future__ import annotations

import asyncio
import errno
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    compute_capability_profile_hash,
)
from app.core.exceptions import NotFoundError
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import JobEventBus
from app.core.path_utils import (
    get_session_creation_service,
    get_session_path_resolver,
    workspace_context,
)
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ComposerQueueInput
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.team import TeamBoardDTO, TeamEventDTO
from app.services.business.job.service import JobService
from app.services.business.message_service import MessageService
from app.services.business.resource_derivations.team import (
    TEAM_CONTEXT_SOURCES,
    TEAM_EVENT_SOURCE_ID,
    TEAM_FACETS,
    TEAM_LEDGER_SOURCE_ID,
    TeamFacetLoader,
    team_facet_id,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.activation.body import (
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    EXECUTION_SCHEDULING_MIGRATION_SQL,
    TEAM_OBSERVATIONS_MIGRATION_SQL,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from app.services.orchestration.resource_activation import (
    ResourceActivationContribution,
    ResourceActivationCoordinator,
    ResourceActivationError,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher
from app.workspace_lifecycle import _prune_collaboration_payloads
from plugins.team.fanout_service import (
    TeamFanoutService,
)
from plugins.team.service import TeamCoordinationService
from plugins.team.settlement import settle_disabled
from plugins.team.store import TeamStore
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema26,
)
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.unit.services.business.session_service_test_support import (
    SessionServiceConfigStub,
    prepare_session_test_workspace,
)

SESSION = "ses_019c3df7f8527d568e834acf3c0f6612"

FANOUT_PROCESS = r'''
import asyncio,os,sys
from pathlib import Path
from threading import RLock
from app.core.path_utils import get_session_creation_service,get_session_path_resolver,workspace_context
from app.core.workspace_identity import load_or_create_workspace_id
from app.core.session_control_store import SessionControlStore
from app.services.business.session_service import SessionService
from plugins.team.service import TeamCoordinationService
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.owner_thread_creation_factory import OwnerThreadCreationFactory
from plugins.team.fanout_service import TeamFanoutService
from tests.support.session_catalog_owner import fixture_catalog_scope
from tests.unit.services.business.session_service_test_support import SessionServiceConfigStub
workspace,session,mode=sys.argv[1:]
workspace=Path(workspace)
root=workspace/".bkyd/sessions"
with fixture_catalog_scope(),workspace_context(load_or_create_workspace_id(workspace),workspace):
    resolver=get_session_path_resolver(root)
    sessions=SessionService(config_service=SessionServiceConfigStub(),trace_event_store=TraceEventStore(sessions_dir=root),
        workspace_id=resolver.workspace_id,path_resolver=resolver,creation_service=get_session_creation_service(root))
    factory=OwnerThreadCreationFactory(sessions_root=root,workspace_id=resolver.workspace_id,path_resolver=resolver)
    fanout=TeamFanoutService(sessions=sessions,dispatcher=None,publication_lock=RLock())
    with factory.for_owner_session(session) as owner:
        record=owner.control_store.list_collaboration_fanouts(pending_only=True)[-1]
    finish=SessionControlStore.finish_collaboration_delivery
    count=0
    def receipt(self,*args,**kwargs):
        global count
        if mode=="zero":
            os._exit(81)
        finish(self,*args,**kwargs)
        count+=1
        if count==(1 if mode=="partial" else len(record.recipients)):
            os._exit(82)
    SessionControlStore.finish_collaboration_delivery=receipt
    asyncio.run(fanout.reconcile(session))
raise AssertionError("fanout退出注入未命中")
'''


class RejectDispatcher:
    async def submit(self, *args, **kwargs):
        raise AssertionError("cold collaboration pending 不得派生 runtime wakeup")


@pytest.fixture(params=["/private/team/state.sqlite", r"C:\private\team\state.sqlite", r"\\host\private\team\state.sqlite"])
def native_team_failure(request):
    return PermissionError(errno.EACCES, "原生团队存储不可读", request.param)


@pytest.fixture
async def team_case(request):
    context, _, workspace = prepare_session_test_workspace(test_file=Path(request.node.path), node_id=request.node.nodeid)
    workspace_id = load_or_create_workspace_id(workspace)
    sessions_root = workspace / ".bkyd/sessions"
    bundle = seed_catalog_session_bundle(sessions_root, SESSION,
        current_model_plan_id="default")
    with workspace_context(workspace_id, workspace):
        resolver = get_session_path_resolver(sessions_root)
        saver = RolloutCheckpointSaver(sessions_root, frozen_context_sources=TEAM_CONTEXT_SOURCES)
        sessions = SessionService(config_service=SessionServiceConfigStub(), trace_event_store=TraceEventStore(sessions_dir=sessions_root),
                                  workspace_id=workspace_id, path_resolver=resolver, creation_service=get_session_creation_service(sessions_root))
        factory = OwnerThreadCreationFactory(sessions_root=sessions_root, workspace_id=workspace_id, path_resolver=resolver)
        lock = RLock()
        fanout = TeamFanoutService(sessions=sessions, dispatcher=RejectDispatcher(), publication_lock=lock)
        store = TeamStore(open_control=resolver.control_access.open, write_admission=sessions.session_write_admission,
                          read_session_archive=resolver.catalog_store.latest_session_archive_sequence)
        with factory.for_owner_session(SESSION) as thread_owner:
            control = thread_owner.control_store
            main = resolver.main_thread_id(SESSION)
            created = resolver.catalog_store.get_node(SESSION).created_at
            board = TeamBoardDTO(team_id="team_" + "a" * 32, name="协作验证", session_id=SESSION, coordinator_thread_id=main,
                                 version=1, created_at=created, updated_at=created)
            case = SimpleNamespace(context=context, workspace=workspace, root=sessions_root, main=main, sessions=sessions,
                                   factory=factory, saver=saver, fanout=fanout, store=store, control=control, board=board,
                                   lock=lock, bundle=bundle)
            await commit_board(case)
            yield case
            await fanout.stop()
            control.close()
            resolver.catalog_store.close()
    context.close()


async def commit_board(case, *, name=None, wakeup=None):
    board = case.board
    if name is not None:
        board = board.model_copy(update={"version": board.version + 1, "name": name})
    event = TeamEventDTO(event_id="tevt_" + uuid4().hex, team_id=board.team_id, session_id=SESSION,
                         type="team.created" if board.version == 1 else "team.updated", actor_thread_id=case.main,
                         created_at=board.created_at, payload={"name": board.name})
    revision = await case.store.commit(board, event, wakeup=wakeup)
    case.board = board
    return revision


@pytest.fixture
def team_maintenance(team_case):
    with WorkspaceStateStore(workspace_root=team_case.workspace) as workspace_state:
        schedule = workspace_state.collaboration_maintenance
        access = team_case.sessions.path_resolver.control_access
        access.register_collaboration_maintenance = schedule.register
        yield schedule
        access.register_collaboration_maintenance = None


@pytest.mark.asyncio
async def test_team_maintenance_reclaims_settled_payloads_in_resumable_batches(team_case, team_maintenance, monkeypatch):
    case, schedule = team_case, team_maintenance
    await case.fanout.reconcile(SESSION)
    original = case.control.get_collaboration_fanout(1)
    await commit_board(case, name="更新看板" * 1024)
    await case.fanout.reconcile(SESSION)
    for index in range(21):
        await commit_board(case, name=f"{index} 更新看板" * 1024)
    await case.fanout.reconcile(SESSION)
    last_success = case.control.get_collaboration_ledger_revision()
    pending = await commit_board(case, name="更晚的待投递")
    await case.fanout.stop()

    def bytes_on_disk():
        return case.control.connection.execute(
            "SELECT sum(length(CAST(payload_json AS BLOB))) FROM collaboration_fanouts",
        ).fetchone()[0]
    before = bytes_on_disk()
    async with case.sessions.session_read_admission(SESSION):
        assert await asyncio.create_task(_prune_collaboration_payloads(case.sessions, schedule)) == 0
        assert bytes_on_disk() == before and schedule.position(SESSION) == 0

    def interrupt(*_args):
        raise OSError("回收已提交，维护进度尚未提交")

    with monkeypatch.context() as scoped:
        scoped.setattr(schedule, "advance", interrupt)
        with pytest.raises(ExceptionGroup, match="团队投递快照维护"):
            await _prune_collaboration_payloads(case.sessions, schedule)
    assert schedule.position(SESSION) == 0
    assert case.control.get_collaboration_fanout(1).payload_json is None
    assert case.control.get_collaboration_fanout(17).payload_json is not None

    for _ in range(4):
        await _prune_collaboration_payloads(case.sessions, schedule)
    assert schedule.due(8) == ()
    after = bytes_on_disk()
    assert after < before // 5
    retained = [record.ledger_revision for record in case.control.list_collaboration_fanouts()
                if record.payload_json is not None]
    assert retained == [last_success, pending]
    (case.context.artifacts_dir / "team-fanout-maintenance.json").write_text(
        json.dumps({"before_bytes": before, "after_bytes": after, "before_snapshots": pending,
                    "after_snapshots": len(retained)}) + "\n", encoding="utf-8",
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(case.sessions.path_resolver, "maintenance_node_range", interrupt)
        assert await _prune_collaboration_payloads(case.sessions, schedule) == 0
    board = json.loads(original.require_payload())["boards"][0]
    async with case.sessions.session_write_admission(SESSION):
        with case.sessions.path_resolver.control_access.open(SESSION) as control:
            args = {"session_id": SESSION, "team_id": board["team_id"], "version": board["version"],
                    "event_json": original.event_json, "session_archive_sequence": 0}
            assert control.commit_collaboration_board(board_json=json.dumps(board), **args) == 1
            with pytest.raises(RuntimeError, match="preimage 冲突"):
                control.commit_collaboration_board(board_json=json.dumps(board | {"name": "不同的正文"}), **args)

            lease = control.get_lease(control.get_collaboration_fanout(pending).lease_id)
            control.finish_collaboration_delivery(pending, case.main, fencing_token=lease.fencing_token,
                                                  outcome="fence_closed")
            control.finish_collaboration_fanout(pending, fencing_token=lease.fencing_token, cancelled=True)
    await _prune_collaboration_payloads(case.sessions, schedule)
    assert case.control.get_collaboration_fanout(last_success).payload_json is not None
    recovered = TeamFanoutService(sessions=case.sessions, dispatcher=RejectDispatcher(), publication_lock=case.lock)
    await recovered.start()
    try:
        assert recovered._accepted[SESSION, case.main].record.ledger_revision == last_success
        last = await commit_board(case, name="冷恢复后的成功投递")
        await recovered.reconcile(SESSION)
        await recovered.stop()
        await _prune_collaboration_payloads(case.sessions, schedule)
        assert case.control.get_collaboration_fanout(last_success).payload_json is None
        assert case.control.get_collaboration_fanout(last).payload_json is not None
    finally:
        await recovered.stop()


async def create_member(case, name):
    profile = {"goal_enabled": False}
    with case.factory.for_owner_session(SESSION) as thread_owner:
        result = await thread_owner.create(
            idempotency_key="member-" + name, session_id=SESSION, thread_id=None, delegation_id=None,
            initial_state="idle", artifact_manifest={}, request_intent={"display_title": name},
            session_metadata={"graph_binding": {"graph_id": "deep-agent", "graph_revision": 1, "graph_schema_hash": "sha256:" + "a" * 64,
                                                 "capability_profile_hash": compute_capability_profile_hash(capability_profile=profile)},
                              "capability_profile": profile, "task_seed": None, "task_reference": None},
        )
    board = case.store.get(SESSION, case.board.team_id)
    board = board.model_copy(update={"version": board.version + 1})
    await case.store.commit(board, TeamEventDTO(
        event_id="tevt_" + uuid4().hex, team_id=board.team_id, session_id=SESSION, type="member.joined",
        actor_thread_id=case.main, created_at=board.created_at,
        payload={"thread_id": result.child_thread_id, "role": "reviewer", "work_mode": "read_only", "instructions": "只读验证"},
    ))
    case.board = board
    return result.child_thread_id


async def test_member_team_summary_does_not_decode_tasks_from_another_team(team_case):
    case = team_case
    member = await create_member(case, "team-summary-reviewer")
    service = TeamCoordinationService(
        store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=None, controls=None,
    )
    other = case.board.model_copy(update={"team_id": "team_" + "b" * 32, "name": "无关团队", "version": 1})
    await case.store.commit(other, TeamEventDTO(
        event_id="tevt_" + uuid4().hex, session_id=SESSION, team_id=other.team_id,
        type="team.created", actor_thread_id=case.main, created_at=other.created_at, payload={"name": other.name},
    ))
    # 模拟无关看板的损坏任务。只有能读取该团队的调用涉及该任务投影。
    case.control.connection.execute(
        "UPDATE collaboration_boards SET board_json=json_set(board_json,'$.tasks',json('[{}]')) WHERE team_id=?",
        (other.team_id,),
    )
    board, = await service.list_summaries(requester_session_id=SESSION, requester_thread_id=member)
    assert board.team_id == case.board.team_id
    assert [row.thread_id for row in board.members] == [case.main, member]
    other_session = create_prefixed_id("ses")
    seed_catalog_session_bundle(case.root, other_session)
    with pytest.raises(NotFoundError, match="团队不存在"):
        await service.get_board(
            requester_session_id=other_session,
            requester_thread_id=case.sessions.path_resolver.main_thread_id(other_session),
            team_id=board.team_id,
        )
    with pytest.raises(ValidationError):
        await service.list_summaries(requester_session_id=SESSION, requester_thread_id=case.main)


@pytest.mark.parametrize("delivered_before_archive", [False, True])
async def test_archive_reconciles_original_wakeup_without_later_dispatch(team_case, delivered_before_archive):
    case = team_case
    child = await create_member(case, "archive-member")
    sibling = await create_member(case, "available-member")
    await case.fanout.start()
    await case.fanout.stop()
    dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions, job_service=RejectDispatcher())
    case.fanout._dispatcher = dispatcher
    message = internal_message_factory.build(
        kind="team_task_update", control="归档前创建的唤醒", metadata={"source": "team_task_update"},
        sections=(PromptSection("control_context", {"team_id": case.board.team_id}),
                  PromptSection("team_task_update", {"status": "completed"})),
    )
    revision = await commit_board(case, name="归档前通知", wakeup={
        "target_thread_id": child, "source_id": "archive-team-source", "idempotency_key": "archive-original-wakeup",
        "content": message.content, "metadata": dict(message.metadata),
    })
    if delivered_before_archive:
        await case.fanout.reconcile(SESSION)

    def set_archived(archived):
        return case.control.begin_thread_archive(
            SESSION, child, identity=("gateway_test", "user:archive-test", uuid4().hex), session_revision=1,
            thread_revision=case.control.get_thread_catalog_revision(), archived=archived,
        )

    operation = set_archived(True)
    case.control.update_thread_archive(operation["sequence"], state="committed")
    assert set_archived(False)["state"] == "committed"
    await case.fanout.start()
    assert await case.fanout.dispatch(SESSION, revision) is None
    record = case.control.get_collaboration_fanout(revision)
    assert record.state == "cancelled" and record.wakeup_receipt_json is None
    assert {item.thread_id: item.state for item in record.recipients} == {
        case.main: "delivered", sibling: "delivered",
        child: "delivered" if delivered_before_archive else "fence_closed",
    }
    assert dispatcher.submitted(SESSION, child, idempotency_key="archive-original-wakeup") is None
    assert {item.facet for item in case.fanout.capture_sources(SESSION, child).snapshots if item.available} == set(TEAM_FACETS)
    assert (revision in delivered_revisions(case, child)) == delivered_before_archive


def team_snapshots(case):
    return case.fanout.capture_sources(SESSION, case.main).snapshots


@pytest.mark.asyncio
async def test_leaving_team_withdraws_active_membership_without_changing_thread(team_case):
    case = team_case
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=None, controls=None)
    child = await create_member(case, "leaving")
    membership = {"session_id": SESSION, "team_id": case.board.team_id, "child_thread_id": child}
    await case.fanout.start()
    original = case.control.get_thread_creation_record("member-leaving")
    assert not case.control.list_initial_execution_intents()
    requester = {"requester_session_id": SESSION, "requester_thread_id": case.main, "team_id": case.board.team_id}
    assigned = await service.assign_task(**requester, assignee_thread_id=child, title="核对退出资格",
        description="完成前阻挡退出", phase="test", cycle=1, depends_on_task_ids=[], start_assignee=False)
    with pytest.raises(ValueError, match=assigned.task.task_id):
        await service.change_membership(**membership, join=False)
    await service.update_task(**requester, task_id=assigned.task.task_id, status="completed", summary="已结算")
    assert {snapshot.resource_id for snapshot in case.fanout.capture_sources(SESSION, child).snapshots} == {
        team_facet_id(case.board.team_id, child, facet) for facet in TEAM_FACETS
    }
    left = await service.change_membership(**membership, join=False)
    assert all(member.thread_id != child for member in left.members)
    with pytest.raises(PermissionError, match="不是团队成员"):
        await service.get_board(**(requester | {"requester_thread_id": child}))
    assert case.control.get_thread_creation_record("member-leaving") == original
    assert not case.fanout.capture_sources(SESSION, child).snapshots
    assert (await service.change_membership(**membership, join=False)).version == left.version
    joined = await service.change_membership(**membership, join=True)
    member = next(member for member in joined.members if member.thread_id == child)
    assert (member.source, member.delegation_id) == ("joined", None)
    assert (await service.change_membership(**membership, join=True)).version == joined.version
    events = await service.recent_membership_changes(SESSION, case.board.team_id)
    assert [(event.type, event.payload["thread_id"]) for event in events] == [
        ("member.joined", child), ("member.left", child), ("member.joined", child),
    ]


def delivered_revisions(case, thread):
    return [record.ledger_revision for record in case.control.list_collaboration_fanouts()
            if any(item.thread_id == thread and item.state == "delivered" for item in record.recipients)]


@pytest.mark.asyncio
async def test_schema27_receipts_preserve_frozen_facets_after_explicit_upgrade(team_case):
    case = team_case
    child = await create_member(case, "migration-member")
    await case.fanout.reconcile(SESSION)
    record = case.control.get_collaboration_fanout(delivered_revisions(case, case.main)[-1])
    payload = json.loads(record.payload_json)
    member, = payload["members"]
    membership = {
        "team_id": case.board.team_id, "coordinator_thread_id": case.main,
        "members": [{key: member[key] for key in ("delegation_id", "child_thread_id", "role", "state", "admission_state")}],
    }
    expected = json.dumps({
        "membership": sha256_jcs({"content": canonical_json_bytes({
            "session_id": SESSION, "thread_id": case.main, "membership": [membership],
        }).decode()}),
        "tasks": sha256_jcs({"content": canonical_json_bytes({
            "session_id": SESSION, "thread_id": case.main, "tasks": payload["boards"],
        }).decode()}),
    }, sort_keys=True, separators=(",", ":"))
    for member in payload["members"]:
        assert member["child_thread_id"] == child
        member["task_seed"] = json.dumps({"trusted_context": {"team_id": member["team_id"]}})
        del member["team_id"]
    storage = case.saver._storage.storage
    storage.initialize(SESSION, "", thread_id=case.main)
    with storage._connect(case.main, session_id=SESSION) as connection:
        restore_schema26(connection)
    storage.migrate_schema(case.main, session_id=SESSION, to_version=27,
        migration_name="execution_queue_026_027", migration_sql=EXECUTION_SCHEDULING_MIGRATION_SQL)
    with storage._connect(case.main, session_id=SESSION) as connection:
        connection.execute("INSERT INTO team_source_observations VALUES (?,?,?,?,?)",
                           (SESSION, case.main, record.ledger_revision, record.event_hash, json.dumps(payload)))
    storage.migrate_schema(case.main, session_id=SESSION, to_version=28,
        migration_name="team_observations_027_028", migration_sql=TEAM_OBSERVATIONS_MIGRATION_SQL)
    with sqlite3.connect(storage.index_path(SESSION, "", thread_id=case.main)) as connection:
        assert connection.execute("SELECT ledger_revision,event_hash,facet_hashes_json FROM team_source_observations").fetchall() == [
            (record.ledger_revision, record.event_hash, expected),
        ]


def admission(case, ordinal):
    key = str(ordinal)
    case.saver.accept_turn(SESSION, thread_id=case.main, accepted_ingress_id="ingress-" + key, acceptance_idempotency_key="accept-" + key,
        job_id="job-" + key, admission_idempotency_key="admit-" + key, payload="验证", turn_id="turn-" + key, root_item_id="root-" + key)
    execution = case.saver.execution_for_turn(SESSION, thread_id=case.main, turn_id="turn-" + key)
    return case.saver.execution_admission(SESSION, thread_id=case.main, execution_id=execution)


def coordinator(case, *, enabled=True, thread=None):
    return ResourceActivationCoordinator(
        registry=ResourceRegistry(publication_lock=case.lock, declared_kinds=frozenset({"team_state"})),
        contributions=(ResourceActivationContribution(
            capture=partial(case.fanout.capture_sources, SESSION, thread or case.main),
            authorize=partial(case.fanout.authorized_sources, SESSION, thread or case.main),
        ),) if enabled else (),
        saver=case.saver,
        body_store=ResourceActivationBodyStore(case.saver._storage, case.saver._detail_store), wait_seconds=0.025, poll_seconds=0.002)


async def test_warm_ordinary_thread_gets_team_sources_only_while_a_member(team_case):
    case = team_case
    with case.factory.for_owner_session(SESSION) as owner:
        creation = await owner.create(
            idempotency_key="join-existing-thread", session_id=SESSION, thread_id=None, delegation_id=None,
            initial_state="idle", artifact_manifest={},
            session_metadata={
                "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None, "task_reference": None,
            },
        )
    child = creation.child_thread_id
    await case.fanout.start()
    assert not case.fanout.capture_sources(SESSION, child).descriptors
    assert (SESSION, child) not in case.fanout._published
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory, saver=case.saver, jobs=None, controls=None)
    address = {"session_id": SESSION, "team_id": case.board.team_id, "child_thread_id": child}
    await service.change_membership(**address, join=True)
    active = case.fanout.capture_sources(SESSION, child)
    assert {source.resource_id for source in active.descriptors} == {
        team_facet_id(case.board.team_id, child, facet) for facet in TEAM_FACETS
    }
    await service.change_membership(**address, join=False)
    assert not case.fanout.capture_sources(SESSION, child).descriptors
    assert (SESSION, child) not in case.fanout._published


def prepare(case, active, frozen, key, wire, activation):
    manager = ContextSourceManager(owner=ContextSourceOwnerKey(SESSION, case.main), control_state_port=case.saver)
    with session_thread_owner_scope(MutationIntentOwner(SESSION, case.main), langgraph_thread_id=case.main), execution_admission_scope(active, langgraph_thread_id=case.main):
        return case.saver.prepare_context_for_provider(SESSION, case.main, turn_id=active.turn_id, execution_id=active.execution_id,
            plan_creation_idempotency_key=key, seal_idempotency_key="seal:" + key,
            context_source_manager=manager, tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
            model_call_id=frozen.model_call_id or key, activation_snapshot=frozen,
            authorize_frozen_sources=activation.authorized_source_ids,
            **wire("fixture-model", "chat_completions"))


@pytest.mark.asyncio
async def test_partial_fanout_cold_restart_only_recovers_pending_and_rejects_old_token(team_case, monkeypatch):
    case = team_case
    children = [await create_member(case, name) for name in ("one", "two")]
    original = SessionControlStore.finish_collaboration_delivery
    calls = Counter()

    def fail_one(control, revision, thread_id, **kwargs):
        calls[thread_id] += 1
        if thread_id == children[0]:
            raise OSError("投递回执提交失败")
        original(control, revision, thread_id, **kwargs)

    monkeypatch.setattr(SessionControlStore, "finish_collaboration_delivery", fail_one)
    with pytest.raises(ExceptionGroup, match="部分投递失败"):
        await case.fanout.reconcile(SESSION)
    records = case.control.list_collaboration_fanouts(pending_only=True)
    assert records and all(any(item.thread_id == children[0] and item.error for item in row.recipients) for row in records)
    tokens = {record.ledger_revision: case.control.get_lease(record.lease_id).fencing_token for record in records}
    first_delivered = set(delivered_revisions(case, children[0]))
    monkeypatch.setattr(SessionControlStore, "finish_collaboration_delivery", original)
    recovered = TeamFanoutService(sessions=case.sessions, dispatcher=RejectDispatcher(), publication_lock=case.lock)
    await recovered.start()
    try:
        assert case.control.list_collaboration_fanouts(pending_only=True) == ()
        assert set(delivered_revisions(case, children[0])) == first_delivered | set(tokens)
        assert {item.facet for item in recovered.capture_sources(SESSION, children[0]).snapshots if item.available} == set(TEAM_FACETS)
        for row in records:
            with pytest.raises(RuntimeError, match="lease/token"):
                case.control.finish_collaboration_delivery(row.ledger_revision, children[0], fencing_token=tokens[row.ledger_revision], outcome="delivered")
        for child in children:
            assert not case.saver._storage.storage.index_path(SESSION, "", thread_id=child).exists()
    finally:
        await recovered.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn", "model_call"])
async def test_real_activation_freezes_latest_active_boundary_and_never_reads_ledger(team_case, monkeypatch, boundary):
    case = team_case
    await case.fanout.start()
    monkeypatch.setattr(case.fanout._changed, "set", lambda: None)
    parent = await coordinator(case).freeze_execution(admission=admission(case, 1),
        policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={"team_state": boundary}))
    first = await coordinator(case).commit_model_call(await coordinator(case).capture_model_call(parent=parent, model_call_id=str(uuid4())))
    await commit_board(case, name="后续变化")
    await case.fanout.reconcile(SESSION)
    snapshots = team_snapshots(case)
    published = {item.resource_id: item for item in snapshots}
    previous = {item.resource_id: item for item in first.bindings}
    assert previous[team_facet_id(case.board.team_id, case.main, "membership")].revision == published[team_facet_id(case.board.team_id, case.main, "membership")].revision
    assert previous[team_facet_id(case.board.team_id, case.main, "tasks")].revision != published[team_facet_id(case.board.team_id, case.main, "tasks")].revision

    def no_ledger(*args, **kwargs):
        raise AssertionError("activation request 禁止读取 collaboration ledger")

    monkeypatch.setattr(case.factory, "for_owner_session", no_ledger)
    second = await coordinator(case).commit_model_call(await coordinator(case).capture_model_call(parent=parent, model_call_id=str(uuid4())))
    assert second.bindings == first.bindings if boundary == "turn" else second.bindings != first.bindings
    assert team_snapshots(case) == snapshots


@pytest.mark.asyncio
async def test_required_unready_revision_blocks_dispatch_and_ready_without_source_rewrite(team_case, monkeypatch):
    case = team_case
    await case.fanout.start()
    monkeypatch.setattr(case.fanout._changed, "set", lambda: None)
    valid = {snapshot.resource_id: snapshot for snapshot in team_snapshots(case)}
    latest = await commit_board(case, name="连续变化一")
    latest = await commit_board(case, name="连续变化二")
    assert not all(snapshot.available for snapshot in team_snapshots(case))
    for snapshot in team_snapshots(case):
        previous = valid[snapshot.resource_id]
        assert snapshot.payload is None and snapshot.retained_revision == previous.revision
        assert snapshot.revision == previous.revision and snapshot.source_lineage == previous.source_lineage
        assert case.fanout._published[(SESSION, case.main)].last_valid_snapshot(snapshot.resource_id) is previous
    with pytest.raises(ResourceActivationError, match="source-unavailable"):
        await coordinator(case).freeze_execution(admission=admission(case, 1),
            policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}))
    await case.fanout.reconcile(SESSION)
    assert max(delivered_revisions(case, case.main)) == latest
    frozen = await coordinator(case).freeze_execution(admission=case.saver.execution_admission(SESSION, thread_id=case.main,
        execution_id=case.saver.execution_for_turn(SESSION, thread_id=case.main, turn_id="turn-1")),
        policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}))
    assert frozen.registry_generation == max(snapshot.generation for snapshot in team_snapshots(case))
    record = case.control.get_collaboration_fanout(latest)
    for binding in frozen.bindings:
        assert binding.captured_registry_generation == next(item.generation for item in team_snapshots(case) if item.resource_id == binding.resource_id)
        assert binding.source_lineage_ref is not None
        assert binding.source_lineage_ref.sources == tuple(sorted((
            (TEAM_LEDGER_SOURCE_ID, str(latest)), (TEAM_EVENT_SOURCE_ID, record.event_hash),
        )))
    assert case.saver._storage.checkpoints.read_context_source_control_states(SESSION, thread_id=case.main) == ()


@pytest.mark.asyncio
async def test_fence_closed_and_recipient_deleted_finish_without_late_source_append(team_case):
    case = team_case
    child = await create_member(case, "deleted")
    original_revision = await commit_board(case, name="待删除")
    case.control.connection.execute("DELETE FROM thread_catalog WHERE thread_id=?", (child,))
    case.control.cas_fence_transition(expected_generation=1, new_state="deleting")
    await case.fanout.reconcile(SESSION)
    record = case.control.get_collaboration_fanout(original_revision)
    assert record.state == "cancelled"
    assert {item.state for item in record.recipients} == {"fence_closed"}
    assert not case.saver._storage.storage.index_path(SESSION, "", thread_id=case.main).exists()
    assert case.control.list_non_terminal_leases() == ()


@pytest.mark.asyncio
async def test_fanout_notification_after_session_delete_does_not_stop_other_teams(team_case, monkeypatch):
    case = team_case
    resolver = case.sessions.path_resolver
    old_path = resolver.resolve_session_node(SESSION)
    other_session = create_prefixed_id("ses")
    seed_catalog_session_bundle(case.root, other_session)
    other = case.board.model_copy(update={
        "session_id": other_session, "coordinator_thread_id": resolver.main_thread_id(other_session),
        "team_id": "team_" + "b" * 32,
    })
    async with asyncio.timeout(10):
        await case.fanout.start()
        ready = asyncio.Event()
        resume = asyncio.Event()
        reconcile = case.fanout.reconcile

        async def wait_before_reconcile(session_id):
            if session_id == SESSION:
                ready.set()
                await resume.wait()
            await reconcile(session_id)

        monkeypatch.setattr(case.fanout, "reconcile", wait_before_reconcile)
        await commit_board(case, name="会话删除前的最后一次变更")
        try:
            await ready.wait()
            deleted = await resolver.delete_subtree(idempotency_key="team-stale-notification", root_node_id=SESSION)
            assert deleted.record_state == "completed"
            event = TeamEventDTO(
                event_id="tevt_" + uuid4().hex, team_id=other.team_id, session_id=other_session,
                type="team.created", actor_thread_id=other.coordinator_thread_id,
                created_at=other.created_at, payload={"name": other.name},
            )
            revision = await case.store.commit(other, event)
        finally:
            resume.set()
        with case.factory.for_owner_session(other_session, read_only=True) as owner:
            while owner.control_store.get_collaboration_fanout(revision).state != "completed":
                case.fanout.require_ready()
                await asyncio.sleep(.02)
        assert not old_path.exists()
        case.fanout.require_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["event", "recipient", "payload", "lease"])
async def test_frozen_fanout_damage_fails_closed(team_case, damage):
    case = team_case
    record = case.control.get_collaboration_fanout(1)
    if damage == "event":
        case.control.connection.execute("UPDATE collaboration_fanouts SET event_hash=?", ("f" * 64,))
    elif damage == "recipient":
        case.control.connection.execute("DELETE FROM collaboration_deliveries")
    elif damage == "payload":
        payload = json.loads(record.payload_json)
        payload["boards"][0]["name"] = "损坏"
        case.control.connection.execute("UPDATE collaboration_fanouts SET payload_json=?", (json.dumps(payload),))
    else:
        case.control.connection.execute("UPDATE session_operation_leases SET preimage_hash=? WHERE lease_id=?", ("f" * 64, record.lease_id))
    with pytest.raises(RuntimeError, match="collaboration fanout"):
        case.control.get_collaboration_fanout(1)


@pytest.mark.asyncio
async def test_real_fanout_uses_versioned_graph_loaders_and_accepted_inputs_only(team_case, monkeypatch):
    case = team_case
    await case.fanout.start()
    calls = []
    load = TeamFacetLoader.__call__

    def capture(loader, inputs):
        calls.append({"facet": loader.facet, "inputs": {
            source_id: {"revision": source.revision, "content": source.content}
            for source_id, source in inputs.items()
        }})
        return load(loader, inputs)

    def no_ledger(*args, **kwargs):
        raise AssertionError("Team graph 发布只能消费已接受输入")

    monkeypatch.setattr(TeamFacetLoader, "__call__", capture)
    with monkeypatch.context() as accepted_only:
        accepted_only.setattr(case.factory, "for_owner_session", no_ledger)
        assert team_snapshots(case)
    assert not calls
    monkeypatch.setattr(case.fanout._changed, "set", lambda: None)
    original = {snapshot.facet: snapshot for snapshot in team_snapshots(case)}
    revision = await commit_board(case, name="图接线任务变化")
    assert not calls
    await case.fanout.reconcile(SESSION)
    assert [call["facet"] for call in calls] == list(TEAM_FACETS)
    record = case.control.get_collaboration_fanout(revision)
    changed_tasks = {snapshot.facet: snapshot for snapshot in team_snapshots(case)}
    assert changed_tasks["membership"].revision == original["membership"].revision
    assert changed_tasks["tasks"].revision != original["tasks"].revision
    for call in calls[-len(TEAM_FACETS):]:
        assert call["inputs"] == {
            TEAM_LEDGER_SOURCE_ID: {"revision": str(revision), "content": record.payload_json},
            TEAM_EVENT_SOURCE_ID: {"revision": record.event_hash, "content": record.event_hash},
        }
    await create_member(case, "graph-member")
    await case.fanout.reconcile(SESSION)
    changed_members = {snapshot.facet: snapshot for snapshot in team_snapshots(case)}
    assert changed_members["membership"].revision != changed_tasks["membership"].revision
    assert changed_members["tasks"].revision == changed_tasks["tasks"].revision
    for descriptor in case.fanout.capture_sources(SESSION, case.main).descriptors:
        assert descriptor.source_ids == (TEAM_LEDGER_SOURCE_ID, TEAM_EVENT_SOURCE_ID)
        assert descriptor.loader_version == TeamFacetLoader.version
    (case.context.artifacts_dir / "team-loader-actual.json").write_text(json.dumps({
        "loader_calls": calls,
        "delivered_revisions": delivered_revisions(case, case.main),
        "snapshots": [{"resource_id": snapshot.resource_id, "revision": snapshot.revision,
                       "generation": snapshot.generation, "payload": snapshot.payload,
                       "source_lineage": snapshot.source_lineage} for snapshot in team_snapshots(case)],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn", "model_call"])
async def test_tail_guidance_seal_and_restart_keep_old_item_bytes_and_independent_facets(
    team_case, team_maintenance, frozen_provider_wire, boundary,
):
    case = team_case
    await case.fanout.start()
    active = admission(case, 1)
    activation = coordinator(case)
    parent = await activation.freeze_execution(admission=active,
        policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={"team_state": boundary}))
    call_one = str(uuid4())
    frozen = await activation.commit_model_call(await activation.capture_model_call(parent=parent, model_call_id=call_one))
    first = prepare(case, active, frozen, call_one, frozen_provider_wire, activation)
    first_assembly = case.saver.get_context_assembly(SESSION, case.main, assembly_id=first["assembly_id"])
    index = case.saver._storage.storage.index_path(SESSION, "", thread_id=case.main)
    with sqlite3.connect(index) as connection:
        before = connection.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall()
        source_count = connection.execute("SELECT count(*) FROM context_source_control_states").fetchone()[0]
    assert source_count == len(TEAM_FACETS)
    await commit_board(case, name="未seal中间变化")
    await commit_board(case, name="只激活最新变化")
    await case.fanout.reconcile(SESSION)
    second_key = str(uuid4())
    second_frozen = await activation.commit_model_call(await activation.capture_model_call(parent=parent, model_call_id=second_key))
    second = prepare(case, active, second_frozen, second_key, frozen_provider_wire, activation)
    with sqlite3.connect(index) as connection:
        after = connection.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall()
        assert after[:len(before)] == before
        assert connection.execute("SELECT count(*) FROM context_source_control_states").fetchone()[0] == len(TEAM_FACETS)
    assert after == before
    second_assembly = case.saver.get_context_assembly(SESSION, case.main, assembly_id=second["assembly_id"])
    first_frames = first_assembly.seal_binding.prefix.state.frames
    second_frames = second_assembly.seal_binding.prefix.state.frames
    assert all("团队工具通过 search_tools 发现" not in frame.content for frame in first_frames if frame.role == "system")
    assert any("团队工具通过 search_tools 发现" in frame.content for frame in first_frames if frame.role == "user")
    assert second_frames[:len(first_frames)] == first_frames
    assert len(second_frames) == len(first_frames) if boundary == "turn" else len(second_frames) == len(first_frames) + 1
    assert await _prune_collaboration_payloads(case.sessions, team_maintenance) > 0
    assert case.control.get_collaboration_fanout(1).payload_json is None
    with RolloutCheckpointSaver(case.root) as restored:
        original = restored.load_sealed_resource_activation(SESSION, thread_id=case.main, assembly_id=first_assembly.assembly_id,
            model_call_id=first_assembly.model_call_id)
        assert original.to_dict() == frozen.to_dict()
        assert restored.get_context_assembly(SESSION, case.main, assembly_id=second["assembly_id"]).seal_binding is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn", "model_call"])
async def test_stopped_team_contribution_withdraws_adopted_sources_at_next_model_call(team_case, frozen_provider_wire, boundary):
    case = team_case
    await case.fanout.start()
    active = admission(case, 1)
    policy = ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={"team_state": boundary})
    enabled = coordinator(case)
    parent = await enabled.freeze_execution(admission=active, policy=policy)
    first_key = str(uuid4())
    first_frozen = await enabled.commit_model_call(await enabled.capture_model_call(parent=parent, model_call_id=first_key))
    first = prepare(case, active, first_frozen, first_key, frozen_provider_wire, enabled)
    first_assembly = case.saver.get_context_assembly(SESSION, case.main, assembly_id=first["assembly_id"])
    first_frames = first_assembly.seal_binding.prefix.state.frames
    assert any("团队工具通过 search_tools 发现" in frame.content for frame in first_frames if frame.role == "user")
    await case.fanout.stop()
    assert not team_snapshots(case)

    with RolloutCheckpointSaver(case.root, frozen_context_sources=TEAM_CONTEXT_SOURCES) as saver:
        stopped = SimpleNamespace(saver=saver, main=case.main, lock=case.lock)
        disabled = coordinator(stopped, enabled=False)
        second_key = str(uuid4())
        second_frozen = await disabled.commit_model_call(await disabled.capture_model_call(parent=parent, model_call_id=second_key))
        assert second_frozen.bindings == (first_frozen.bindings if boundary == "turn" else ())
        second = prepare(stopped, active, second_frozen, second_key, frozen_provider_wire, disabled)
        second_assembly = saver.get_context_assembly(SESSION, case.main, assembly_id=second["assembly_id"])
        second_frames = second_assembly.seal_binding.prefix.state.frames
        assert second_frames[:len(first_frames)] == first_frames
        source_ids = {team_facet_id(case.board.team_id, case.main, facet) for facet in TEAM_FACETS}
        withdrawn = {ref.source_identity: ref.source_revision for frame in second_frames[len(first_frames):]
                     for ref in frame.item_refs if ref.source_identity in source_ids}
        assert withdrawn == dict.fromkeys(source_ids, sha256_jcs({"content": ""}))


@pytest.mark.asyncio
async def test_coordinator_updates_only_the_changed_team_source(team_case, frozen_provider_wire):
    case = team_case
    original_team = case.board
    other = original_team.model_copy(update={"team_id": "team_" + "b" * 32})
    await case.store.commit(other, TeamEventDTO(
        event_id="tevt_" + uuid4().hex, session_id=SESSION, team_id=other.team_id,
        type="team.created", actor_thread_id=case.main, created_at=other.created_at, payload={"name": other.name},
    ))
    await case.fanout.start()
    active = admission(case, 1)
    activation = coordinator(case)
    parent = await activation.freeze_execution(admission=active, policy=ResourceActivationPolicySnapshot(
        default_boundary="turn", boundaries={"team_state": "model_call"},
    ))

    async def seal_call():
        key = str(uuid4())
        frozen = await activation.commit_model_call(await activation.capture_model_call(parent=parent, model_call_id=key))
        receipt = prepare(case, active, frozen, key, frozen_provider_wire, activation)
        assembly = case.saver.get_context_assembly(SESSION, case.main, assembly_id=receipt["assembly_id"])
        return assembly.seal_binding.prefix.state.frames

    first = await seal_call()
    all_ids = {team_facet_id(team_id, case.main, facet)
               for team_id in (original_team.team_id, other.team_id) for facet in TEAM_FACETS}
    observed = {ref.source_identity for frame in first for ref in frame.item_refs}
    assert observed & all_ids == all_ids
    await commit_board(case, name="仅修改第一个同名团队")
    await case.fanout.reconcile(SESSION)
    second = await seal_call()
    assert second[:len(first)] == first
    updates = {ref.source_identity for frame in second[len(first):] for ref in frame.item_refs}
    assert updates & all_ids == {team_facet_id(original_team.team_id, case.main, "tasks")}


@pytest.mark.asyncio
async def test_queue_acceptance_does_not_freeze_team_before_active_slot(team_case):
    case = team_case
    await case.fanout.start()
    first = admission(case, 1)
    queued = admission(case, 2)
    latest = await commit_board(case, name="排队后激活前变化")
    await case.fanout.reconcile(SESSION)
    assert case.saver._storage.executions.mark_job_terminal_status(session_id=SESSION, thread_id=case.main, job_id=first.job_id, status="cancelled")
    frozen = await coordinator(case).freeze_execution(admission=queued,
        policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}))
    assert frozen.registry_generation == max(snapshot.generation for snapshot in team_snapshots(case))
    latest_record = case.control.get_collaboration_fanout(latest)
    for binding in frozen.bindings:
        assert binding.captured_registry_generation == next(item.generation for item in team_snapshots(case) if item.resource_id == binding.resource_id)
        assert binding.source_lineage_ref is not None
        assert binding.source_lineage_ref.sources == tuple(sorted((
            (TEAM_LEDGER_SOURCE_ID, str(latest)), (TEAM_EVENT_SOURCE_ID, latest_record.event_hash),
        )))
    task_binding = next(binding for binding in frozen.bindings if binding.resource_id == team_facet_id(case.board.team_id, case.main, "tasks"))
    assert "排队后激活前变化" in case.saver.read_resource_activation_payload(
        frozen, task_binding, storage_owner=(SESSION, case.main),
    )["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["zero", "partial", "all"])
async def test_process_exit_after_zero_partial_all_delivery_recovers_same_original_fanout(team_case, monkeypatch, mode):
    case = team_case
    children = [await create_member(case, name) for name in ("crash-one", "crash-two")]
    await case.fanout.reconcile(SESSION)
    revision = await commit_board(case, name="固定退出窗口")
    record = case.control.get_collaboration_fanout(revision)
    old_token = case.control.get_lease(record.lease_id).fencing_token
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", FANOUT_PROCESS, str(case.workspace), SESSION, mode,
        cwd=case.context.project_root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    output, _ = await asyncio.wait_for(process.communicate(), 20)
    (case.context.artifacts_dir / f"fanout-crash-{mode}.log").write_bytes(output)
    assert process.returncode == (81 if mode == "zero" else 82), output.decode()
    interrupted = case.control.get_collaboration_fanout(revision)
    pending = {item.thread_id for item in interrupted.recipients if item.state == "pending"}
    assert len(pending) == {"zero": 3, "partial": 2, "all": 0}[mode]
    assert interrupted.state == "pending"
    counts = Counter()
    receive = SessionControlStore.finish_collaboration_delivery

    def observed(control, revision, thread_id, **kwargs):
        counts[thread_id] += 1
        receive(control, revision, thread_id, **kwargs)

    monkeypatch.setattr(SessionControlStore, "finish_collaboration_delivery", observed)
    recovered = TeamFanoutService(sessions=case.sessions, dispatcher=RejectDispatcher(), publication_lock=case.lock)
    await recovered.start()
    try:
        assert set(counts) == pending
        assert all(count == 1 for count in counts.values())
        finished = case.control.get_collaboration_fanout(revision)
        assert finished.payload_json == record.payload_json and finished.event_hash == record.event_hash
        assert finished.state == "completed"
        assert case.control.get_lease(record.lease_id).state == "completed"
        for thread in (case.main, *children):
            assert delivered_revisions(case, thread).count(revision) == 1
        with pytest.raises(RuntimeError, match="lease/token"):
            case.control.finish_collaboration_delivery(revision, case.main, fencing_token=old_token, outcome="delivered")
    finally:
        await recovered.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_point", ["receipt", "task_binding"])
async def test_original_wakeup_receipt_recovers_without_second_admission_or_job(
    team_case, team_maintenance, crash_point, native_team_failure, caplog, monkeypatch,
):
    case = team_case
    child = await create_member(case, "receipt-member")
    calls = []

    async def start_job(session_id, content, **kwargs):
        binding = kwargs["execution_binding"]
        assert isinstance(binding, TurnExecutionIdentity)
        calls.append({**kwargs, "content": content})
        return JobDispatchSnapshotDTO(session_id=session_id, thread_id=kwargs["thread_id"], job_id=binding.job_id,
            job_status="queued", queued_jobs_ahead=0, queued_job_count=1, pending_job_count=1)

    dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions,
        job_service=SimpleNamespace(start_job=start_job, thread_input_admission=lambda *args, **kwargs: nullcontext(),
                                    assert_session_control_open=lambda _session_id, _thread_id: None))
    case.fanout._dispatcher = dispatcher
    # 让前台操作命中故障，再由新实例恢复同一回执。
    monkeypatch.setattr(case.fanout._changed, "wait", asyncio.Event().wait)
    await case.fanout.start()
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=None, controls=None)

    async def failed_finalize(record, receipt):
        if crash_point == "task_binding":
            await service.finalize_wakeup(record, receipt)
        raise native_team_failure

    case.fanout.bind_wakeup_finalizer(failed_finalize)
    with pytest.raises(RuntimeError, match="目标线程调度失败") as caught:
        await service.assign_task(requester_session_id=SESSION, requester_thread_id=case.main,
            team_id=case.board.team_id, assignee_thread_id=child, title="原始任务", description="恢复原通知回执",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True,
            plan_reference="./openspec/changes/example/tasks.md#L42-L48")
    original = next(record for record in case.control.list_collaboration_fanouts() if record.wakeup_json is not None)
    assert original.wakeup_receipt_json is not None and original.state == "pending"
    original_task = case.store.get(SESSION, case.board.team_id).tasks[0]
    assert original_task.status == "failed"
    assert caught.value.__cause__ is native_team_failure
    assert original_task.error == str(caught.value)
    assert native_team_failure.filename not in original_task.error
    assert all(value in original_task.error for value in (
        SESSION, case.board.team_id, original_task.task_id, "stage=task_dispatch", "PermissionError", "errno=13",
    ))
    visible = await service.get_board(requester_session_id=SESSION, requester_thread_id=case.main, team_id=case.board.team_id)
    assert "private" not in visible.model_dump_json()
    with closing(SessionControlStore(case.control.database_path, read_only=True)) as cold:
        assert "private" not in "\n".join(cold.connection.iterdump())
    assert any(record.exc_info and record.exc_info[1] is native_team_failure for record in caplog.records)
    await service._boards.set_task_dispatch_failure(session_id=SESSION, team_id=case.board.team_id,
        task_id=original_task.task_id, actor_thread_id=case.main, error="同一原操作再次未收口")
    # 超过展示页的无关任务事件不能抹掉原任务 dispatch_failed 的恢复因果。
    for index in range(25):
        await service.assign_task(requester_session_id=SESSION, requester_thread_id=case.main,
            team_id=case.board.team_id, assignee_thread_id=case.main, title=f"无关任务{index}", description="不触发通知",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=False)
    await _prune_collaboration_payloads(case.sessions, team_maintenance)
    assert case.control.get_collaboration_fanout(original.ledger_revision).wakeup_json == original.wakeup_json
    await case.fanout.stop()
    recovered = TeamFanoutService(sessions=case.sessions,
        dispatcher=dispatcher, publication_lock=case.lock)
    fresh_store = TeamStore(open_control=case.sessions.path_resolver.control_access.open, write_admission=case.sessions.session_write_admission,
                            read_session_archive=case.sessions.path_resolver.catalog_store.latest_session_archive_sequence)
    fresh = TeamCoordinationService(store=fresh_store, session_service=case.sessions, fanout=recovered,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=None, controls=None)
    recovered.bind_wakeup_finalizer(fresh.finalize_wakeup)
    await recovered.start()
    try:
        # 先恢复来源，再结算已受理派发。显式查询也沿同一锁读取原回执。
        dispatched_job_id = await recovered.dispatch(SESSION, original.ledger_revision)
        finished = case.control.get_collaboration_fanout(original.ledger_revision)
        receipt = json.loads(original.wakeup_receipt_json)
        job_id = receipt["job_id"]
        assert finished.state == "completed" and finished.wakeup_receipt_json == original.wakeup_receipt_json
        board = await fresh.get_board(requester_session_id=SESSION, requester_thread_id=case.main, team_id=case.board.team_id)
        restored = next(task for task in board.tasks if task.task_id == original_task.task_id)
        assert (restored.assigned_job_id, restored.status, restored.summary, restored.error) == (job_id, "in_progress", None, None)
        assert dispatched_job_id == job_id
        assert fresh_store.get(SESSION, case.board.team_id).version == board.version
        assert len(calls) == 1 and calls[0]["thread_id"] == child
        assert restored.assigned_turn_id == receipt["turn_id"] == calls[0]["execution_binding"].turn_id
        assert restored.plan_reference == "openspec/changes/example/tasks.md#L42-L48"
        assert restored.plan_reference in calls[0]["content"]
        conflicting = MessageRunAccepted.model_validate(receipt).model_copy(update={"turn_id": "replacement-turn"})
        with pytest.raises(RuntimeError, match="其它 Job"):
            await fresh.finalize_wakeup(finished, conflicting)
        with sqlite3.connect(case.saver._storage.storage.index_path(SESSION, "", thread_id=child)) as connection:
            assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
        for _ in range(6):
            await _prune_collaboration_payloads(case.sessions, team_maintenance)
        retired = case.control.get_collaboration_fanout(original.ledger_revision)
        assert retired.payload_json is None and "content" not in json.loads(retired.wakeup_json)
        assert retired.matches_wakeup(json.loads(original.wakeup_json))
        assert not retired.matches_wakeup(json.loads(original.wakeup_json) | {"content": "正文已变化"})
        assert await recovered.dispatch(SESSION, original.ledger_revision) == job_id
        assert len(calls) == 1
    finally:
        await recovered.stop()


async def _paused_assignment(case, child, execute, monkeypatch):
    messages = MessageService(main_thread_resolver=case.sessions.path_resolver.main_thread_id,
                              checkpointer=case.saver, workspace_root=case.workspace)
    queue = ExecutionQueueService(sessions_dir=case.root, owner=case.saver, input_reader=messages.accepted_job_message)

    jobs = JobService(job_event_bus=JobEventBus(), job_executor=SimpleNamespace(run=execute),
        input_owner=messages, execution_queue_service=queue, terminal_status_writer=case.saver,
        session_lifecycle_guard=case.sessions.path_resolver.resolve_session_node_for_runtime,
        queue_write_admission=case.sessions.session_write_admission)
    dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions, job_service=jobs)
    case.fanout._dispatcher = dispatcher
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory, saver=case.saver, jobs=jobs, controls=None)
    case.fanout.bind_wakeup_finalizer(service.finalize_wakeup)
    monkeypatch.setattr(case.fanout._changed, "wait", asyncio.Event().wait)
    await case.fanout.start()
    await jobs.control_thread_advancement(SESSION, child, action="pause", expected_execution_id=None)
    assign = partial(service.assign_task, requester_session_id=SESSION, requester_thread_id=case.main,
        team_id=case.board.team_id, assignee_thread_id=child, title="旧团队排队任务", description="停用后结算",
        phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True)
    return queue, jobs, dispatcher, service, assign


@pytest.mark.asyncio
async def test_claimed_team_assignment_recovers_missing_source_receipt_after_disable(team_case, monkeypatch):
    case = team_case
    child = await create_member(case, "claimed-before-disable")
    executions = []
    started, finish = asyncio.Event(), asyncio.Event()

    async def execute(job):
        executions.append(job.job_id)
        job.progress_reporter("agent_loop_ready")
        started.set()
        await finish.wait()
        admission = (await queue.record(SESSION, child, job.job_id)).cursor.admission
        case.saver.converge_execution(SESSION, thread_id=child, turn_id=admission.turn_id,
            execution_id=admission.execution_id, outcome="completed_empty", turn_status="completed_empty")
        return ""

    queue, jobs, dispatcher, _, assign = await _paused_assignment(case, child, execute, monkeypatch)

    def fail_source_receipt(*args, **kwargs):
        raise OSError("团队账本回执写入中断")

    with monkeypatch.context() as fault:
        fault.setattr(SessionControlStore, "record_collaboration_wakeup_receipt", fail_source_receipt)
        with pytest.raises(RuntimeError, match="目标线程调度失败") as failure:
            await assign()
        assert str(failure.value.__cause__) == "团队账本回执写入中断"
    original, = (row for row in case.control.list_collaboration_fanouts() if row.wakeup_json is not None)
    task, = case.store.get(SESSION, case.board.team_id).tasks
    wakeup = dispatcher.submitted(SESSION, child, idempotency_key=f"team-assignment:{task.task_id}")
    receipt = MessageRunAccepted.model_validate_json(case.saver.runtime_wakeup_dispatch_receipt(wakeup))
    try:
        await jobs.control_thread_advancement(SESSION, child, action="resume",
            expected_pause_id=(await jobs.thread_control_snapshot(SESSION, child)).pause_id)
        await asyncio.wait_for(started.wait(), timeout=10)
        claimed = await queue.record(SESSION, child, receipt.job_id)
        assert claimed.claim_generation == 1 and claimed.cursor.admission.turn_id == receipt.turn_id
        pending = case.control.get_collaboration_fanout(original.ledger_revision)
        assert pending.state == "pending" and pending.wakeup_receipt_json is None
        await case.fanout.close_admission()
        with pytest.raises(ClientStateConflictError, match="暂不能提交团队操作"):
            await assign()
        await case.fanout.stop()
    finally:
        finish.set()
        await jobs.settle_jobs([receipt.job_id])

    await settle_disabled(sessions=case.sessions, queue=queue, jobs=jobs, saver=case.saver, dispatcher=dispatcher)
    recovered = TeamFanoutService(sessions=case.sessions, dispatcher=dispatcher, publication_lock=case.lock)
    await recovered.start()
    try:
        assert await recovered.dispatch(SESSION, original.ledger_revision) == receipt.job_id
        with closing(SessionControlStore(case.control.database_path, read_only=True)) as cold:
            settled = cold.get_collaboration_fanout(original.ledger_revision)
        assert settled.state == "completed"
        assert MessageRunAccepted.model_validate_json(settled.wakeup_receipt_json) == receipt
        restored, = case.store.get(SESSION, case.board.team_id).tasks
        assert (restored.task_id, restored.assigned_job_id, restored.assigned_turn_id) == (
            task.task_id, receipt.job_id, receipt.turn_id,
        )
        terminal = await queue.record(SESSION, child, receipt.job_id)
        assert (terminal.phase, terminal.claim_generation, terminal.outcome) == ("terminal", 1, "completed_empty")
        assert executions == [receipt.job_id]
    finally:
        await recovered.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_receipt", [False, True], ids=["board-write", "wakeup-receipt"])
async def test_committed_team_disable_retries_original_withdrawal_after_board_write_fails(team_case, monkeypatch, missing_receipt):
    case = team_case
    child = await create_member(case, "disable-queued-member")
    async def unexpected_execution(job):
        pytest.fail(f"暂停中的原 Job 不应开始执行: {job.job_id}")

    queue, jobs, dispatcher, service, assign = await _paused_assignment(case, child, unexpected_execution, monkeypatch)
    if missing_receipt:
        finish = case.saver.finish_runtime_wakeup

        def fail_receipt(wakeup, *, dispatch_generation, receipt=None, error=None):
            if receipt is not None:
                raise OSError("原队列已接收，唤醒回执尚未写入")
            return finish(wakeup, dispatch_generation=dispatch_generation, error=error)

        with monkeypatch.context() as failed:
            failed.setattr(case.saver, "finish_runtime_wakeup", fail_receipt)
            with pytest.raises(RuntimeError, match="目标线程调度失败"):
                await assign()
    else:
        await assign()
    assigned, = case.store.get(SESSION, case.board.team_id).tasks
    wakeup = dispatcher.submitted(SESSION, child, idempotency_key=f"team-assignment:{assigned.task_id}")
    assert wakeup is not None
    assert (case.saver.runtime_wakeup_dispatch_receipt(wakeup) is None) == missing_receipt

    # 同一次停用也要撤回仅写入团队账本、尚未进入执行队列的原工作。
    _, unsent, revision = await service._boards.assign_task(
        requester_session_id=SESSION, requester_thread_id=case.main, team_id=case.board.team_id,
        assignee_thread_id=child, title="未派发的团队任务", description="从原账本撤回",
        phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True, plan_reference=None,
    )
    await case.fanout.stop()
    operation_id, message_id = create_prefixed_id("adm"), create_prefixed_id("msg")
    user_input = case.saver.enqueue_composer_input(SESSION, child, operation_id=operation_id, message_id=message_id,
        submission_hash=sha256_jcs("普通用户输入"), delivery="after_execution",
        frozen=ComposerQueueInput("default", "default", None, None, datetime.now(UTC).isoformat(), "普通用户输入", "text", {}))
    original_job = await queue.record(SESSION, child, wakeup.job_id)
    assert original_job.phase == "queued"

    async def fail_board_write(*args, **kwargs):
        raise OSError("队列撤回之后、面板提交之前退出")

    settle = partial(settle_disabled, sessions=case.sessions, queue=queue, jobs=jobs, saver=case.saver, dispatcher=dispatcher)
    with monkeypatch.context() as failed:
        failed.setattr(TeamStore, "commit", fail_board_write)
        with pytest.raises(OSError, match="面板提交之前退出"):
            await settle()
    assert (await queue.record(SESSION, child, wakeup.job_id)).outcome == "cancelled"
    terminal = case.saver.execution_terminal_result(original_job.cursor.admission)
    assert terminal.failure == {"code": "workspace_team_disabled", "message": "工作区已停用团队协作，原输入在领取前取消"}
    assert case.store.get(SESSION, case.board.team_id).tasks[0].status == assigned.status

    await settle()
    board = case.store.get(SESSION, case.board.team_id)
    task, unsent_task = board.tasks
    assert task.status == "cancelled" and task.assigned_job_id == wakeup.job_id
    assert task.assigned_turn_id == original_job.cursor.admission.turn_id
    assert unsent_task.status == "cancelled" and unsent_task.assigned_job_id is None
    assert case.control.get_collaboration_fanout(revision).state == "cancelled"
    assert dispatcher.submitted(SESSION, child, idempotency_key=f"team-assignment:{unsent.task_id}") is None
    if missing_receipt:
        recovered_receipt = case.saver.runtime_wakeup_dispatch_receipt(wakeup)
        assert recovered_receipt is not None
        receipt = MessageRunAccepted.model_validate_json(recovered_receipt)
        assert (receipt.job_id, receipt.turn_id, receipt.status) == (wakeup.job_id, task.assigned_turn_id, "cancelled")
    assert not case.control.list_collaboration_fanouts(pending_only=True)
    await settle()
    assert case.store.get(SESSION, case.board.team_id).version == board.version
    restored = case.saver.composer_queue_receipt(SESSION, child, operation_id)
    assert restored is not None and restored.disposition == "queued"
    assert (restored.message_id, restored.received_commit_id) == (user_input.message_id, user_input.received_commit_id)


@pytest.mark.asyncio
async def test_cancel_registered_assignment_withdraws_original_wakeup_on_recovery(team_case, monkeypatch):
    case = team_case
    child = await create_member(case, "cancel-before-dispatch")
    case.fanout._dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions,
        job_service=RejectDispatcher())
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=None, controls=None)

    # 先保留待派发工作，让取消入口在投递失败窗口内取得原回执。
    monkeypatch.setattr(case.fanout._changed, "wait", asyncio.Event().wait)
    await case.fanout.start()
    _, task, revision = await service._boards.assign_task(
        requester_session_id=SESSION, requester_thread_id=case.main, team_id=case.board.team_id,
        assignee_thread_id=child, title="待恢复派发", description="这项工作在派发前撤销",
        phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True, plan_reference=None,
    )
    await service._boards.set_task_dispatch_failure(session_id=SESSION, team_id=case.board.team_id,
        task_id=task.task_id, actor_thread_id=case.main, error="派发尚待恢复")

    def blocked_delivery(*args, **kwargs):
        raise OSError(errno.EIO, "来源接收方写入不可用")

    with monkeypatch.context() as unavailable:
        unavailable.setattr(SessionControlStore, "finish_collaboration_delivery", blocked_delivery)
        cancelled = await service.control_task(
            session_id=SESSION, thread_id=case.main, team_id=case.board.team_id, task_id=task.task_id,
            action="cancel", expected_execution_id=None,
        )
    assert cancelled.status == "cancelled" and cancelled.assigned_turn_id is None
    departed = await service.change_membership(session_id=SESSION, team_id=case.board.team_id, child_thread_id=child, join=False)
    assert all(member.thread_id != child for member in departed.members)
    assert await case.fanout.dispatch(SESSION, revision) is None
    assert case.control.get_collaboration_fanout(revision).state == "cancelled"
    assert case.fanout._dispatcher.submitted(SESSION, child,
        idempotency_key=f"team-assignment:{task.task_id}") is None


@pytest.mark.asyncio
async def test_cancelling_queued_team_continuation_releases_original_pause(team_case, monkeypatch):
    case = team_case
    child = await create_member(case, "cancel-continuation")
    messages = MessageService(main_thread_resolver=case.sessions.path_resolver.main_thread_id,
                              checkpointer=case.saver, workspace_root=case.workspace)
    queue = ExecutionQueueService(sessions_dir=case.root, owner=case.saver, input_reader=messages.accepted_job_message)
    started = asyncio.Queue()

    async def run(job):
        job.progress_reporter("agent_loop_ready")
        started.put_nowait(job.job_id)
        await asyncio.Future()

    def build_jobs():
        return JobService(job_event_bus=JobEventBus(), job_executor=SimpleNamespace(run=run), input_owner=messages,
            execution_queue_service=queue, terminal_status_writer=case.saver,
            session_lifecycle_guard=case.sessions.path_resolver.resolve_session_node_for_runtime)

    jobs = build_jobs()
    dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions, job_service=jobs)
    case.fanout._dispatcher = dispatcher
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=jobs, controls=None)
    case.fanout.bind_wakeup_finalizer(service.finalize_wakeup)

    await case.fanout.start()
    # 先保留纯队列暂停，给原派发取得持久回执，再模拟运行后失联的暂停执行。
    await jobs.control_thread_advancement(SESSION, child, action="pause", expected_execution_id=None)
    assigned = await service.assign_task(requester_session_id=SESSION, requester_thread_id=case.main,
        team_id=case.board.team_id, assignee_thread_id=child, title="继续后可取消", description="精确结算恢复任务",
        phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True)
    turn_id = assigned.task.assigned_turn_id
    original_record = case.saver.execution_queue_record(SESSION, child, assigned.dispatched_job_id)
    original = original_record.cursor.admission
    # 原任务已领取并进入历史，模拟失联时只留下持久事实。
    initial_pause = await queue.pause_state(SESSION, child)
    await queue.resume(SESSION, child, pause_id=initial_pause.pause_id)
    claim = await queue.claim(original_record)
    assert claim is not None
    await claim.start()
    await claim.close()
    pause = case.saver.pause_execution_queue(SESSION, child, execution_id=original.execution_id)
    lost = case.saver.mark_execution_lost(SESSION, thread_id=child, turn_id=turn_id, execution_id=original.execution_id)
    assert lost["outcome"] == "execution_lost"
    jobs = build_jobs()
    jobs.restore_paused_threads((pause,))
    dispatcher = RuntimeSourceDispatcher(saver=case.saver, session_service=case.sessions, job_service=jobs)
    case.fanout._dispatcher = dispatcher
    service = TeamCoordinationService(store=case.store, session_service=case.sessions, fanout=case.fanout,
        thread_creation_factory=case.factory,
        saver=case.saver, jobs=jobs, controls=None)
    case.fanout.bind_wakeup_finalizer(service.finalize_wakeup)
    # 另一条运行时通知此时进入派发；它和继续操作需要按同一顺序取得 Thread 与 Session 锁。
    admission_entered = asyncio.Event()
    admission = jobs.thread_input_admission

    def observe_admission(session_id, thread_id, **kwargs):
        admission_entered.set()
        return admission(session_id, thread_id, **kwargs)

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks, admission(SESSION, child):
        # submit 在登记 wakeup 前就申请 Thread 准入，不能持锁等待后面的 dispatch。
        monkeypatch.setattr(jobs, "thread_input_admission", observe_admission)
        following = tasks.create_task(dispatcher.submit(SESSION, child,
            internal_message_factory.build(kind="checkpoint_reminder", control="同 Thread 的另一条运行时通知"),
            source_id="other-notice", idempotency_key="other-notice", task_trigger="follow_up"))
        await admission_entered.wait()
        assert not following.done()
        # 只提交继续准入，复现进程退出时尚未打开暂停门的持久状态。
        resumed_job_id = await dispatcher.resume_execution(await queue.pause_state(SESSION, child))
    resumed = case.saver.execution_queue_record(SESSION, child, resumed_job_id)
    assert resumed.phase == "queued" and (await queue.pause_state(SESSION, child)).pause_id == pause.pause_id
    board, = await service.list_summaries(requester_session_id=SESSION, requester_thread_id=case.main)
    task, = board.tasks
    assert (task.execution_id, task.execution_state) == (resumed.cursor.admission.execution_id, "paused")
    assert task.pause_id == pause.pause_id
    activity = await service.board_activity(
        requester_session_id=SESSION, requester_thread_id=case.main, team_id=case.board.team_id,
    )
    visible, = activity["tasks"]
    assert (visible["execution_id"], visible["pause_id"]) == (task.execution_id, pause.pause_id)
    with pytest.raises(ClientStateConflictError, match="团队任务暂停已变化"):
        await service.control_task(
            session_id=SESSION, thread_id=case.main, team_id=case.board.team_id,
            task_id=task.task_id, action="resume", expected_execution_id=task.execution_id,
            expected_pause_id=initial_pause.pause_id,
        )
    assert (await queue.pause_state(SESSION, child)).pause_id == pause.pause_id

    try:
        result = await service.control_task(session_id=SESSION, thread_id=case.main, team_id=case.board.team_id,
            task_id=assigned.task.task_id, action="cancel", expected_execution_id=resumed.cursor.admission.execution_id)
        assert result.status == "cancelled"
        assert case.saver.execution_queue_record(SESSION, child, resumed_job_id).outcome == "cancelled"
        assert await queue.pause_state(SESSION, child) is None
        assert await asyncio.wait_for(started.get(), 5) == following.result().job_id
        next_execution = case.saver.execution_admission_for_job(SESSION, thread_id=child, job_id=following.result().job_id)
        with (session_thread_owner_scope(MutationIntentOwner(SESSION, child), langgraph_thread_id=child),
              execution_admission_scope(next_execution, langgraph_thread_id=child)):
            plan = case.saver.compose_committed_context_plan(SESSION, child, plan_id="after-cancelled-continuation",
                tool_set=ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()))
        selected = {ref.ref_id for ref in plan.refs}
        assert f"item-{original_record.input.message_id}" in selected
        resume_hint = f"item-resume-{runtime_source_operation_digest(SESSION, child, pause.pause_id)}"
        assert resume_hint not in selected
    finally:
        await jobs.stop_session_jobs(SESSION, thread_id=child, delete_records=False)
        await jobs.drain_finalizations()


@pytest.mark.asyncio
async def test_recipient_native_failure_retains_pending_identity_and_recovers_only_failed_recipient(
    team_case, native_team_failure, monkeypatch, caplog,
):
    case = team_case
    child = await create_member(case, "native-failure")
    await case.fanout.reconcile(SESSION)
    revision = await commit_board(case, name="固定失败与恢复身份")
    original = case.control.get_collaboration_fanout(revision)
    receive = SessionControlStore.finish_collaboration_delivery
    calls = Counter()

    def fail_one(control, revision, thread_id, **kwargs):
        calls[thread_id] += 1
        if thread_id == child:
            raise native_team_failure
        receive(control, revision, thread_id, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(SessionControlStore, "finish_collaboration_delivery", fail_one)
        with pytest.raises(ExceptionGroup) as caught:
            await case.fanout.reconcile(SESSION)
    assert caught.value.exceptions == (native_team_failure,)
    failed = case.control.get_collaboration_fanout(revision)
    recipient = next(item for item in failed.recipients if item.thread_id == child)
    assert recipient.state == "pending"
    assert native_team_failure.filename not in recipient.error
    assert all(value in recipient.error for value in (
        SESSION, child, f"ledger_revision={revision}", "stage=recipient_delivery", "PermissionError", "errno=13",
    ))
    with closing(SessionControlStore(case.control.database_path, read_only=True)) as cold:
        assert cold.get_collaboration_fanout(revision) == failed
        assert "private" not in "\n".join(cold.connection.iterdump())
    assert any(record.exc_info and record.exc_info[1] is native_team_failure for record in caplog.records)
    assert next(item for item in failed.recipients if item.thread_id == case.main).state == "delivered"
    assert {thread for thread in (case.main, child) if revision in delivered_revisions(case, thread)} == {case.main}

    def retry(control, revision, thread_id, **kwargs):
        calls[thread_id] += 1
        receive(control, revision, thread_id, **kwargs)

    with monkeypatch.context() as retrying:
        retrying.setattr(SessionControlStore, "finish_collaboration_delivery", retry)
        await case.fanout.reconcile(SESSION)
    finished = case.control.get_collaboration_fanout(revision)
    assert (finished.lease_id, finished.payload_json, finished.event_hash) == (original.lease_id, original.payload_json, original.event_hash)
    assert finished.state == "completed" and all(item.state == "delivered" and item.error is None for item in finished.recipients)
    assert calls == Counter({child: 2, case.main: 1})
    assert all(delivered_revisions(case, thread).count(revision) == 1 for thread in (case.main, child))



@pytest.mark.asyncio
async def test_deleted_other_recipient_does_not_redirect_original_wakeup(team_case):
    case = team_case
    child = await create_member(case, "terminal-recipient")
    await case.fanout.reconcile(SESSION)
    message = internal_message_factory.build(kind="team_task_update", control="原协调者通知",
        sections=(PromptSection("control_context", {"team_id": case.board.team_id}), PromptSection("team_task_update", {"status": "completed"})),
        metadata={"source": "team_task_update"})
    wakeup = {"target_thread_id": case.main, "source_id": "task-update", "idempotency_key": "task-update",
              "content": message.content, "metadata": dict(message.metadata)}
    revision = await commit_board(case, name="一recipient终结", wakeup=wakeup)
    case.control.connection.execute("DELETE FROM thread_catalog WHERE thread_id=?", (child,))
    await case.fanout.reconcile(SESSION)
    record = case.control.get_collaboration_fanout(revision)
    assert next(item for item in record.recipients if item.thread_id == child).state == "recipient_deleted"
    assert next(item for item in record.recipients if item.thread_id == case.main).state == "delivered"
    assert record.state == "pending" and json.loads(record.wakeup_json)["target_thread_id"] == case.main
