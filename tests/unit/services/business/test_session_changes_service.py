from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event

import pytest

from app.abstractions.session_changes import ObservedFileEdit
from app.core.exceptions import ForbiddenError
from app.core.path_utils import (
    get_session_changes_dir,
    get_session_creation_service,
    get_session_path_resolver,
    get_sessions_dir,
    initialize_directories,
    workspace_context,
)
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_changes.service import SessionChangesService
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.session_changes_store import SessionChangesStore
from app.services.infrastructure.session_trace.store import TraceEventStore
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_test_workspace


def _uri(workspace_id: str, path: str) -> str:
    return resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files",
                                tail_segments=("root", *Path(path).parts))


@pytest.fixture
def session_changes_workspace(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[str, Path]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace_root = prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    workspace_id = load_or_create_workspace_id(workspace_root)
    with workspace_context(workspace_id, workspace_root):
        initialize_directories(workspace_id, workspace_root)
    local_config_path = workspace_root / ".boxteam" / "workspace.jsonc"
    local_config_path.write_text(
        json.dumps(
            {
                "config_version": 6,
                "extends": "builtin:workspace",
                "settings": {"workspace": {
                    "llm": {"providers": {"test-local": {
                        "config_ref": "#/profiles/test-local",
                        "models": {"default": {"model": "offline-test-model", "config_ref": "context:provider/test-local"}},
                    }}, "model_plans": {"default": {
                        "primary": {"provider_id": "test-local", "model_id": "default"}, "fallbacks": [],
                    }}},
                }},
                "profiles": {"test-local": {"extends": "context:workspace", "settings": {"model_options": {
                    "endpoint": "http://127.0.0.1:9/v1", "api_key": "", "custom_llm_provider": "openai",
                    "api_mode": {"protocol": "chat_completions", "model_info": {
                        "supports_function_calling": True, "supports_reasoning": True,
                    }, "supports_reasoning": {"reasoning_content": True}},
                }}}},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with workspace_context(workspace_id, workspace_root):
        yield workspace_id, workspace_root


@pytest.fixture
def workspace_id(session_changes_workspace: tuple[str, Path]) -> str:
    return session_changes_workspace[0]


@pytest.fixture
def workspace_root(session_changes_workspace: tuple[str, Path]) -> Path:
    return session_changes_workspace[1]


@pytest.fixture
def session_service(session_changes_workspace: tuple[str, Path]) -> SessionService:
    workspace_id, workspace_root = session_changes_workspace
    return SessionService(
        config_service=ConfigService(workspace_root=workspace_root),
        trace_event_store=TraceEventStore(sessions_dir=get_sessions_dir()),
        workspace_id=workspace_id,
        path_resolver=get_session_path_resolver(get_sessions_dir()),
        creation_service=get_session_creation_service(get_sessions_dir()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("operation", ["list", "review"])
async def test_changes_read_keeps_loop_responsive_and_settles_before_review(
    workspace_root: Path, workspace_id: str, session_service: SessionService,
    monkeypatch: pytest.MonkeyPatch, cancel: bool, operation: str,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="changes concurrency"))
    store = SessionChangesStore(workspace_root=workspace_root)
    service = SessionChangesService(session_service=session_service, store=store)
    entered, release = Event(), Event()
    method = "read_records" if operation == "list" else "read_reviewed_map"
    read = getattr(store, method)

    def blocked_read(session_id: str):
        entered.set()
        assert release.wait(3), "读取期间事件循环未能释放 worker"
        return read(session_id)

    monkeypatch.setattr(store, method, blocked_read)
    reader = asyncio.create_task(
        service.list_changesets(session.session_id) if operation == "list" else service.set_file_reviewed(
            session_id=session.session_id, file_path=_uri(workspace_id, "hello.txt"), reviewed=True,
        )
    )
    review = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if cancel:
            reader.cancel()
        review = asyncio.create_task(service.set_file_reviewed(
            session_id=session.session_id, file_path=_uri(workspace_id, "next.txt"), reviewed=True,
        ))
        await asyncio.sleep(0.02)
        assert not reader.done()
        assert not review.done()
    finally:
        release.set()
        outcomes = await asyncio.gather(reader, *([review] if review else []), return_exceptions=True)
    if cancel:
        assert isinstance(outcomes[0], asyncio.CancelledError)
    elif operation == "list":
        assert outcomes[0].items[0].summary.files == 0
    else:
        assert outcomes[0].reviewed is True
    assert review is not None and review.result().reviewed is True
    expected = {_uri(workspace_id, "next.txt"): True}
    if operation == "review":
        expected[_uri(workspace_id, "hello.txt")] = True
    assert store.read_reviewed_map(session.session_id) == expected


@pytest.mark.asyncio
async def test_records_readable_changesets_for_file_tools(
    workspace_root: Path,
    workspace_id: str,
    session_service: SessionService,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="changes"))
    service = SessionChangesService(
        session_service=session_service,
        store=SessionChangesStore(workspace_root=workspace_root),
    )
    target = workspace_root / "src" / "hello.txt"
    target.parent.mkdir(parents=True)

    edit = ObservedFileEdit(_uri(workspace_id, "src/hello.txt"), False, "", True, "hello\nworld\n")
    target.write_text("hello\nworld\n", encoding="utf-8")
    record = await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_1",
        tool_call_id="call_1",
        execution_id="run_1",
        tool_name="write_file",
        edit=edit,
    )

    assert record is not None
    assert record.file_path == _uri(workspace_id, "src/hello.txt")
    assert record.kind == "create"

    changes_dir = get_session_changes_dir(session.session_id)
    index_file = changes_dir / "index.jsonl"
    assert index_file.exists()
    original_index = index_file.read_bytes()
    index_record = json.loads(original_index)
    assert index_record["file_path"] == _uri(workspace_id, "src/hello.txt")
    assert (changes_dir / "edits" / record.edit_id / "diff.patch").exists()
    metadata = json.loads((changes_dir / "edits" / record.edit_id / "metadata.json").read_text())
    assert metadata == index_record == asdict(record)
    assert not {"before_file", "after_file", "diff_file"} & metadata.keys()

    list_result = await service.list_changesets(session.session_id)
    assert [item.changeset_id for item in list_result.items] == ["all", "turn:job_1"]
    assert list_result.items[0].summary.files == 1

    detail = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="all",
    )
    assert detail.summary.files == 1
    assert detail.summary.additions == 2
    assert detail.summary.deletions == 0
    assert len(detail.files) == 1
    file_change = detail.files[0]
    assert file_change.file_path == _uri(workspace_id, "src/hello.txt")
    assert "+hello" in file_change.diff_text
    assert file_change.after_preview == "hello\nworld\n"
    assert not {"before_file", "after_file", "diff_file"} & file_change.model_dump().keys()
    reopened = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    restored = await reopened.get_changeset(session_id=session.session_id, changeset_id="all")
    assert restored.model_dump(exclude={"generated_at"}) == detail.model_dump(exclude={"generated_at"})
    assert index_file.read_bytes() == original_index
    assert not (changes_dir / "changesets").exists()


@pytest.mark.asyncio
async def test_marks_file_changes_reviewed(
    workspace_root: Path,
    workspace_id: str,
    session_service: SessionService,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="review"))
    service = SessionChangesService(
        session_service=session_service,
        store=SessionChangesStore(workspace_root=workspace_root),
    )
    target = workspace_root / "notes.md"
    target.write_text("before\n", encoding="utf-8")
    edit = ObservedFileEdit(_uri(workspace_id, "notes.md"), True, "before\n", True, "after\n")
    target.write_text("after\n", encoding="utf-8")
    await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_2",
        tool_call_id="call_2",
        execution_id="run_2",
        tool_name="edit_file",
        edit=edit,
    )

    result = await service.set_file_reviewed(
        session_id=session.session_id,
        file_path=_uri(workspace_id, "notes.md"),
        reviewed=True,
    )

    assert result.reviewed is True
    detail = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="turn:job_2",
    )
    assert detail.files[0].reviewed is True

    await service.set_file_reviewed(
        session_id=session.session_id,
        file_path=_uri(workspace_id, "notes.md"),
        reviewed=False,
    )
    refreshed = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="all",
    )
    assert refreshed.files[0].reviewed is False


@pytest.mark.asyncio
async def test_aggregates_multiple_file_edit_tool_calls_across_turns(
    workspace_root: Path,
    workspace_id: str,
    session_service: SessionService,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="multi edit"))
    service = SessionChangesService(
        session_service=session_service,
        store=SessionChangesStore(workspace_root=workspace_root),
    )
    first_file = workspace_root / "src" / "first.txt"
    second_file = workspace_root / "src" / "second.txt"
    first_file.parent.mkdir(parents=True)

    second_create = ObservedFileEdit(_uri(workspace_id, "src/second.txt"), False, "", True, "second\n")
    second_file.write_text("second\n", encoding="utf-8")
    await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_1",
        tool_call_id="call_write_second",
        execution_id="run_write_second",
        tool_name="write_file",
        edit=second_create,
    )

    first_create = ObservedFileEdit(_uri(workspace_id, "src/first.txt"), False, "", True, "one\n")
    first_file.write_text("one\n", encoding="utf-8")
    await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_1",
        tool_call_id="call_write_first",
        execution_id="run_write_first",
        tool_name="write_file",
        edit=first_create,
    )

    first_edit = ObservedFileEdit(_uri(workspace_id, "src/first.txt"), True, "one\n", True, "one\ntwo\n")
    first_file.write_text("one\ntwo\n", encoding="utf-8")
    await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_1",
        tool_call_id="call_edit_first",
        execution_id="run_edit_first",
        tool_name="edit_file",
        edit=first_edit,
    )

    second_turn_edit = ObservedFileEdit(_uri(workspace_id, "src/first.txt"), True, "one\ntwo\n", True, "one\ntwo\nthree\n")
    first_file.write_text("one\ntwo\nthree\n", encoding="utf-8")
    await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_2",
        tool_call_id="call_edit_first_again",
        execution_id="run_edit_first_again",
        tool_name="edit_file",
        edit=second_turn_edit,
    )

    changesets = await service.list_changesets(session.session_id)

    assert [item.changeset_id for item in changesets.items] == [
        "all",
        "turn:job_2",
        "turn:job_1",
    ]
    assert [(item.summary.files, item.summary.additions, item.summary.deletions)
            for item in changesets.items] == [(2, 4, 0), (1, 1, 0), (2, 3, 0)]

    all_changes = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="all",
    )
    assert all_changes.summary.files == 2
    assert all_changes.summary.additions == 4
    assert all_changes.summary.deletions == 0
    assert [file.file_path for file in all_changes.files] == [
        _uri(workspace_id, "src/first.txt"),
        _uri(workspace_id, "src/second.txt"),
    ]
    first_change = all_changes.files[0]
    assert first_change.tool_call_ids == [
        "call_write_first",
        "call_edit_first",
        "call_edit_first_again",
    ]
    assert first_change.execution_ids == [
        "run_write_first",
        "run_edit_first",
        "run_edit_first_again",
    ]
    assert first_change.turn_ids == ["job_1", "job_2"]
    assert "+three" in first_change.diff_text

    first_turn = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="turn:job_1",
    )
    assert first_turn.summary.files == 2
    assert first_turn.summary.additions == 3
    assert [file.file_path for file in first_turn.files] == [
        _uri(workspace_id, "src/first.txt"),
        _uri(workspace_id, "src/second.txt"),
    ]

    second_turn = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="turn:job_2",
    )
    assert second_turn.summary.files == 1
    assert second_turn.summary.additions == 1
    assert second_turn.summary.deletions == 0
    assert second_turn.files[0].file_path == _uri(workspace_id, "src/first.txt")
    assert "+three" in second_turn.files[0].diff_text

    # 后续删除抵消此前创建；All 摘要不能累加各次编辑的行数。
    await service.record_tool_file_edit(
        session_id=session.session_id, turn_id="job_3", tool_call_id="call_delete",
        execution_id="run_delete", tool_name="delete_file",
        edit=ObservedFileEdit(_uri(workspace_id, "src/first.txt"), True,
                                "one\ntwo\nthree\n", False, ""),
    )
    changesets = await service.list_changesets(session.session_id)
    assert [(item.summary.files, item.summary.additions, item.summary.deletions)
            for item in changesets.items] == [(1, 1, 0), (1, 0, 3), (1, 1, 0), (2, 3, 0)]
    all_changes = await service.get_changeset(session_id=session.session_id, changeset_id="all")
    assert all_changes.summary == changesets.items[0].summary
    assert [file.file_path for file in all_changes.files] == [_uri(workspace_id, "src/second.txt")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("before_content", "after_content", "expected"), [
    ("", "++added\n--removed\n", (1, 2, 0)),
    ("before\r\n", "after\r\n", (1, 1, 1)),
    ("same\r\n", "same\n", (0, 0, 0)),
])
async def test_counts_changed_lines_and_preserves_normalized_newlines(
    workspace_root: Path,
    workspace_id: str,
    session_service: SessionService,
    before_content: str,
    after_content: str,
    expected: tuple[int, int, int],
) -> None:
    """正文以 ++/-- 开头时仍是变更行，不能被当成 diff 文件头丢弃。"""
    session = await session_service.create(SessionCreateRequest(title="prefix lines"))
    service = SessionChangesService(
        session_service=session_service,
        store=SessionChangesStore(workspace_root=workspace_root),
    )
    target = workspace_root / "src" / "counter.txt"
    target.parent.mkdir(parents=True)

    edit = ObservedFileEdit(_uri(workspace_id, "src/counter.txt"), bool(before_content), before_content, True, after_content)
    target.write_text(after_content, encoding="utf-8")
    record = await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id="job_prefix",
        tool_call_id="call_prefix",
        execution_id="run_prefix",
        tool_name="write_file",
        edit=edit,
    )

    assert record is not None
    changesets = await service.list_changesets(session.session_id)
    detail = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="all",
    )
    assert (detail.summary.files, detail.summary.additions, detail.summary.deletions) == expected
    assert all(item.summary == detail.summary for item in changesets.items)

@pytest.mark.asyncio
async def test_internal_file_edits_stay_in_all_changes_and_have_no_turn_changeset(
    workspace_root: Path,
    workspace_id: str,
    session_service: SessionService,
) -> None:
    session = await session_service.create(SessionCreateRequest(title="internal edit"))
    service = SessionChangesService(
        session_service=session_service,
        store=SessionChangesStore(workspace_root=workspace_root),
    )
    target = workspace_root / "internal.txt"
    edit = ObservedFileEdit(_uri(workspace_id, "internal.txt"), False, "", True, "internal output\n")
    target.write_text("internal output\n", encoding="utf-8")

    record = await service.record_tool_file_edit(
        session_id=session.session_id,
        turn_id=None,
        tool_call_id="call_internal",
        execution_id="execution_internal",
        tool_name="write_file",
        edit=edit,
    )

    assert record is not None
    assert record.turn_id is None
    changesets = await service.list_changesets(session.session_id)
    assert [item.changeset_id for item in changesets.items] == ["all"]
    all_changes = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="all",
    )
    assert all_changes.summary.files == 1
    assert all_changes.files[0].turn_ids == []
    assert all_changes.files[0].execution_ids == ["execution_internal"]
    turn_changes = await service.get_changeset(
        session_id=session.session_id,
        changeset_id="turn:execution_internal",
    )
    assert turn_changes.summary.files == 0


@pytest.mark.asyncio
async def test_remote_observation_is_recorded_without_reading_source_decoy(workspace_root, session_service):
    session = await session_service.create(SessionCreateRequest(title="固定目标变更"))
    service = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    decoy = workspace_root / "same.txt"
    decoy.write_text("SOURCE DECOY\n", encoding="utf-8")
    remote_uri = resource_display_uri(scope="workspace", scope_id="0191f2ab-1234-7abc-8def-0123456789ab",
        kind="files", tail_segments=("root", "same.txt"), gateway_authority="gateway_0123456789abcdef0123456789abcdef")
    record = await service.record_tool_file_edit(session_id=session.session_id, turn_id="turn_remote", tool_call_id="call_remote",
        execution_id="run_remote", tool_name="edit_file",
        edit=ObservedFileEdit(remote_uri, True, "TARGET BEFORE\n", True, "TARGET AFTER\n"))
    assert record is not None and record.file_path == remote_uri
    changed, = (await service.get_changeset(session_id=session.session_id, changeset_id="all")).files
    assert changed.file_path == remote_uri
    assert "-TARGET BEFORE" in changed.diff_text and "+TARGET AFTER" in changed.diff_text
    assert "SOURCE DECOY" not in changed.diff_text
    assert decoy.read_text() == "SOURCE DECOY\n"
    reviewed = await service.set_file_reviewed(session_id=session.session_id, file_path=remote_uri, reviewed=True)
    assert reviewed.file_path == remote_uri and reviewed.reviewed
    with pytest.raises(ValueError):
        await service.set_file_reviewed(session_id=session.session_id, file_path="/same.txt", reviewed=True)
    reopened = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    changed, = (await reopened.get_changeset(session_id=session.session_id, changeset_id="all")).files
    assert changed.file_path == remote_uri and changed.reviewed
    assert changed.before_preview == "TARGET BEFORE\n" and changed.after_preview == "TARGET AFTER\n"
    assert decoy.read_text() == "SOURCE DECOY\n"


@pytest.fixture
async def recorded_file_change(workspace_root, workspace_id, session_service):
    session = await session_service.create(SessionCreateRequest(title="冷读变更"))
    service = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    record = await service.record_tool_file_edit(session_id=session.session_id, turn_id="turn_cold",
        tool_call_id="call_cold", execution_id="execution_cold", tool_name="edit_file",
        edit=ObservedFileEdit(_uri(workspace_id, "src/cold.txt"), True, "before\n", True, "after\n"))
    assert record is not None
    return session, record, get_session_changes_dir(session.session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["/private/file.txt", r"C:\private\file.txt", "src/file.txt", "",
    "boxteam://workspace/target/resources/files/root/../file.txt",
    "boxteam://workspace/target/resources/config/workspace", "boxteam://workspace/target/resources/files/root"])
async def test_invalid_stored_change_reference_fails_cold_read_and_write_without_side_effects(
    workspace_root, session_service, recorded_file_change, reference,
):
    session, record, changes = recorded_file_change
    index = changes / "index.jsonl"
    invalid = {**asdict(record), "file_path": reference}
    index.write_text(json.dumps(invalid) + "\n")
    originals = {path: path.read_bytes() for path in changes.rglob("*") if path.is_file()}
    store = SessionChangesStore(workspace_root=workspace_root)
    reopened = SessionChangesService(session_service=session_service, store=store)
    for operation in (reopened.list_changesets(session.session_id),
                      reopened.get_changeset(session_id=session.session_id, changeset_id="all")):
        with pytest.raises(ValueError, match="文件变更") as failure:
            await operation
        if reference:
            assert reference not in str(failure.value)
    with pytest.raises(ValueError, match="文件变更"):
        store.save_edit(record=replace(record, file_path=reference), before_content="before\n",
                        after_content="after\n", diff_text="invalid")
    assert {path: path.read_bytes() for path in changes.rglob("*") if path.is_file()} == originals


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", [
    {"/private/file.txt": True}, {r"C:\private\file.txt": True}, {"src/file.txt": True},
    {"boxteam://workspace/target/resources/files/root/file.txt": "true"},
    {"boxteam://workspace/target/resources/files/root/file.txt": 1},
    {"boxteam://workspace/target/resources/files/root/%e4%b8%ad.txt": True,
     "boxteam://workspace/target/resources/files/root/%E4%B8%AD.txt": False},
])
async def test_invalid_reviewed_reference_fails_read_and_update_without_rewriting(
    workspace_root, session_service, recorded_file_change, reviewed,
):
    session, record, changes = recorded_file_change
    path = changes / "reviewed.json"
    original = json.dumps(reviewed).encode()
    path.write_bytes(original)
    store = SessionChangesStore(workspace_root=workspace_root)
    reopened = SessionChangesService(session_service=session_service, store=store)
    with pytest.raises((ValueError, TypeError)):
        await reopened.get_changeset(session_id=session.session_id, changeset_id="all")
    with pytest.raises((ValueError, TypeError)):
        await reopened.set_file_reviewed(session_id=session.session_id, file_path=record.file_path, reviewed=True)
    with pytest.raises((ValueError, TypeError)):
        store.save_reviewed_map(session.session_id, reviewed)
    assert path.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("obsolete_field", ["before_file", "after_file", "diff_file"])
async def test_legacy_snapshot_locations_are_not_accepted_as_cold_read_targets(
    workspace_root, session_service, recorded_file_change, obsolete_field,
):
    session, record, changes = recorded_file_change
    index = changes / "index.jsonl"
    original = json.dumps({**asdict(record), obsolete_field: "/private/decoy.txt"}).encode() + b"\n"
    index.write_bytes(original)
    reopened = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    with pytest.raises(TypeError, match=obsolete_field):
        await reopened.list_changesets(session.session_id)
    assert index.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [
    "boxteam://workspace/absent-target/resources/files/root/%e4%b8%ad.txt",
    "boxteam://gateway_0123456789abcdef0123456789abcdef/gateway/gateway_01900000000070008000000000000001/resources/files/01900000000070008000000000000001/%e4%b8%ad.txt",
    "boxteam://workspace/target/resources/attachments/att_0123456789abcdef0123456789abcdef/derived/%e4%b8%ad.txt",
])
async def test_dangling_workspace_and_gateway_change_uris_preserve_content_after_cold_read(
    workspace_root, session_service, reference,
):
    session = await session_service.create(SessionCreateRequest(title="悬空引用"))
    service = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    record = await service.record_tool_file_edit(session_id=session.session_id, turn_id=None,
        tool_call_id="call_dangling", execution_id="execution_dangling", tool_name="edit_file",
        edit=ObservedFileEdit(reference, True, "before /etc/hosts\n", False, ""))
    assert record is not None and record.kind == "delete"
    await service.set_file_reviewed(session_id=session.session_id, file_path=reference, reviewed=True)
    index = get_session_changes_dir(session.session_id) / "index.jsonl"
    original = index.read_bytes()
    reopened = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    changed, = (await reopened.get_changeset(session_id=session.session_id, changeset_id="all")).files
    assert changed.file_path == record.file_path == reference.replace("%e4%b8%ad", "%E4%B8%AD")
    assert changed.reviewed and changed.kind == "delete"
    assert changed.before_preview == "before /etc/hosts\n" and changed.after_preview is None
    assert "-before /etc/hosts" in changed.diff_text
    assert index.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["edit_directory", "before_snapshot", "diff_snapshot"])
async def test_derived_snapshot_lookup_keeps_containment(workspace_root, session_service, recorded_file_change, alias):
    session, record, changes = recorded_file_change
    edit = changes / "edits" / record.edit_id
    if alias == "edit_directory":
        for path in edit.iterdir():
            path.unlink()
        edit.rmdir()
        external = workspace_root / "external-snapshots"
        external.mkdir()
        (external / "before.txt").write_text("SOURCE DECOY\n")
        (external / "after.txt").write_text("SOURCE DECOY AFTER\n")
        edit.symlink_to(external, target_is_directory=True)
    else:
        external = workspace_root / "external-snapshot.txt"
        external.write_text("SOURCE DECOY\n")
        snapshot = edit / ("diff.patch" if alias == "diff_snapshot" else "before.txt")
        snapshot.unlink()
        snapshot.symlink_to(external)
    reopened = SessionChangesService(session_service=session_service, store=SessionChangesStore(workspace_root=workspace_root))
    with pytest.raises(ForbiddenError):
        await reopened.get_changeset(session_id=session.session_id, changeset_id="all")
