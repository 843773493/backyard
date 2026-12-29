"""远端文本修改只消费目标观察；传输丢响应不能伪报未执行。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.hashing import sha256_hex
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.text_mutation import (
    CreateText,
    EditText,
    PatchText,
    TextMutationRequest,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.workspace_files.gateway_text_mutation import (
    GatewayTextMutation,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)

SOURCE = "gateway_0123456789abcdef0123456789abcdef"
TARGET = "gateway_123456789abcdef0123456789abcdef0"


async def test_create_edit_and_patch_use_ordinary_dot_directory(transfer_case):
    case = transfer_case
    private = case.source / ".bkyd/private-original.txt"
    private.write_text("before\n", encoding="utf-8")
    requests = [
        CreateText(target=".bkyd/created.txt", content="created"),
        EditText(target=".bkyd/private-original.txt", old_string="before", new_string="edited"),
        PatchText(target=".", input="*** Begin Patch\n*** Update File: .bkyd/private-original.txt\n@@\n-edited\n+patched\n*** End Patch",
                  explanation=""),
    ]
    for request in requests:
        assert case.owner.execute(request)["status"] == "success"
    assert private.read_text(encoding="utf-8") == "patched\n"
    assert (case.source / ".bkyd/created.txt").read_text(encoding="utf-8") == "created"


@dataclass
class TransferCase:
    source: Path
    target: Path
    owner: WorkspaceTextMutationOwner
    target_owner: WorkspaceTextMutationOwner
    requests: list[httpx.Request]
    target_uri: str
    lose_response: bool = False
    wrong_owner: bool = False
    malformed_response: bool = False
    invalid_address: str | None = None


@pytest.fixture
async def transfer_case(tmp_path, text_mutations_factory):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    source_id, target_id = load_or_create_workspace_id(source), load_or_create_workspace_id(target)
    def respond(request):
        case.requests.append(request)
        payload = json.loads(request.content)
        assert payload["operation"] == "file_write"
        assert payload["mutation_target"] == payload["body"]["mutation_target"]
        assert payload["body"]["source_workspace_id"] == source_id
        assert payload["body"]["source_gateway_id"] == SOURCE
        assert request.headers["X-Local-Token"] == "local-secret"
        assert request.headers["X-Request-ID"] == "req-text-owner"
        mutation = TextMutationRequest.model_validate(payload["body"]["mutation"])
        token = set_current_gateway_id(TARGET)
        try:
            result = case.target_owner.execute_transfer(mutation).model_dump(mode="json", exclude_none=True)
        finally:
            reset_current_gateway_id(token)
        if case.lose_response:
            raise httpx.ReadTimeout("目标已执行，响应丢失", request=request)
        if case.wrong_owner:
            result["receipt"]["files"][0]["path"] = resource_display_uri(
                scope="workspace", scope_id=source_id, kind="files", tail_segments=("root", "file.txt"))
        if case.invalid_address == "target":
            result["receipt"]["target"] = str(case.target / "file.txt")
        elif case.invalid_address == "path":
            result["receipt"]["files"][0]["path"] = str(case.target / "file.txt")
        elif case.invalid_address == "missing_file":
            result["receipt"]["files"] = []
        return httpx.Response(200, headers={"X-Request-ID": "req-text-owner"},
                              json=[] if case.malformed_response else {"code": 0, "data": result, "request_id": "req-text-owner"})

    requests = GatewayRequests(GatewayTransportConnection(gateway_url="http://gateway.test"),
                               httpx.AsyncClient(transport=httpx.MockTransport(respond)), lambda: "local-secret")
    requests.bind_workspace_loop()
    gateway = GatewayTextMutation(workspace_id=source_id, requests=requests)
    case = TransferCase(source, target, WorkspaceTextMutationOwner(
        paths=WorkspaceFilePaths(workspace=source, workspace_id=source_id, bindings=None), gateway=gateway),
        text_mutations_factory(target), [], resource_display_uri(scope="workspace", scope_id=target_id, kind="files",
            tail_segments=("root",), gateway_authority=TARGET))
    gateway_token, request_token = set_current_gateway_id(SOURCE), set_current_request_id("req-text-owner")
    try:
        yield case
    finally:
        await requests.client.aclose()
        reset_current_gateway_id(gateway_token)
        reset_current_request_id(request_token)


@pytest.mark.parametrize("operation", ["create", "edit", "patch"])
async def test_remote_commands_publish_at_target_and_return_target_receipt(transfer_case, operation):
    case = transfer_case
    (case.source / "file.txt").write_bytes(b"SOURCE DECOY")
    raw = b"\xef\xbb\xbfTARGET old\r\n"
    if operation != "create":
        (case.target / "file.txt").write_bytes(raw)
    if operation == "create":
        command = CreateText(target=case.target_uri + "/file.txt", content="TARGET new\r\n")
        expected = b"TARGET new\r\n"
    elif operation == "edit":
        command = EditText(target=case.target_uri + "/file.txt", old_string="old", new_string="new")
        expected = raw.replace(b"old", b"new")
    else:
        command = PatchText(target=case.target_uri,
            input="*** Begin Patch\n*** Update File: file.txt\n@@\n-\ufeffTARGET old\n+\ufeffTARGET new\n*** End Patch",
            explanation="远端原字节版本")
        expected = raw.replace(b"old", b"new")
    authorized = []
    receipt = await case.owner.execute_async(command, authorize=lambda uri, path: authorized.append((uri, path)))
    assert receipt["effect"] == "completed" and receipt["status"] == "success", receipt
    assert (case.target / "file.txt").read_bytes() == expected
    assert (case.source / "file.txt").read_bytes() == b"SOURCE DECOY"
    assert authorized == [(case.target_uri + "/file.txt", None)]
    assert receipt["files"][0]["content_hash"] == "sha256:" + sha256_hex(expected)
    assert receipt["files"][0]["path"] == case.target_uri + "/file.txt"
    assert not (case.source / ".bkyd/cache/text_mutations").exists()
    assert not (case.target / ".bkyd/cache/text_mutations").exists()
    assert str(case.source) not in json.dumps(receipt) and str(case.target) not in json.dumps(receipt)


@pytest.mark.parametrize("failure", ["lost_response", "wrong_owner", "malformed_response", "target", "path", "missing_file"])
async def test_after_dispatch_failure_is_unknown_without_invented_diff_or_replay(transfer_case, failure):
    case = transfer_case
    case.lose_response, case.wrong_owner = failure == "lost_response", failure == "wrong_owner"
    case.malformed_response = failure == "malformed_response"
    case.invalid_address = failure if failure in {"target", "path", "missing_file"} else None
    (case.source / "file.txt").write_bytes(b"SOURCE DECOY")
    receipt = await case.owner.execute_async(CreateText(target=case.target_uri + "/file.txt", content="target published"))
    assert receipt["status"] == "error" and receipt["effect"] == "unknown" and receipt["retryable"] is False
    assert len(case.requests) == 1
    assert (case.target / "file.txt").read_bytes() == b"target published"
    assert (case.source / "file.txt").read_bytes() == b"SOURCE DECOY"
    assert receipt["target"] == receipt["files"][0]["path"] == case.target_uri + "/file.txt"
    assert receipt["files"][0]["state"] == "unknown"
    assert str(case.target) not in json.dumps(receipt)


async def test_source_permission_denial_precedes_transport_and_target_publication(transfer_case):
    case = transfer_case
    def deny(_uri, _path):
        raise PermissionError("工具规则拒绝")
    with pytest.raises(PermissionError, match="工具规则拒绝"):
        await case.owner.execute_async(CreateText(target=case.target_uri + "/file.txt", content="denied"), authorize=deny)
    assert case.requests == [] and not (case.target / "file.txt").exists()


async def test_target_receipt_budget_does_not_include_file_contents(transfer_case):
    case = transfer_case
    token = set_current_gateway_id(TARGET)
    try:
        transfer = case.target_owner.execute_transfer(TextMutationRequest.from_command(
            CreateText(target=case.target_uri + "/file.txt", content="large" * 2048), max_response_bytes=4096))
    finally:
        reset_current_gateway_id(token)
    assert transfer.receipt.effect == "completed"
    assert (case.target / "file.txt").read_text() == "large" * 2048


@pytest.mark.parametrize("operation", ["create", "patch", "move"])
async def test_remote_write_rejects_redirect_before_any_publication(transfer_case, operation):
    case = transfer_case
    (case.target / "real/nested").mkdir(parents=True)
    (case.target / "alias").symlink_to("real", target_is_directory=True)
    (case.target / "source.txt").write_text("old")
    if operation == "create":
        command = CreateText(target=case.target_uri + "/alias/nested/note.txt", content="new")
    else:
        edit = ("*** Add File: alias/nested/note.txt\n+new" if operation == "patch" else
                "*** Update File: source.txt\n*** Move to: alias/nested/note.txt\n@@\n-old\n+new")
        command = PatchText(target=case.target_uri, explanation="只允许声明的路径",
            input=f"*** Begin Patch\n*** Add File: first.txt\n+ok\n{edit}\n*** End Patch")
    result = await case.owner.execute_async(command)
    assert result["effect"] == "not_executed" and result["code"] == "capability_denied", result
    assert not (case.target / "real/nested/note.txt").exists() and not (case.target / "first.txt").exists()
    assert (case.target / "source.txt").read_text() == "old"


async def test_transfer_only_authorizes_and_accounts_for_parsed_patch_sections(transfer_case):
    case = transfer_case
    command = PatchText(target=case.target_uri, explanation="按补丁边界结算",
        input="*** Begin Patch\n*** Add File: note.txt\n+ok\n*** End Patch\n*** Add File: extra.txt\n+extra")
    declared = []
    result = await case.owner.execute_async(command, authorize=lambda uri, _: declared.append(uri))
    assert declared == [case.target_uri + "/note.txt"]
    assert result["effect"] == "completed" and [item["path"] for item in result["files"]] == declared
    assert not (case.target / "extra.txt").exists()


@pytest.mark.parametrize("operation", ["edit", "patch"])
async def test_transfer_rejects_canonical_name_drift_before_publication(transfer_case, monkeypatch, operation):
    case = transfer_case
    (case.target / "Docs").mkdir()
    note = case.target / "Docs/note.txt"
    note.write_text("old")
    resolve = WorkspaceFilePaths.resolve

    def resolve_case(self, value, **kwargs):
        # 模拟大小写不敏感的目标机返回磁盘现存拼写。
        return resolve(self, value.replace("/docs", "/Docs"), **kwargs)

    monkeypatch.setattr(WorkspaceFilePaths, "resolve", resolve_case)
    if operation == "edit":
        command = EditText(target=case.target_uri + "/docs/note.txt", old_string="old", new_string="new")
    else:
        command = PatchText(target=case.target_uri + "/docs", explanation="核验目标目录",
                            input="*** Begin Patch\n*** Add File: extra.txt\n+new\n*** End Patch")
    result = await case.owner.execute_async(command)
    assert result["effect"] == "not_executed" and result["code"] == "capability_denied", result
    assert note.read_text() == "old" and not (note.parent / "extra.txt").exists()


async def test_remote_patch_rejects_root_filename_before_transport(transfer_case):
    case = transfer_case
    command = PatchText(target=case.target_uri, explanation="只接受文件",
                        input="*** Begin Patch\n*** Add File: .\n+bad\n*** End Patch")
    with pytest.raises(ValueError, match="相对"):
        await case.owner.execute_async(command)
    assert not case.requests


@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生文件名允许冒号")
async def test_patch_recognizes_scheme_only_at_start_of_path(transfer_case):
    case = transfer_case
    for owner, target in ((case.source, "."), (case.target, case.target_uri)):
        command = PatchText(target=target, explanation="普通相对文件名",
                            input="*** Begin Patch\n*** Add File: ./build://debug/test.txt\n+ok\n*** End Patch")
        result = await case.owner.execute_async(command)
        assert result["effect"] == "completed", result
        assert result["files"][0]["path"].endswith("/build%3A/debug/test.txt")
        assert (owner / "build:/debug/test.txt").read_text() == "ok"
