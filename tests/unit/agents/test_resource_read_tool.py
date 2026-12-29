"""真实 read_file 入口的统一文件 owner、媒体投影和读取预算。"""

from __future__ import annotations

import base64
import json
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware, FilesystemPermission
from PIL import Image

from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.workspace_backend import build_workspace_backend
from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.message import AttachmentRef
from app.services.infrastructure.attachment_content_service import (
    AttachmentContentService,
)


@pytest.fixture
def read_case(
    configure_filesystem_tools,
    empty_workspace_scope: tuple[str, Path],
):
    workspace = empty_workspace_scope[1]
    middleware = FilesystemMiddleware(backend=build_workspace_backend(workspace), tool_token_limit_before_evict=None)
    old_read = next(tool for tool in middleware.tools if tool.name == "read_file")

    def forbidden(*args, **kwargs):
        pytest.fail("普通 read_file 不得回到旧 DeepAgents 读取")

    async def forbidden_async(*args, **kwargs):
        pytest.fail("普通 read_file 不得回到旧 DeepAgents 读取")

    old_read.func, old_read.coroutine = forbidden, forbidden_async
    owner = configure_filesystem_tools(middleware, workspace_root=workspace)
    return workspace, owner, {tool.name: tool for tool in middleware.tools}


async def _read(tools, path: str, synchronous: bool, **limits):
    call = {"name": "read_file", "args": {
        "path": path, "runtime": SimpleNamespace(tool_call_id="call_resource_read"), **limits,
    }, "id": "call_resource_read", "type": "tool_call"}
    message = tools["read_file"].invoke(call) if synchronous else await tools["read_file"].ainvoke(call)
    assert message.tool_call_id == "call_resource_read"
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_three_read_inputs_share_fixed_owner_and_preserve_bytes(read_case, monkeypatch, tmp_path, synchronous):
    workspace, owner, tools = read_case
    target = workspace / "中文 %.txt"
    target.write_bytes(b"\xef\xbb\xbfline one\r\nline two\n")
    relay = tmp_path / "relay"
    relay.mkdir()
    (relay / target.name).write_text("RELAY DECOY")
    monkeypatch.chdir(relay)
    uri = owner.input_uri(target.name)
    qualified = resource_display_uri(
        scope="workspace", scope_id=load_or_create_workspace_id(workspace), kind="files",
        tail_segments=("root", target.name), gateway_authority=require_current_gateway_id("read_file"),
    )
    original = owner._file_paths.resolve
    resolved = []

    def observe(value, **kwargs):
        resolved.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(owner._file_paths, "resolve", observe)
    results = [await _read(tools, value, synchronous) for value in (target.name, str(target), uri, qualified)]
    assert resolved == [target.name, str(target)], "普通文件读取不应再通过根 URI 反查工作区"
    assert all(message.status == "success" for message in results)
    assert results[0] == results[1] == results[2] == results[3]
    assert "\ufeffline one\r" in results[0].content and "line two" in results[0].content
    assert results[0].additional_kwargs["resource_navigation"]["node"]["uri"] == uri
    assert "content_hash" not in results[0].additional_kwargs["resource_navigation"]
    assert "sha256:" not in results[0].content
    assert str(workspace) not in results[0].model_dump_json() and "RELAY DECOY" not in results[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_skill_ls_file_uris_read_without_source_or_activation_writes(read_case, synchronous):
    workspace, _, tools = read_case
    root = workspace / ".bkyd/skills/demo"
    (root / "references/scripts").mkdir(parents=True)
    names = ("中文 空格.txt", "%2e%2e.txt", ".hidden.txt")
    for name in names:
        (root / "references/scripts" / name).write_text("正文 " + name, encoding="utf-8")
    (root / "SKILL.md").write_text("Skill content only")
    uri = resource_display_uri(scope="workspace", scope_id=load_or_create_workspace_id(workspace),
                               kind="skills", tail_segments=("demo",))
    before = {str(path.relative_to(workspace)): path.read_bytes() for path in workspace.rglob("*") if path.is_file()}
    result = await _read(tools, uri + "/SKILL.md", synchronous)
    assert result.status == "success" and "Skill content only" in result.content
    for directory in ("references", "scripts"):
        listing = await tools["glob"].coroutine(path=uri, runtime=SimpleNamespace(tool_call_id="call_list"))
        uri = next(node["uri"] for node in json.loads(listing.content)["entries"] if node["uri"].endswith("/" + directory))
    listing = await tools["glob"].coroutine(path=uri, runtime=SimpleNamespace(tool_call_id="call_list"))
    contents = []
    for entry in json.loads(listing.content)["entries"]:
        result = await _read(tools, entry["uri"], synchronous)
        assert result.status == "success"
        assert result.additional_kwargs["resource_navigation"]["node"]["uri"] == entry["uri"]
        contents.append(result.content)
    assert all(any("正文 " + name in content for content in contents) for name in names)
    assert {str(path.relative_to(workspace)): path.read_bytes() for path in workspace.rglob("*") if path.is_file()} == before


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("extension,media_type", [
    *[(extension, "image") for extension in ("png", "jpeg", "jpg", "webp", "gif", "heic", "heif")],
    *[(extension, "audio") for extension in ("wav", "mp3", "aiff", "aac", "ogg", "flac")],
    *[(extension, "video") for extension in ("mp4", "mpeg", "mov", "avi", "flv", "mpg", "webm", "wmv", "3gpp")],
    *[(extension, "file") for extension in ("pdf", "ppt", "pptx")],
])
async def test_existing_media_set_is_complete_not_utf8_decoded(read_case, synchronous, extension, media_type):
    workspace, owner, tools = read_case
    name = f"中文 %.{extension.upper()}"
    raw = b"\x89\xff\x00\x80media original"
    if media_type == "image":
        with BytesIO() as buffer:
            Image.new("RGB", (80, 60), "red").save(buffer, format="PNG")
            raw = buffer.getvalue()
    (workspace / name).write_bytes(raw)
    result = await _read(tools, owner.input_uri(name), synchronous)
    assert result.status == "success", result.content
    if media_type == "image":
        text, block = result.content_blocks
        assert text["type"] == "text" and owner.input_uri(name) in text["text"]
        assert block["mime_type"] == "image/webp"
        with Image.open(BytesIO(base64.b64decode(block["base64"]))) as preview:
            assert preview.size == (80, 60)
    else:
        block, = result.content_blocks
        assert base64.b64decode(block["base64"]) == raw
    assert block["type"] == media_type
    assert block["mime_type"]
    assert result.additional_kwargs["read_file_path"] == owner.input_uri(name)
    assert result.additional_kwargs["resource_navigation"]["truncated"] is False
    assert "content_hash" not in result.additional_kwargs["resource_navigation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("vision", [False, True])
async def test_real_read_image_result_keeps_provider_projection(read_case, synchronous, vision, provider_with_direct_network):
    workspace, owner, tools = read_case
    with BytesIO() as buffer:
        Image.new("RGB", (80, 60), "red").save(buffer, format="PNG")
        raw = buffer.getvalue()
    (workspace / "image %.png").write_bytes(raw)
    uri = owner.input_uri("image %.png")
    result = await _read(tools, uri, synchronous)
    original = result.model_copy(deep=True)
    model = BackyardLiteLLMChatModel(model="openai/test-model", api_key="test-key",
        api_base="https://example.com/v1", provider_id="read-projection", image_input_replay=vision,
        **provider_with_direct_network)
    messages = model._convert_messages_to_dicts([result])
    wire = messages[0]
    assert wire["role"] == "tool" and wire["tool_call_id"] == result.tool_call_id
    if vision:
        tool, media = messages
        assert uri in str(tool["content"])
        assert media["role"] == "user"
        source, image = media["content"]
        assert source["type"] == "text" and result.tool_call_id in source["text"]
        assert image == {
            "type": "image_url",
            "image_url": {"url": "data:image/webp;base64," + result.content_blocks[1]["base64"]},
        }
    else:
        assert len(messages) == 1
        assert all(block["type"] == "text" for block in wire["content"])
        assert any(uri in block["text"] for block in wire["content"])
    assert result == original


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_image_attachment_and_read_file_share_model_preview(read_case, synchronous):
    workspace, _, tools = read_case
    path = workspace / "large.png"
    with Image.new("RGB", (3000, 2000), "red") as image:
        image.save(path)
    original = path.read_bytes()
    result = await _read(tools, path.name, synchronous)
    assert result.status == "success", result.content
    _, block = result.content_blocks
    service = AttachmentContentService(workspace_root=workspace)
    attachment_preview = service.image_preview_data_url(AttachmentRef(file_id=path.name, content_type="image/png"))
    assert attachment_preview == "data:image/webp;base64," + block["base64"]
    with Image.open(BytesIO(base64.b64decode(block["base64"]))) as image:
        assert max(image.size) <= 2048 and image.width * image.height <= 2_500_000
    assert path.read_bytes() == original
    assert "content_hash" not in result.additional_kwargs["resource_navigation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_invalid_image_is_a_failed_tool_result(read_case, synchronous):
    workspace, _, tools = read_case
    (workspace / "invalid.png").write_bytes(b"not an image")
    result = await _read(tools, "invalid.png", synchronous)
    assert result.status == "error" and not isinstance(result.content, list)


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_read_ranges_encoding_and_media_budgets_fail_honestly(read_case, synchronous):
    workspace, _, tools = read_case
    (workspace / "text.txt").write_text("first\nsecond\nthird\n")
    result = await _read(tools, "text.txt", synchronous, line_offset=2, max_lines=1)
    assert "2\tsecond" in result.content and "first" not in result.content and "third" not in result.content
    assert result.additional_kwargs["resource_navigation"]["truncation_reason"] == "line_limit"
    assert "sha256:" not in result.content
    result = await _read(tools, "text.txt", synchronous, max_bytes=3)
    assert "content_hash" not in result.additional_kwargs["resource_navigation"]
    assert "sha256:" not in result.content
    result = await _read(tools, "text.txt", synchronous, line_offset=2, max_bytes=3)
    assert result.status == "error" and json.loads(result.content)["reason"] == "file_byte_limit"
    result = await _read(tools, "text.txt", synchronous, line_offset=5)
    assert result.status == "error" and json.loads(result.content)["reason"] == "invalid_range"
    (workspace / "text.txt").write_bytes(b"\xff")
    result = await _read(tools, "text.txt", synchronous)
    assert result.status == "error" and json.loads(result.content)["code"] == "invalid_encoding"
    (workspace / "media.png").write_bytes(b"\xff" * 3000)
    for limits, reason in (({"max_bytes": 3}, "file_byte_limit"), ({"max_response_bytes": 1024}, "response_byte_limit")):
        result = await _read(tools, "media.png", synchronous, **limits)
        assert result.status == "error" and json.loads(result.content)["reason"] == reason
        assert not isinstance(result.content, list)


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_formatted_read_result_has_total_byte_and_time_budget(read_case, monkeypatch, synchronous):
    workspace, owner, tools = read_case
    (workspace / "text.txt").write_text('"\\中文\n' * 1000)
    result = await _read(tools, "text.txt", synchronous, max_response_bytes=2048)
    assert result.status == "success" and len(result.model_dump_json().encode()) <= 2048
    assert result.additional_kwargs["resource_navigation"]["truncation_reason"] == "response_byte_limit"
    assert "已截断" in result.content
    assert "sha256:" not in result.content
    original = owner.input_uri

    def slow(value):
        time.sleep(0.02)
        return original(value)

    monkeypatch.setattr(owner, "input_uri", slow)
    result = await _read(tools, "text.txt", synchronous, timeout_ms=1)
    assert result.status == "error" and json.loads(result.content)["reason"] == "deadline"


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_read_directory_guides_to_file_without_changing_error_code(read_case, synchronous):
    workspace, owner, tools = read_case
    (workspace / "examples").mkdir()
    for path in (".", owner.input_uri("examples")):
        result = await _read(tools, path, synchronous)
        assert result.status == "error"
        detail = json.loads(result.content)
        assert detail["owner"] == "resource_uri_resolver" and detail["code"] == "capability_denied"
        assert "目标是目录" in detail["message"] and "选择具体文件" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_read_includes_dot_directory_and_alias_but_rejects_escaping_symlink(read_case, tmp_path, synchronous):
    workspace, owner, tools = read_case
    private = workspace / ".bkyd/private.txt"
    private.write_text("PRIVATE CONTENT")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE CONTENT")
    (workspace / "alias.txt").symlink_to(private)
    (workspace / "escape.txt").symlink_to(outside)
    uri = owner.input_uri(".")
    for path in (".bkyd/private.txt", "alias.txt", uri + "/.bkyd/private.txt"):
        result = await _read(tools, path, synchronous)
        assert result.status == "success" and "PRIVATE CONTENT" in result.content
    for path in ("escape.txt", uri + "/escape.txt"):
        result = await _read(tools, path, synchronous)
        assert result.status == "error" and json.loads(result.content)["code"] == "capability_denied"
        assert "PRIVATE CONTENT" not in result.content and "OUTSIDE CONTENT" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("native", [False, True])
async def test_existing_workspace_read_permission_applies_to_all_three_inputs(
    native,
    configure_filesystem_tools,
    empty_workspace_scope: tuple[str, Path],
    synchronous,
):
    workspace = empty_workspace_scope[1]
    (workspace / "secret.txt").write_text("DO NOT READ")
    denied = (workspace / "secret.txt").as_posix() if native else "/secret.txt"
    middleware = FilesystemMiddleware(backend=build_workspace_backend(workspace),
        _permissions=[FilesystemPermission(operations=["read"], paths=[denied], mode="deny")])
    owner = configure_filesystem_tools(middleware, workspace_root=workspace)
    tools = {tool.name: tool for tool in middleware.tools}
    (workspace / "alias.txt").symlink_to(workspace / "secret.txt")
    for path in ("secret.txt", str(workspace / "secret.txt"), owner.input_uri("secret.txt"),
                 "alias.txt", str(workspace / "alias.txt"), owner.input_uri(".") + "/alias.txt"):
        result = await _read(tools, path, synchronous)
        assert result.status == "error" and json.loads(result.content)["code"] == "capability_denied"
        assert "DO NOT READ" not in result.content


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("name", ["glob", "read_file", "grep"])
@pytest.mark.parametrize("uri,code", [
    ("file:///private/native-uri-marker/secret", "unknown_scheme"),
    ("backyard://workspace/root/resources/files/root/x?path=/native-uri-marker", "query_rejected"),
    ("backyard://workspace/root/resources/files/root/native-uri-marker%2Fsecret", "invalid_character"),
    (r"backyard://workspace/root/resources/files/root/native-uri-marker\secret", "backslash_rejected"),
])
async def test_file_tool_grammar_error_preserves_code_without_input(read_case, synchronous, name, uri, code):
    workspace, _, tools = read_case
    before = {path.relative_to(workspace): path.read_bytes() for path in workspace.rglob("*") if path.is_file()}
    arguments = {"path": uri, "runtime": SimpleNamespace(tool_call_id="uri-grammar-error")}
    if name in {"glob", "grep"}:
        arguments["pattern"] = "needle"
    call = {"name": name, "args": arguments, "id": "uri-grammar-error", "type": "tool_call"}
    message = tools[name].invoke(call) if synchronous else await tools[name].ainvoke(call)
    assert message.status == "error" and message.tool_call_id == "uri-grammar-error"
    body = json.loads(message.content)
    assert body["owner"] == "resource_uri_grammar" and body["code"] == code
    assert body["message"] and "native-uri-marker" not in message.model_dump_json()
    assert {path.relative_to(workspace): path.read_bytes() for path in workspace.rglob("*") if path.is_file()} == before
