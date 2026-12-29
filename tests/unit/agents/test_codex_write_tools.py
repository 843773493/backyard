"""正式模型写入入口的当前文本匹配、原字节和共享 owner 行为。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.permissions import FilesystemPermission

from app.agents.tools.apply_patch import create_apply_patch_tool
from app.agents.workspace_backend import build_workspace_backend
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_service import (
    WorkspaceFileConflictError,
    WorkspaceService,
)


@pytest.fixture
def write_tools(empty_workspace_scope, configure_filesystem_tools):
    root = empty_workspace_scope[1]
    middleware = FilesystemMiddleware(backend=build_workspace_backend(root), tool_token_limit_before_evict=None)
    configure_filesystem_tools(middleware, workspace_root=root)
    return root, {tool.name: tool for tool in middleware.tools}, SimpleNamespace(tool_call_id="call_text")


async def _invoke(tools, name, runtime, **arguments):
    return await tools[name].ainvoke({"type": "tool_call", "name": name, "id": runtime.tool_call_id,
                                    "args": {**arguments, "runtime": runtime}})


async def _read_file(tools, path, runtime):
    result = await _invoke(tools, "read_file", runtime, path=path)
    assert result.status == "success", result.content
    assert "sha256:" not in result.content
    assert "content_hash" not in result.additional_kwargs["resource_navigation"]
    return result


@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生路径允许冒号")
@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("input_kind", ["relative", "absolute", "uri"])
async def test_native_colon_paths_share_read_search_and_text_writers(
    write_tools, tmp_path, monkeypatch, synchronous, input_kind,
):
    root, tools, runtime = write_tools
    directory = root / "build:" / "debug"
    directory.mkdir(parents=True)
    original = b"before native marker\n"
    source = directory / "probe.txt"
    source.write_bytes(original)
    uri = resource_display_uri(scope="workspace", scope_id=read_workspace_id(root), kind="files",
                               tail_segments=("root", "build:", "debug"))
    target = {"relative": "./build://debug", "absolute": str(root) + "/build://debug", "uri": uri}[input_kind]
    relay = tmp_path / "relay"
    relay.mkdir()
    monkeypatch.chdir(relay)
    operations = [
        ("glob", {"path": target}),
        ("read_file", {"path": target + "/probe.txt"}),
        ("glob", {"path": target, "pattern": "*.txt"}),
        ("grep", {"path": target, "pattern": "native marker", "output_mode": "content"}),
        ("write_file", {"file_path": target + "/created.txt", "content": "created native\n"}),
        ("edit_file", {"file_path": target + "/probe.txt", "old_string": "before", "new_string": "after"}),
    ]
    results = []
    for name, arguments in operations:
        call = {"type": "tool_call", "name": name, "id": runtime.tool_call_id, "args": {**arguments, "runtime": runtime}}
        message = tools[name].invoke(call) if synchronous else await tools[name].ainvoke(call)
        results.append((name, message))
    assert [(name, message.content) for name, message in results if message.status != "success"] == []
    for _, message in results:
        assert str(root) not in message.model_dump_json()
    for _, message in (results[0], results[2], results[3]):
        assert uri + "/probe.txt" in message.content
    assert results[1][1].additional_kwargs["resource_navigation"]["node"]["uri"] == uri + "/probe.txt"
    assert "before native marker" in results[1][1].content
    assert "before native marker" in results[3][1].content
    for (_, message), expected in zip(results[4:], ("created.txt", "probe.txt"), strict=True):
        receipt = json.loads(message.content)
        assert receipt["target"] == uri + "/" + expected
        assert receipt["files"][0]["path"] == receipt["target"]
        assert receipt["effect"] == "completed"
    assert source.read_bytes() == b"after native marker\n"
    assert (directory / "created.txt").read_bytes() == b"created native\n"
    assert list(relay.iterdir()) == []


@pytest.mark.parametrize("input_kind", ["relative", "absolute", "uri"])
async def test_write_and_edit_share_three_inputs_and_preserve_original_bytes(write_tools, input_kind):
    root, tools, runtime = write_tools
    uri = resource_display_uri(scope="workspace", scope_id=read_workspace_id(root), kind="files", tail_segments=("root", "原 文%25.txt"))
    target = {"relative": "原 文%25.txt", "absolute": str(root / "原 文%25.txt"), "uri": uri}[input_kind]
    created = await _invoke(tools, "write_file", runtime, file_path=target, content="\ufeffold\r\nkeep\r\n")
    assert created.status == "success", created.content
    await _read_file(tools, target, runtime)
    edited = await _invoke(tools, "edit_file", runtime, file_path=target, old_string="old", new_string="new")
    receipt = json.loads(edited.content)
    assert edited.status == "success" and receipt["effect"] == "completed", receipt
    assert receipt["target"] == uri and receipt["files"][0]["path"] == uri
    assert receipt["files"][0]["state"] == "published"
    assert (root / "原 文%25.txt").read_bytes() == b"\xef\xbb\xbfnew\r\nkeep\r\n"
    await _read_file(tools, target, runtime)


async def test_changed_target_text_and_existing_create_fail_without_overwrite(write_tools):
    root, tools, runtime = write_tools
    path = root / "conflict.txt"
    path.write_bytes(b"old\n")
    await _read_file(tools, path.name, runtime)
    path.write_bytes(b"external\r\n")
    edit = await _invoke(tools, "edit_file", runtime, file_path=path.name, old_string="old", new_string="lost")
    create = await _invoke(tools, "write_file", runtime, file_path=path.name, content="lost")
    for result, code in ((edit, "invalid_patch"), (create, "revision_conflict")):
        receipt = json.loads(result.content)
        assert result.status == "error" and receipt["code"] == code
        assert receipt["effect"] == "not_executed" and receipt["retryable"] is False
    assert path.read_bytes() == b"external\r\n"


@pytest.mark.parametrize("competitor", ["patch", "web"])
async def test_edit_competes_with_other_owner_writers_matching_current_text(text_mutations_factory, write_tools, competitor):
    root, tools, runtime = write_tools
    path = root / "concurrent.txt"
    path.write_bytes(b"old\n")
    version = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    edit = _invoke(tools, "edit_file", runtime, file_path="concurrent.txt", old_string="old", new_string="edit")
    if competitor == "patch":
        patch = create_apply_patch_tool(text_mutations=text_mutations_factory(root))
        other = patch.ainvoke({"input": "*** Begin Patch\n*** Update File: concurrent.txt\n@@\n-old\n+patch\n*** End Patch",
                              "explanation": "相同原文的竞争编辑"})
    else:
        config = Mock(spec=ConfigService)
        config.get_workspace_preview_max_bytes.return_value = 1048576
        config.get_workspace_preview_binary_sample_bytes.return_value = 8192
        service = WorkspaceService(config_service=config, workspace_root=root)
        other = service.update_file_content(path="concurrent.txt", content="web\n", expected_revision=version.removeprefix("sha256:"))
    first, second = await asyncio.gather(edit, other, return_exceptions=True)
    first = json.loads(first.content)
    if competitor == "patch":
        second = json.loads(second)
        assert sorted((first["status"], second["status"])) == ["error", "success"]
        assert next(item for item in (first, second) if item["status"] == "error")["code"] == "invalid_patch"
    elif first["status"] == "success":
        assert isinstance(second, WorkspaceFileConflictError)
    else:
        assert first["code"] == "invalid_patch" and not isinstance(second, Exception)
    assert path.read_bytes() in {b"edit\n", competitor.encode() + b"\n"}


async def test_exact_edit_ambiguity_and_replace_all_remain_explicit(write_tools):
    root, tools, runtime = write_tools
    path = root / "repeated.txt"
    path.write_bytes(b"same\r\nsame\r\n")
    ambiguous = await _invoke(tools, "edit_file", runtime, file_path="repeated.txt", old_string="same", new_string="new")
    assert ambiguous.status == "error" and path.read_bytes() == b"same\r\nsame\r\n"
    replaced = await _invoke(tools, "edit_file", runtime, file_path="repeated.txt", old_string="same", new_string="new", replace_all=True)
    assert replaced.status == "success" and path.read_bytes() == b"new\r\nnew\r\n"


@pytest.mark.parametrize("name,args", [("write_file", {"content": "new"}), ("edit_file", {"old_string": "old", "new_string": "new"})])
async def test_public_write_schema_needs_no_caller_version(write_tools, name, args):
    root, tools, runtime = write_tools
    assert "expected_version" not in tools[name].tool_call_schema.model_json_schema()["properties"]
    path = root / "no-version.txt"
    if name == "edit_file":
        path.write_text("old\n")
        await _read_file(tools, path.name, runtime)
        path.write_text("old\nexternal addition\n")
    result = await _invoke(tools, name, runtime, file_path=path.name, **args)
    assert result.status == "success", result.content
    assert path.read_text() == ("new" if name == "write_file" else "new\nexternal addition\n")


@pytest.mark.parametrize("tool_name", ["write_file", "edit_file", "apply_patch"])
async def test_all_text_tools_reject_same_write_permission_before_any_publication(text_mutations_factory,
    empty_workspace_scope, configure_filesystem_tools, tool_name,
):
    root = empty_workspace_scope[1]
    rules = [FilesystemPermission(operations=["write"], paths=["/blocked.txt"], mode="deny")]
    middleware = FilesystemMiddleware(backend=build_workspace_backend(root), _permissions=rules)
    configure_filesystem_tools(middleware, workspace_root=root)
    tools = {tool.name: tool for tool in middleware.tools}
    runtime = SimpleNamespace(tool_call_id="call_denied_text")
    blocked = root / "blocked.txt"
    if tool_name != "write_file":
        blocked.write_bytes(b"old\r\n")
    if tool_name == "apply_patch":
        result = json.loads(await create_apply_patch_tool(text_mutations=text_mutations_factory(root), permissions=rules).ainvoke({
            "input": "*** Begin Patch\n*** Add File: allowed.txt\n+new\n*** Update File: blocked.txt\n@@\n-old\n+new\n*** End Patch",
            "explanation": "整批必须受同一权限规则约束",
        }))
    else:
        arguments = {"content": "new"} if tool_name == "write_file" else {
            "old_string": "old", "new_string": "new",
        }
        result = json.loads((await _invoke(tools, tool_name, runtime, file_path="blocked.txt", **arguments)).content)
    assert result["status"] == "error" and result["code"] == "capability_denied", result
    assert result["effect"] == "not_executed" and result["retryable"] is False
    assert not (root / "allowed.txt").exists()
    if tool_name == "write_file":
        assert not blocked.exists()
    else:
        assert blocked.read_bytes() == b"old\r\n"
    assert not (root / ".bkyd/cache/text_mutations").exists()


@pytest.mark.parametrize("kind", ["relative", "absolute", "uri"])
@pytest.mark.parametrize("name", ["write_file", "edit_file"])
async def test_text_tool_never_reinterprets_workspace_root_as_child_file(write_tools, kind, name):
    root, tools, runtime = write_tools
    uri = resource_display_uri(scope="workspace", scope_id=read_workspace_id(root), kind="files", tail_segments=("root",))
    target = {"relative": ".", "absolute": str(root), "uri": uri}[kind]
    child = root / root.name
    if name == "edit_file":
        child.write_text("old")
    args = {"content": "new"} if name == "write_file" else {"old_string": "old", "new_string": "new"}
    result = json.loads((await _invoke(tools, name, runtime, file_path=target, **args)).content)
    assert result["effect"] == "not_executed" and result["code"] == "capability_denied"
    if name == "write_file":
        assert not child.exists()
    else:
        assert child.read_text() == "old"


@pytest.mark.parametrize("kind", ["relative", "absolute", "uri"])
@pytest.mark.parametrize("blocked", ["logical", "actual", "native"])
async def test_write_checks_directory_alias_and_real_path(
    empty_workspace_scope, configure_filesystem_tools, kind, blocked,
):
    root = empty_workspace_scope[1]
    (root / "real/nested").mkdir(parents=True)
    (root / "alias").symlink_to("real", target_is_directory=True)
    actual = root / "real/nested/note.txt"
    logical = "alias/nested/note.txt"
    uri = resource_display_uri(scope="workspace", scope_id=read_workspace_id(root), kind="files",
                               tail_segments=("root", "alias", "nested", "note.txt"))
    denied = {"logical": "/" + logical, "actual": "/real/nested/note.txt", "native": actual.as_posix()}[blocked]
    middleware = FilesystemMiddleware(backend=build_workspace_backend(root), _permissions=[
        FilesystemPermission(operations=["write"], paths=[denied], mode="deny")])
    configure_filesystem_tools(middleware, workspace_root=root)
    tools = {tool.name: tool for tool in middleware.tools}
    runtime = SimpleNamespace(tool_call_id="alias_write")
    target = {"relative": logical, "absolute": str(root / logical), "uri": uri}[kind]
    result = json.loads((await _invoke(tools, "write_file", runtime, file_path=target, content="new")).content)
    assert result["effect"] == "not_executed" and result["code"] == "capability_denied", result
    assert not actual.exists()


async def test_allowed_local_alias_preserves_file_uri_across_writers(write_tools, text_mutations_factory):
    root, tools, runtime = write_tools
    (root / "real").mkdir()
    (root / "alias").symlink_to("real", target_is_directory=True)
    uri = resource_display_uri(scope="workspace", scope_id=read_workspace_id(root), kind="files",
                               tail_segments=("root", "alias", "note.txt"))
    created = await _invoke(tools, "write_file", runtime, file_path="alias/note.txt", content="old")
    edited = await _invoke(tools, "edit_file", runtime, file_path=uri, old_string="old", new_string="new")
    patch = create_apply_patch_tool(text_mutations=text_mutations_factory(root))
    patched = await patch.ainvoke({"input": "*** Begin Patch\n*** Update File: alias/note.txt\n@@\n-new\n+final\n*** End Patch",
                                  "explanation": "沿同一目录入口编辑"})
    for receipt in (created.content, edited.content, patched):
        result = json.loads(receipt)
        assert result["effect"] == "completed" and result["files"][0]["path"] == uri
    assert (root / "real/note.txt").read_text() == "final"
