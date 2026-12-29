from __future__ import annotations

import asyncio
import base64
import errno
import json
import os
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.failures import mark_public_failure, public_failure_message
from app.core.filesystem import native_io_path
from app.core.resource_uri import resource_display_uri
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationOperation,
    ResourceNavigationReadRule,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
    ResourceNavigationSearchOptions,
)
from app.services.infrastructure.resource_platform import navigation_contract
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
)
from app.services.infrastructure.resource_platform.sources import resource_navigation
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.resource_ripgrep import (
    Ripgrep,
    SearchStopped,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files import paths as paths_module
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths

WORKSPACE_ID = "019d1b4a-1111-7000-8000-000000000001"
GATEWAY_ID = "gateway_navigation_test"


@pytest.mark.parametrize("field", ["node", "entries", "matches"])
@pytest.mark.parametrize("value", [
    "", "/private/host-root/secret", r"C:\private\host-root\secret", r"\\host\share\secret",
    "file:///private/host-root/secret",
    "backyard://workspace/root/resources/files/root/%2Fprivate%2Fhost-root",
    "backyard://workspace/root/resources/files/root/secret?revision=1",
])
def test_navigation_response_rejects_native_or_malformed_references(field, value):
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files", tail_segments=("root", "missing.txt"))
    node = {"uri": uri, "resource_shape": "file", "operations": ["read"]}
    payload = {"node": node.copy(), "entries": [node.copy()], "matches": [
        {"uri": uri, "line": 1, "column": 1, "text": "/private/user-content", "snippet_start_column": 1}]}
    (payload[field] if field == "node" else payload[field][0])["uri"] = value
    with pytest.raises(ValidationError) as failure:
        ResourceNavigationResultDTO.model_validate(payload)
    assert failure.value.errors(include_input=False)[0]["loc"] == (("node", "uri") if field == "node" else (field, 0, "uri"))
    assert "资源 URI" in str(failure.value)
    if value:
        assert value not in str(failure.value)


def test_navigation_response_accepts_dangling_uri_without_rewriting_body():
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files", tail_segments=("root", "missing.txt"))
    text = "/private/user-content\nC:\\private\\user-content"
    response = ResourceNavigationResultDTO.model_validate({
        "node": {"uri": uri, "resource_shape": "file", "operations": ["read"]}, "content": text})
    assert response.model_dump()["node"]["uri"] == uri
    assert response.model_dump()["content"] == text


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("collection,artifact_id", [
    ("attachments", "att_" + "a" * 32), ("tool-results", "tool_" + "a" * 24 + ".txt"),
])
async def test_missing_artifact_uses_not_found_reason_without_native_locator(navigation_case, synchronous, collection, artifact_id):
    owner, workspace, _ = navigation_case
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="session",
        tail_segments=("ses_019c3567da377a6f855e1bddac8f1f76", collection, artifact_id))
    calls = []

    def missing_reader(address, max_bytes):
        calls.append((address, max_bytes))
        raise FileNotFoundError(2, "missing original", str(workspace / ".bkyd/private-artifact"))

    request = ResourceNavigationRequest(uri=uri, operation="read")
    with pytest.raises(ResourceUriResolveError) as failure:
        if synchronous:
            owner.navigate_sync(request, local_gateway_id=GATEWAY_ID, artifact_reader=missing_reader)
        else:
            await owner.navigate(request, local_gateway_id=GATEWAY_ID, artifact_reader=missing_reader)
    assert failure.value.reason_code == "unknown_resource"
    assert str(workspace) not in str(failure.value)
    assert isinstance(failure.value.__cause__, FileNotFoundError)
    assert calls == [(uri, request.max_bytes)]


@pytest.mark.asyncio
async def test_files_include_dot_directory_and_alias_without_changing_skill_owner(navigation_case):
    owner, workspace, uri = navigation_case
    private = workspace / ".bkyd"
    skill = private / "skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("skill original", encoding="utf-8")
    (workspace / "private-alias").symlink_to(private, target_is_directory=True)
    (workspace / ".github").mkdir()
    for target in (uri + "/.bkyd/skills/example/SKILL.md", uri + "/private-alias/skills/example/SKILL.md"):
        read = await owner.navigate(ResourceNavigationRequest(uri=target, operation="read"), local_gateway_id=GATEWAY_ID)
        assert read.content == "skill original"
    listed = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list"), local_gateway_id=GATEWAY_ID)
    assert {child.uri for child in listed.entries} == {uri + "/.github", uri + "/.bkyd", uri + "/private-alias"}
    (workspace / "private-alias").unlink()
    found = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="search", query="SKILL.md",
        search_options=ResourceNavigationSearchOptions(ignore_mode="none")), local_gateway_id=GATEWAY_ID)
    assert uri + "/.bkyd/skills/example/SKILL.md" in {node.uri for node in found.entries}
    skill_uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="skills", tail_segments=("example", "SKILL.md"))
    read = await owner.navigate(ResourceNavigationRequest(uri=skill_uri, operation="read"), local_gateway_id=GATEWAY_ID)
    assert read.content == "skill original"


@pytest.mark.parametrize("limit", [1, 200], ids=["small-page", "whole-directory"])
async def test_navigation_listing_resolves_only_returned_children(navigation_case, monkeypatch, limit):
    owner, workspace, uri = navigation_case
    names = {f"file-{index:03}.txt" for index in range(128)}
    for name in names:
        (workspace / name).write_text("scan", encoding="utf-8")
    original_realpath = paths_module.os.path.realpath
    checked_children: set[Path] = set()

    def observed_realpath(path, *args, **kwargs):
        candidate = Path(path)
        if candidate.parent == workspace and candidate.name in names:
            checked_children.add(candidate)
        return original_realpath(path, *args, **kwargs)

    monkeypatch.setattr(paths_module.os.path, "realpath", observed_realpath)
    result = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list", limit=limit),
                                  local_gateway_id=GATEWAY_ID)
    assert len(result.entries) == min(limit, 128)
    assert result.truncated == (limit < 128)
    assert {item.uri for item in result.entries} <= {uri + "/" + name for name in names}
    assert len(checked_children) <= min(limit + 1, 128), "小页不应提前解析整目录成员的真实路径"


@pytest.fixture
def navigation_case(tmp_path: Path) -> tuple[ResourceNavigation, Path, str]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "out/native").mkdir(parents=True)
    for component in ("ripgrep", "process-runtime"):
        native = Path("out/native") / component
        (tmp_path / native).symlink_to(Path.cwd() / native, target_is_directory=True)
    owner = ResourceNavigation(workspace_root=workspace, workspace_id=WORKSPACE_ID,
        project_root=tmp_path, file_paths=WorkspaceFilePaths(
            workspace=workspace, workspace_id=WORKSPACE_ID, bindings=None,
        ))
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files", tail_segments=("root",))
    return owner, workspace, uri


@pytest.mark.parametrize("mode", ["path", "fuzzy"])
async def test_file_search_omits_denied_names_and_link_targets(navigation_case, mode):
    owner, workspace, uri = navigation_case
    (workspace / "secret.txt").write_text("private")
    (workspace / "alias.txt").symlink_to(workspace / "secret.txt")
    (workspace / "public.txt").write_text("public")
    request = ResourceNavigationRequest(
        uri=uri, operation="search", search_mode=mode, query="txt",
        read_rules=(ResourceNavigationReadRule(mode="deny", paths=("/secret.txt",)),),
    )
    result = await owner.navigate(request, local_gateway_id=GATEWAY_ID)
    assert [item.uri for item in result.entries] == [uri + "/public.txt"]


async def test_local_skill_read_preserves_qualified_uri_rule(navigation_case):
    owner, workspace, _ = navigation_case
    skill = workspace / ".bkyd/skills/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("restricted")
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="skills",
                               tail_segments=("demo", "SKILL.md"), gateway_authority=GATEWAY_ID)
    request = ResourceNavigationRequest(uri=uri, operation="read",
        read_rules=(ResourceNavigationReadRule(mode="deny", paths=(uri,)),))
    with pytest.raises(ResourceUriResolveError, match="拒绝"):
        await owner.navigate(request, local_gateway_id=GATEWAY_ID)


async def test_local_read_rechecks_bound_root_after_symlink_replacement(navigation_case, tmp_path):
    owner, workspace, uri = navigation_case
    request = ResourceNavigationRequest(uri=uri + "/example.txt", operation="read")
    (workspace / "example.txt").write_text("original")
    assert (await owner.navigate(request, local_gateway_id=GATEWAY_ID)).content == "original"

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "example.txt").write_text("outside")
    workspace.rename(tmp_path / "previous")
    workspace.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ResourceUriResolveError) as failure:
        await owner.navigate(request, local_gateway_id=GATEWAY_ID)
    assert failure.value.reason_code == "capability_denied"


@pytest.mark.parametrize("operation", ["describe", "read", "list"])
@pytest.mark.parametrize("directory", ["", ".bkyd/"])
async def test_missing_registered_file_is_file_operation_not_resolver_rejection(navigation_case, operation, directory):
    owner, workspace, root_uri = navigation_case
    (workspace / directory).mkdir(exist_ok=True)
    uri = root_uri + "/" + directory + "missing.txt"

    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation=operation), local_gateway_id=GATEWAY_ID)

    assert failure.value.detail() == {
        "owner": "resource_file_operations", "code": "file_not_found",
        "reason": "not_found", "message": "目标文件不存在",
    }


@pytest.mark.asyncio
async def test_pages_return_reopenable_uris_without_creating_resource_state(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    names = ["a.txt", "b %.txt", "中文.v2.txt", "%2e%2e.txt", "z.txt"]
    for name in names:
        (workspace / name).write_text(name, encoding="utf-8")
    cursor, seen = None, []
    while True:
        result = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list", limit=2, cursor=cursor), local_gateway_id=GATEWAY_ID)
        assert result.view == "live"
        assert len(result.entries) <= 2
        for entry in result.entries:
            assert entry.uri not in seen
            seen.append(entry.uri)
            reopened = await owner.navigate(ResourceNavigationRequest(uri=entry.uri, operation="read"), local_gateway_id=GATEWAY_ID)
            assert reopened.content in names
        cursor = result.next_cursor
        if not result.truncated:
            assert cursor is None and result.truncation_reason is None
            break
        assert cursor and result.truncation_reason == "entry_limit"
        decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        assert str(workspace) not in decoded and "uri" not in decoded
    assert len(seen) == len(names)
    assert not (workspace / ".bkyd").exists()


@pytest.mark.parametrize("synchronous", [False, True])
async def test_execution_deadline_does_not_change_cursor_binding(navigation_case, synchronous):
    owner, workspace, uri = navigation_case
    for name in ("a.txt", "b.txt", "c.txt"):
        (workspace / name).write_text(name)
    query = ResourceNavigationRequest(uri=uri, operation="list", limit=1, timeout_ms=2000)
    names, cursor = [], None
    for remaining in (1.5, 0.8, 0.2):
        request = query.model_copy(update={"cursor": cursor})
        options = {"local_gateway_id": GATEWAY_ID, "deadline": time.monotonic() + remaining}
        page = owner.navigate_sync(request, **options) if synchronous else await owner.navigate(request, **options)
        names.extend(node.uri for node in page.entries)
        cursor = page.next_cursor
    assert sorted(names) == [uri + "/" + name for name in ("a.txt", "b.txt", "c.txt")]
    assert cursor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"uri_suffix": "/sub"}, {"operation": "search", "query": "a"},
    {"scan_limit": 30}, {"max_bytes": 8},
    {"timeout_ms": 500}, {"gateway_id": "gateway_other"},
])
async def test_cursor_rejects_another_target_query_or_bound_limits(navigation_case, changes) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "sub").mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (workspace / name).write_text(name)
    arguments = {"uri": uri, "operation": "list", "limit": 1}
    page = await owner.navigate(ResourceNavigationRequest(**arguments), local_gateway_id=GATEWAY_ID)
    changed = dict(changes)
    gateway_id = changed.pop("gateway_id", GATEWAY_ID)
    arguments["uri"] += changed.pop("uri_suffix", "")
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(**{**arguments, **changed, "cursor": page.next_cursor}), local_gateway_id=gateway_id)
    assert (failure.value.code, failure.value.reason) == ("execution_failed", "invalid_cursor")


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [False, True])
async def test_scan_limit_cursor_advances_with_same_budget(navigation_case, content):
    owner, workspace, uri = navigation_case
    for index in range(5):
        (workspace / f"{index}.txt").write_text("needle" if index >= 2 else "unrelated", encoding="utf-8")
    query = ResourceNavigationRequest(
        uri=uri, operation="search" if content else "list", scan_limit=2,
        **({"search_mode": "content", "query": "needle",
            "search_options": ResourceNavigationSearchOptions(content_output="files_with_matches")} if content else {}),
    )
    cursor, seen = None, []
    for index, expected_count in enumerate((0, 2, 1) if content else (2, 2, 1)):
        page = await owner.navigate(query.model_copy(update={"cursor": cursor}), local_gateway_id=GATEWAY_ID)
        assert len(page.entries) == expected_count
        seen.extend(entry.uri for entry in page.entries)
        if index < 2:
            assert page.coverage == "partial" and page.truncation_reason == "scan_limit"
            assert page.next_cursor and page.next_cursor != cursor
        else:
            assert page.coverage == "complete" and page.next_cursor is None
        cursor = page.next_cursor
    assert sorted(seen) == [f"{uri}/{name}.txt" for name in range(2 if content else 0, 5)]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [False, True])
async def test_scan_limit_cursor_crosses_fully_filtered_page(navigation_case, content):
    owner, workspace, uri = navigation_case
    names = ["a.txt", "b.txt", "c.txt"]
    for name in names:
        (workspace / name).write_text("needle", encoding="utf-8")
    if not content:
        with os.scandir(workspace) as children:
            names = [child.name for child in children]
    query = ResourceNavigationRequest(
        uri=uri, operation="search" if content else "list", scan_limit=2,
        read_rules=(ResourceNavigationReadRule(mode="deny", paths=tuple(f"/{name}" for name in names[:2])),),
        **({"search_mode": "content", "query": "needle",
            "search_options": ResourceNavigationSearchOptions(content_output="files_with_matches")} if content else {}),
    )

    first = await owner.navigate(query, local_gateway_id=GATEWAY_ID)
    assert not first.entries
    assert first.coverage == "partial" and first.truncation_reason == "scan_limit"
    assert first.next_cursor
    second = await owner.navigate(query.model_copy(update={"cursor": first.next_cursor}), local_gateway_id=GATEWAY_ID)
    assert second.coverage == "complete"
    assert [entry.uri for entry in second.entries] == [f"{uri}/{names[-1]}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", [False, True])
async def test_content_cursor_rejects_current_file_that_exceeds_byte_limit(navigation_case, directory):
    owner, workspace, uri = navigation_case
    current = workspace / "a.txt"
    current.write_text("needle\nneedle\n", encoding="utf-8")
    (workspace / "b.txt").write_text("needle\n", encoding="utf-8")
    request = ResourceNavigationRequest(
        uri=uri if directory else f"{uri}/a.txt", operation="search", search_mode="content",
        query="needle", limit=1, scan_limit=1, max_bytes=32,
    )
    page = await owner.navigate(request, local_gateway_id=GATEWAY_ID)
    assert [match.line for match in page.matches] == [1]
    assert page.truncation_reason == "entry_limit" and page.next_cursor

    current.write_text("needle\n" * 8, encoding="utf-8")
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(request.model_copy(update={"cursor": page.next_cursor}), local_gateway_id=GATEWAY_ID)
    assert failure.value.reason == "stale_cursor"


@pytest.mark.asyncio
async def test_files_with_matches_preserves_settled_hit_after_unconfirmed_prefix(
    navigation_case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "a.txt").write_text("unrelated", encoding="utf-8")
    (workspace / "b.txt").write_text("needle", encoding="utf-8")
    original = Ripgrep.search

    def stop_before_summary(self, *args, **kwargs):
        with closing(original(self, *args, **kwargs)) as events:
            for event in events:
                yield event
                if event["type"] == "end":
                    raise SearchStopped("raw_output_limit")

    monkeypatch.setattr(Ripgrep, "search", stop_before_summary)
    result = await owner.navigate(ResourceNavigationRequest(
        uri=uri, operation="search", search_mode="content", query="needle",
        search_options=ResourceNavigationSearchOptions(content_output="files_with_matches"),
    ), local_gateway_id=GATEWAY_ID)
    assert [entry.uri for entry in result.entries] == [f"{uri}/b.txt"]
    assert result.coverage == "partial" and result.truncation_reason == "raw_output_limit"
    assert result.next_cursor is None


@pytest.mark.asyncio
async def test_list_cursor_does_not_audit_completed_file_content(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "a.txt").write_text("first")
    (workspace / "b.txt").write_text("second")
    query = ResourceNavigationRequest(uri=uri, operation="list", limit=1)
    first = await owner.navigate(query, local_gateway_id=GATEWAY_ID)
    # 列表续页只校验路径序列，已交付文件的正文不属于列表续点依赖。
    (workspace / "a.txt").write_text("first changed")
    page = await owner.navigate(query.model_copy(update={"cursor": first.next_cursor}), local_gateway_id=GATEWAY_ID)
    assert len(page.entries) == 1 and page.entries[0].uri != first.entries[0].uri


@pytest.mark.asyncio
async def test_recursive_search_pages_consume_nonmatching_entries_once(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    for directory in ("a", "b", "b/deep"):
        (workspace / directory).mkdir()
    names = ("a/needle-1.txt", "b/needle-2.txt", "b/deep/needle-3.txt")
    for name in (*names, "a/other.txt", "b/deep/unmatched.txt"):
        (workspace / name).write_text(name)
    query = ResourceNavigationRequest(uri=uri, operation="search", query="needle", limit=1)
    cursor, seen = None, []
    for _ in range(4):
        page = await owner.navigate(query.model_copy(update={"cursor": cursor}), local_gateway_id=GATEWAY_ID)
        seen.extend(node.uri for node in page.entries)
        if not page.truncated:
            assert page.next_cursor is None
            break
        assert page.truncation_reason == "entry_limit" and page.next_cursor
        cursor = page.next_cursor
    else:
        pytest.fail("搜索续页未收敛")
    assert len(seen) == len(set(seen)) == len(names)
    assert set(seen) == {uri + "/" + name for name in names}
    empty = await owner.navigate(query.model_copy(update={"query": "absent"}), local_gateway_id=GATEWAY_ID)
    assert not empty.entries and not empty.truncated and empty.next_cursor is None


@pytest.mark.parametrize("synchronous", [False, True])
async def test_fuzzy_file_recall_pages_relative_unicode_paths_without_reading(navigation_case, monkeypatch, synchronous):
    owner, workspace, uri = navigation_case
    for index in range(120):
        (workspace / f"a-unrelated-{index:03}.txt").touch()
    names = ("z-source/MemoryComponent.ts", "z-source/MyController.ts", "z-source/目录中文🧪结果.txt")
    (workspace / "z-source").mkdir()
    for name in names:
        (workspace / name).write_bytes(b"\xff\x00binary body must not be read")
    # 目录名包含缩写也不能成为文件候选；工作区ID不参与匹配。
    (workspace / "mct").mkdir()
    expected = {resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files",
        tail_segments=("root", *name.split("/"))) for name in names[:2]}

    def no_body(*args, **kwargs):
        pytest.fail("名称搜索不得打开文件正文")

    async def navigate(request):
        return owner.navigate_sync(request, local_gateway_id=GATEWAY_ID) if synchronous else await owner.navigate(request, local_gateway_id=GATEWAY_ID)

    query = ResourceNavigationRequest(uri=uri, operation="search", search_mode="fuzzy", query="MCT", limit=1)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", no_body)
        seen, cursor = [], None
        for _ in range(3):
            page = await navigate(query.model_copy(update={"cursor": cursor}))
            assert not page.matches and all(node.resource_shape == "file" for node in page.entries)
            seen.extend(node.uri for node in page.entries)
            cursor = page.next_cursor
            if not page.truncated:
                assert cursor is None
                break
            assert page.truncation_reason == "entry_limit" and cursor
        else:
            pytest.fail("模糊搜索续页未收敛")
        assert len(seen) == len(set(seen)) == 2 and set(seen) == expected
        unicode = await navigate(query.model_copy(update={"query": "目中🧪果", "limit": 100}))
        assert [entry.uri for entry in unicode.entries] == [resource_display_uri(
            scope="workspace", scope_id=WORKSPACE_ID, kind="files", tail_segments=("root", *names[2].split("/")))]
        for text in (WORKSPACE_ID, "root/z", "tnenopmoC"):
            empty = await navigate(query.model_copy(update={"query": text}))
            assert not empty.entries and not empty.truncated
        legacy = await navigate(query.model_copy(update={"search_mode": "path"}))
        assert not legacy.entries  # 原大小写敏感包含语义保持。


@pytest.mark.parametrize("synchronous", [False, True])
async def test_limited_name_page_keeps_continuation_and_does_not_hide_later_query(navigation_case, monkeypatch, synchronous):
    owner, workspace, uri = navigation_case
    prefix = [f"entry-{index:03}.txt" for index in range(500)]
    tail = "z-only-after-prewarm-cap.txt"
    for name in [*prefix, tail]:
        (workspace / name).write_bytes(b"\xff\x00body must not be read")

    def no_body(*args, **kwargs):
        pytest.fail("名称预热和后续查询不得读取正文")

    async def navigate(payload):
        return owner.navigate_sync(payload, local_gateway_id=GATEWAY_ID) if synchronous else await owner.navigate(payload, local_gateway_id=GATEWAY_ID)

    query = ResourceNavigationRequest(uri=uri, operation="search", search_mode="glob", query="**/*", limit=500,
        search_options=ResourceNavigationSearchOptions(files_only=True))
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", no_body)
        warm = await navigate(query)
        assert [entry.uri for entry in warm.entries] == [uri + "/" + name for name in prefix]
        assert warm.truncated and warm.truncation_reason == "entry_limit" and warm.next_cursor
        remainder = await navigate(query.model_copy(update={"cursor": warm.next_cursor}))
        assert [entry.uri for entry in remainder.entries] == [uri + "/" + tail]
        assert not remainder.truncated and remainder.next_cursor is None
        matching = await navigate(query.model_copy(update={"search_mode": "fuzzy", "query": "onlyafterprewarmcap"}))
        assert [entry.uri for entry in matching.entries] == [uri + "/" + tail]
        assert not matching.truncated and matching.next_cursor is None


@pytest.mark.parametrize("synchronous", [False, True])
async def test_fuzzy_cursor_keeps_query_and_changed_prefix_contract(navigation_case, synchronous):
    owner, workspace, uri = navigation_case
    for name in ("alpha-one.txt", "alpha-two.txt", "alpha-three.txt"):
        (workspace / name).write_text(name)
    query = ResourceNavigationRequest(uri=uri, operation="search", search_mode="fuzzy", query="aot", limit=1)

    async def navigate(request):
        return owner.navigate_sync(request, local_gateway_id=GATEWAY_ID) if synchronous else await owner.navigate(request, local_gateway_id=GATEWAY_ID)

    page = await navigate(query)
    assert page.truncated and page.next_cursor
    for changed in ({"query": "at"}, {"search_mode": "path"}):
        with pytest.raises(ResourceFileOperationError) as failure:
            await navigate(query.model_copy(update={"cursor": page.next_cursor, **changed}))
        assert failure.value.reason == "invalid_cursor"
    (workspace / "alpha-one.txt").write_text("changed prefix")
    with pytest.raises(ResourceFileOperationError) as failure:
        await navigate(query.model_copy(update={"cursor": page.next_cursor}))
    assert failure.value.reason == "stale_cursor"


@pytest.mark.parametrize("expired", [False, True])
async def test_fuzzy_cancellation_stops_worker_without_extending_deadline(navigation_case, monkeypatch, expired):
    owner, _, uri = navigation_case
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = owner._navigate_local
    failures = []

    def blocked(*args):
        entered.set()
        try:
            assert release.wait(2), "测试必须释放文件导航worker"
            return original(*args)
        except (ResourceFileOperationError, asyncio.CancelledError) as error:
            failures.append(error.reason if isinstance(error, ResourceFileOperationError) else "cancelled")
            raise
        finally:
            finished.set()

    monkeypatch.setattr(owner, "_navigate_local", blocked)
    clock = [0.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(navigation_contract, "time", fake_time)
    monkeypatch.setattr(resource_navigation, "time", fake_time)
    task = asyncio.create_task(owner.navigate(ResourceNavigationRequest(
        uri=uri, operation="search", search_mode="fuzzy", query="a", timeout_ms=1000), local_gateway_id=GATEWAY_ID))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not finished.is_set()
    finally:
        clock[0] = 2.0 if expired else 0.0
        release.set()
        assert await asyncio.to_thread(finished.wait, 1)
    assert failures == ["deadline" if expired else "cancelled"]
    following = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list"), local_gateway_id=GATEWAY_ID)
    assert following.entries == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "search"])
async def test_response_budget_counts_encoded_nodes_and_can_continue(navigation_case, operation) -> None:
    owner, workspace, uri = navigation_case
    for index in range(7):
        (workspace / f"{index}-中文 空格 %.txt").write_text("bounded")
    query = ResourceNavigationRequest(uri=uri, operation=operation, max_response_bytes=2200,
        **({"search_mode": "fuzzy", "query": "txt"} if operation == "search" else {}))
    seen, cursor = [], None
    while True:
        page = await owner.navigate(query.model_copy(update={"cursor": cursor}), local_gateway_id=GATEWAY_ID)
        assert len(page.model_dump_json().encode("utf-8")) <= query.max_response_bytes
        seen.extend(entry.uri for entry in page.entries)
        if not page.truncated:
            break
        assert page.truncation_reason == "response_byte_limit" and page.next_cursor
        cursor = page.next_cursor
    assert len(set(seen)) == len(seen) == 7


@pytest.mark.asyncio
async def test_read_bounds_json_escaping_and_utf8_without_claiming_complete(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    content = '\0"\\Ω' * 1000
    (workspace / "text.txt").write_text(content, encoding="utf-8")
    result = await owner.navigate(ResourceNavigationRequest(uri=uri + "/text.txt", operation="read", max_bytes=10000,
        max_response_bytes=1024), local_gateway_id=GATEWAY_ID)
    assert result.content and content.startswith(result.content)
    assert result.truncated and result.truncation_reason == "response_byte_limit"
    assert len(result.model_dump_json().encode("utf-8")) <= 1024
    (workspace / "text.txt").write_text("中文", encoding="utf-8")
    bounded = await owner.navigate(ResourceNavigationRequest(uri=uri + "/text.txt", operation="read", max_bytes=4), local_gateway_id=GATEWAY_ID)
    assert bounded.content == "中" and bounded.truncation_reason == "file_byte_limit"
    (workspace / "text.txt").write_bytes(b"invalid\xff")
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri + "/text.txt", operation="read"), local_gateway_id=GATEWAY_ID)
    assert failure.value.code == "invalid_encoding"


@pytest.mark.asyncio
@pytest.mark.parametrize("search_mode", ["path", "fuzzy"])
async def test_scan_budget_stops_enumeration_before_sorting_all_files(navigation_case, monkeypatch: pytest.MonkeyPatch, search_mode) -> None:
    owner, workspace, uri = navigation_case
    for index in range(30):
        (workspace / f"{index}.txt").touch()
    original = resource_navigation.os.scandir
    observed = []
    closed = []

    @contextmanager
    def counted(path):
        with original(path) as entries:
            def consume():
                for entry in entries:
                    if path == workspace:
                        observed.append(entry.name)
                    yield entry
            try:
                yield consume()
            finally:
                closed.append(True)

    monkeypatch.setattr(resource_navigation.os, "scandir", counted)
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="search", search_mode=search_mode, query="missing", scan_limit=3), local_gateway_id=GATEWAY_ID)
    assert (failure.value.code, failure.value.reason) == ("output_limit_exceeded", "scan_limit")
    assert len(observed) == 4
    assert closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("search_mode", ["path", "fuzzy"])
async def test_one_deadline_covers_root_resolution_and_recursive_scan(navigation_case, monkeypatch: pytest.MonkeyPatch, search_mode) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "sub").mkdir()
    (workspace / "sub/a.txt").touch()
    ticks = iter([0.0, 0.0, 0.0, 0.0, 0.01, 0.01])
    fake_time = SimpleNamespace(monotonic=lambda: next(ticks, 0.01))
    monkeypatch.setattr(navigation_contract, "time", fake_time)
    monkeypatch.setattr(resource_navigation, "time", fake_time)
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="search", search_mode=search_mode, query="a", timeout_ms=1), local_gateway_id=GATEWAY_ID)
    assert (failure.value.code, failure.value.reason) == ("output_limit_exceeded", "deadline")


@pytest.mark.asyncio
async def test_response_serialization_consumes_the_same_deadline(navigation_case, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, _, uri = navigation_case
    clock = [0.0]
    original = owner._size

    def serialize(result):
        clock[0] = 0.002
        return original(result)

    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(navigation_contract, "time", fake_time)
    monkeypatch.setattr(resource_navigation, "time", fake_time)
    monkeypatch.setattr(owner, "_size", serialize)
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="describe", timeout_ms=1), local_gateway_id=GATEWAY_ID)
    assert failure.value.reason == "deadline"


@pytest.mark.asyncio
async def test_deadline_stops_waiting_for_blocked_read_only_filesystem(navigation_case, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, _, uri = navigation_case
    release, finished = threading.Event(), threading.Event()
    original = owner._root

    def blocked(parsed):
        try:
            assert release.wait(2), "测试必须释放只读 worker"
            return original(parsed)
        finally:
            finished.set()

    monkeypatch.setattr(owner, "_root", blocked)
    try:
        with pytest.raises(ResourceFileOperationError) as failure:
            await owner.navigate(ResourceNavigationRequest(uri=uri, operation="describe", timeout_ms=50), local_gateway_id=GATEWAY_ID)
        assert failure.value.reason == "deadline"
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(1), "只读 worker 必须正常收尾"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["not-base64!", "W10", "e30"])
async def test_malformed_cursor_is_an_execution_error_not_uri_failure(navigation_case, value) -> None:
    owner, _, uri = navigation_case
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list", cursor=value), local_gateway_id=GATEWAY_ID)
    assert failure.value.detail()["owner"] == "resource_file_operations"
    assert failure.value.reason == "invalid_cursor"


def test_cursor_is_not_a_read_or_describe_parameter(navigation_case) -> None:
    _, _, uri = navigation_case
    for operation in ("read", "describe"):
        with pytest.raises(ValidationError, match="cursor"):
            ResourceNavigationRequest(uri=uri, operation=operation, cursor=json.dumps({"offset": 1}))


@pytest.mark.asyncio
async def test_read_format_is_explicit_and_line_windows_preserve_raw_text(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "data.png").write_bytes(b"\xff\x00image")
    query = ResourceNavigationRequest(uri=uri + "/data.png", operation="read")
    with pytest.raises(ResourceFileOperationError) as failure:
        await owner.navigate(query, local_gateway_id=GATEWAY_ID)
    assert failure.value.code == "invalid_encoding"
    media = await owner.navigate(query.model_copy(update={"read_format": "auto"}), local_gateway_id=GATEWAY_ID)
    assert media.content_encoding == "base64" and base64.b64decode(media.content) == b"\xff\x00image"
    assert media.media_type == "image" and media.mime_type == "image/png" and not media.truncated
    assert "content_hash" not in media.model_dump()
    (workspace / "text.txt").write_bytes(b"\xef\xbb\xbfalpha\r\nbeta\r\ngamma\n")
    text = await owner.navigate(ResourceNavigationRequest(uri=uri + "/text.txt", operation="read",
        line_offset=2, max_lines=1), local_gateway_id=GATEWAY_ID)
    assert text.content == "beta\r\n" and text.line_offset == 2 and text.content_encoding == "utf-8"
    assert text.truncated and text.truncation_reason == "line_limit"
    assert "content_hash" not in text.model_dump()
    for operation in ("list", "search", "describe"):
        with pytest.raises(ValidationError, match="格式和行范围"):
            ResourceNavigationRequest(uri=uri, operation=operation, query="text" if operation == "search" else None, line_offset=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"", b"\xef\xbb\xbfalpha\r\nbeta\n", "正文\r\n".encode()])
async def test_read_preserves_original_text_without_content_version(navigation_case, raw) -> None:
    owner, workspace, uri = navigation_case
    (workspace / "text.txt").write_bytes(raw)
    result = await owner.navigate(ResourceNavigationRequest(uri=uri + "/text.txt", operation="read"), local_gateway_id=GATEWAY_ID)
    assert result.content == raw.decode("utf-8")
    assert "content_hash" not in result.model_dump()


@pytest.mark.asyncio
async def test_response_and_byte_windows_report_distinct_truncation(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    raw = ('正文"\\\n' * 500).encode()
    (workspace / "text.txt").write_bytes(raw)
    query = ResourceNavigationRequest(uri=uri + "/text.txt", operation="read", max_bytes=len(raw), max_response_bytes=1024)
    displayed = await owner.navigate(query, local_gateway_id=GATEWAY_ID)
    assert displayed.truncation_reason == "response_byte_limit"
    assert "content_hash" not in displayed.model_dump()
    assert "content_hash" not in displayed.model_dump()
    window = await owner.navigate(query.model_copy(update={"max_bytes": 16}), local_gateway_id=GATEWAY_ID)
    assert window.truncation_reason == "file_byte_limit"


@pytest.mark.asyncio
async def test_read_rejects_file_rewritten_during_read_even_with_restored_mtime(navigation_case, monkeypatch) -> None:
    owner, workspace, uri = navigation_case
    path = workspace / "text.txt"
    path.write_bytes(b"first")
    metadata = path.stat()
    original_open = Path.open

    @contextmanager
    def changed_open(target, mode="r", *args, **kwargs):
        with original_open(target, mode, *args, **kwargs) as stream:
            yield stream
        if target == path and mode == "rb":
            path.write_bytes(b"later")
            resource_navigation.os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))

    monkeypatch.setattr(Path, "open", changed_open)
    with pytest.raises(ResourceFileOperationError) as failure:
        request = ResourceNavigationRequest(uri=uri + "/text.txt", operation="read")
        await owner.navigate(request, local_gateway_id=GATEWAY_ID)
    assert (failure.value.code, failure.value.reason) == ("execution_failed", "file_changed")


@pytest.mark.asyncio
async def test_content_search_preserves_match_position_when_excerpt_is_bounded(navigation_case) -> None:
    owner, workspace, uri = navigation_case
    text = "中文" * 1000 + "needle" + "后文" * 1000
    (workspace / "long.txt").write_text(text)
    result = await owner.navigate(ResourceNavigationRequest(uri=uri + "/long.txt", operation="search",
        search_mode="content", query="needle", max_snippet_bytes=32), local_gateway_id=GATEWAY_ID)
    match, = result.matches
    assert (match.line, match.column) == (1, 2001)
    assert match.truncated and len(match.text.encode()) <= 32 and "needle" in match.text
    assert text[match.snippet_start_column - 1:].startswith(match.text)
    assert match.uri == result.entries[0].uri == uri + "/long.txt"


@pytest.fixture
def artifact_case(navigation_case):
    from app.abstractions.resource_file_content import ResourceFileContent
    from app.core.resource_uri import session_artifact_uri

    owner, _workspace, _uri = navigation_case
    session_id = "ses_0123456789ab7def8123456789abcdef"
    uri = session_artifact_uri(WORKSPACE_ID, session_id, "tool-results", "tool_" + "a" * 24 + ".txt")
    state = {"data": b"hit one\nmiss\nhit two\nhit three\n", "mime": "text/plain", "reads": []}

    def read(uri, maximum):
        state["reads"].append((uri, maximum))
        return ResourceFileContent(state["data"], state["mime"])

    return owner, uri, read, state


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_artifact_search_is_single_file_bounded_and_reopenable(artifact_case, synchronous):
    owner, uri, read, _state = artifact_case
    query = ResourceNavigationRequest(uri=uri, operation="search", search_mode="content", query="hit", limit=1)
    matches, cursor = [], None
    for _ in range(3):
        request = query.model_copy(update={"cursor": cursor})
        page = (owner.navigate_sync(request, local_gateway_id=GATEWAY_ID, artifact_reader=read) if synchronous
                else await owner.navigate(request, local_gateway_id=GATEWAY_ID, artifact_reader=read))
        matches.extend((match.line, match.text, match.uri) for match in page.matches)
        cursor = page.next_cursor
    assert matches == [(1, "hit one", uri), (3, "hit two", uri), (4, "hit three", uri)]
    assert cursor is None and not page.truncated
    filtered = await owner.navigate(query.model_copy(update={"file_glob": "*.json"}), local_gateway_id=GATEWAY_ID, artifact_reader=read)
    assert not filtered.entries and not filtered.matches
    data = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read", line_offset=3, max_lines=1),
                                local_gateway_id=GATEWAY_ID, artifact_reader=read)
    assert data.content == "hit two\n"
    assert "content_hash" not in data.model_dump()
    with pytest.raises(resource_navigation.ResourceUriResolveError, match="私有目录"):
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="list"), local_gateway_id=GATEWAY_ID, artifact_reader=read)


@pytest.mark.asyncio
async def test_artifact_cursor_rejects_changed_bytes_and_query(artifact_case):
    owner, uri, read, state = artifact_case
    request = ResourceNavigationRequest(uri=uri, operation="search", search_mode="content", query="hit", limit=1)
    first = await owner.navigate(request, local_gateway_id=GATEWAY_ID, artifact_reader=read)
    for changed in ({"query": "miss"}, {"file_glob": "*.json"}, {"max_bytes": 4}):
        with pytest.raises(ResourceFileOperationError) as invalid:
            await owner.navigate(request.model_copy(update={"cursor": first.next_cursor, **changed}), local_gateway_id=GATEWAY_ID, artifact_reader=read)
        assert invalid.value.reason == "invalid_cursor"
    state["data"] += b"hit four\n"
    with pytest.raises(ResourceFileOperationError) as stale:
        await owner.navigate(request.model_copy(update={"cursor": first.next_cursor}), local_gateway_id=GATEWAY_ID, artifact_reader=read)
    assert stale.value.reason == "stale_cursor"


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("operation", ["describe", "read", "search"])
@pytest.mark.parametrize("with_errno", [False, True])
async def test_owned_reader_native_permission_failure_is_not_a_public_capability_rejection(
    artifact_case, synchronous: bool, operation: ResourceNavigationOperation, with_errno: bool,
):
    owner, uri, _read, state = artifact_case
    native = (PermissionError(errno.EACCES, "原生读取失败", "/private/owned-reader/secret") if with_errno
              else PermissionError("原生读取失败: /private/owned-reader/secret"))
    native.add_note("原始诊断包含 /private/owned-reader/native-note")

    def denied(_uri, _maximum):
        raise native

    request = (ResourceNavigationRequest(uri=uri, operation="search", search_mode="content", query="hit")
               if operation == "search" else ResourceNavigationRequest(uri=uri, operation=operation))
    with pytest.raises(PermissionError) as caught:
        if synchronous:
            owner.navigate_sync(request, local_gateway_id=GATEWAY_ID, artifact_reader=denied)
        else:
            await owner.navigate(request, local_gateway_id=GATEWAY_ID, artifact_reader=denied)
    assert caught.value is native
    assert not state["reads"]


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("operation", ["describe", "read", "search"])
async def test_owned_reader_only_publishes_explicit_owner_rejection(
    artifact_case, synchronous: bool, operation: ResourceNavigationOperation,
):
    owner, uri, fallback, state = artifact_case
    owner._artifact_reader = fallback
    original = PermissionError(errno.EACCES, "原生说明 /private/owned-reader/secret")
    rejection = mark_public_failure(original, "缺少 emitting model-call 的精确 membership")

    def denied(_uri, _maximum):
        raise rejection

    request = (ResourceNavigationRequest(uri=uri, operation="search", search_mode="content", query="hit")
               if operation == "search" else ResourceNavigationRequest(uri=uri, operation=operation))
    with pytest.raises(ResourceUriResolveError) as caught:
        if synchronous:
            owner.navigate_sync(request, local_gateway_id=GATEWAY_ID, artifact_reader=denied)
        else:
            await owner.navigate(request, local_gateway_id=GATEWAY_ID, artifact_reader=denied)
    assert caught.value.reason_code == "capability_denied"
    assert str(caught.value) == "缺少 emitting model-call 的精确 membership"
    assert caught.value.__cause__ is original is rejection
    assert not state["reads"]


@pytest.mark.asyncio
async def test_artifact_media_uses_owner_mime_and_cannot_bypass_explicit_capability(artifact_case, navigation_case):
    from app.core.resource_uri import session_artifact_uri

    owner, _uri, read, state = artifact_case
    uri = session_artifact_uri(WORKSPACE_ID, "ses_0123456789ab7def8123456789abcdef", "attachments", "att_" + "b" * 32)
    state.update(data=b"\x89PNG\r\n\x1a\n\xff", mime="image/png")
    owner._artifact_reader = read
    result = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read", read_format="auto"), local_gateway_id=GATEWAY_ID)
    assert (result.media_type, result.mime_type) == ("image", "image/png")
    assert base64.b64decode(result.content) == state["data"]

    def denied(uri, maximum):
        error = PermissionError("缺少 emitting model-call 的精确 membership")
        raise mark_public_failure(error, str(error))

    with pytest.raises(resource_navigation.ResourceUriResolveError, match="membership") as denied_result:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read", read_format="auto"), local_gateway_id=GATEWAY_ID, artifact_reader=denied)
    assert denied_result.value.reason_code == "capability_denied"
    assert len(state["reads"]) == 1
    with pytest.raises(ResourceFileOperationError) as exceeded:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read", read_format="auto", max_bytes=2), local_gateway_id=GATEWAY_ID)
    assert exceeded.value.reason == "file_byte_limit"
    with pytest.raises(ResourceFileOperationError) as encoding:
        await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read"), local_gateway_id=GATEWAY_ID)
    assert encoding.value.code == "invalid_encoding"


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.asyncio
async def test_describe_reports_real_stat_without_reading_binary_content(
    navigation_case, synchronous, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, workspace, uri = navigation_case
    binary = workspace / "二进制 %.bin"
    binary.write_bytes(b"\xff\x00\x80")
    replacement = workspace / "updated.bin"
    replacement.write_bytes(b"\x80\x00\xff\x01")

    def reject_content_read(*_args, **_kwargs):
        pytest.fail("describe 不应读取正文")

    original_open = Path.open
    handles = []

    @contextmanager
    def open_without_read(path, *args, **kwargs):
        assert path == native_io_path(binary) and args == ("rb",) and not kwargs
        # 权限核实与供 Webview 复用的版本必须来自同一个实际文件。
        replacement.replace(binary)
        with original_open(path, *args, **kwargs) as stream:
            handles.append(stream)
            yield SimpleNamespace(read=reject_content_read, fileno=stream.fileno)

    monkeypatch.setattr(owner, "_read", reject_content_read)
    for path, address, shape in ((workspace, uri, "directory"),
                                 (binary, uri + "/%E4%BA%8C%E8%BF%9B%E5%88%B6%20%25.bin", "file")):
        request = ResourceNavigationRequest(uri=address, operation="describe")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", open_without_read)
            result = owner.navigate_sync(request, local_gateway_id=GATEWAY_ID) if synchronous else await owner.navigate(request, local_gateway_id=GATEWAY_ID)
        if shape == "file":
            with original_open(path, "rb") as current:
                metadata = os.fstat(current.fileno())
        else:
            metadata = path.stat()
        assert result.node.resource_shape == shape
        assert result.node.stat is not None
        assert result.node.stat.size == metadata.st_size
        assert result.node.stat.modified_at_ms == metadata.st_mtime_ns / 1_000_000
        assert result.node.stat.changed_at_ms == metadata.st_ctime_ns / 1_000_000
        assert result.content is None
        assert ResourceNavigationResultDTO.model_validate_json(result.model_dump_json()).node.stat == result.node.stat
    assert len(handles) == 1 and handles[0].closed
    missing = ResourceNavigationRequest(uri=uri + "/missing-directory", operation="describe")
    with pytest.raises(ResourceFileOperationError) as failure:
        if synchronous:
            owner.navigate_sync(missing, local_gateway_id=GATEWAY_ID)
        else:
            await owner.navigate(missing, local_gateway_id=GATEWAY_ID)
    assert (failure.value.code, failure.value.reason) == ("file_not_found", "not_found")


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.asyncio
async def test_describe_rejects_current_file_read_denial_before_returning_stat(
    navigation_case, synchronous, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, workspace, uri = navigation_case
    path = workspace / "unreadable.css"
    path.write_text(".probe { color: red; }", encoding="utf-8")
    address = uri + "/unreadable.css"
    error = PermissionError(errno.EACCES, "当前用户不可读取文件", str(path))

    def deny_open(target, *args, **kwargs):
        assert target == native_io_path(path) and args == ("rb",) and not kwargs
        raise error

    request = ResourceNavigationRequest(uri=address, operation="describe")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", deny_open)
        with pytest.raises(PermissionError) as failure:
            if synchronous:
                owner.navigate_sync(request, local_gateway_id=GATEWAY_ID)
            else:
                await owner.navigate(request, local_gateway_id=GATEWAY_ID)
    assert failure.value is error
    detail = public_failure_message(error)
    assert detail is not None and address in detail and "当前用户不可读取文件" in detail
    # 目录描述仍沿原 stat，不因文件读取核验而尝试打开目录。
    directory = ResourceNavigationRequest(uri=uri, operation="describe")
    result = owner.navigate_sync(directory, local_gateway_id=GATEWAY_ID) if synchronous else await owner.navigate(directory, local_gateway_id=GATEWAY_ID)
    assert result.node.resource_shape == "directory" and result.node.stat is not None
