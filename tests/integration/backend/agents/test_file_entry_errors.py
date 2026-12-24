"""真实文件 HTTP 入口区分目标路径与上传相对文件名，并保留拒绝的无副作用合同。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import zipfile
from contextlib import closing
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.core.resource_uri import resource_display_uri
from app.services.infrastructure.file_transfers.up2k import wire_chunk_hash
from app.services.infrastructure.workspace_files.sending import source_version
from app.services.infrastructure.workspace_files.store import digest
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    CommunicationCase,
    FederatedCommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - fixture 按当前文件隔离
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - fixture 按当前文件隔离
)

TRANSFER = "/api/v1/workspace/files/transfers"


def upload_manifest(*entries: tuple[str, bytes]) -> dict[str, object]:
    return {"client_id": uuid4().hex, "files": [
        {"path": relative, "size": len(content), "hashes": [wire_chunk_hash(content)]}
        for relative, content in entries
    ]}


async def entry_intent(client: httpx.AsyncClient, target: str) -> dict[str, object]:
    listing = await client.get("/api/v1/workspace/files", params={"path": target})
    assert listing.status_code == 200, listing.text
    data = listing.json()["data"]
    return {"client_operation_id": "op_" + uuid4().hex, "client_sequence": 1,
            "directory_key": data["directory_key"], "expected_directory_revision": data["directory_revision"]}


@pytest.mark.asyncio
async def test_invalid_file_entry_names_never_echo_native_input_or_publish_an_operation(
    communication_case: CommunicationCase,
    request: pytest.FixtureRequest,
) -> None:
    root = communication_case.workspace
    target = root / "file-entry-errors"
    target.mkdir()
    client = communication_case.client
    client.headers.update({"X-Backyard-Target-Gateway-Id": communication_case.gateway_id,
                           "X-Backyard-Workspace-Id": communication_case.backend.workspace_id})
    invalid_uploads = (
        str(root.parent / "private-entry-marker/file.txt"), "private-entry-marker/",
        "private-entry-marker//file.txt", r"C:\private-entry-marker\file.txt",
        r"C:private-entry-marker.txt", r"\\private-entry-marker\share\file.txt",
        "../private-entry-marker/file.txt", "private-entry-marker/./file.txt",
        "private-entry-marker/../file.txt", "private-entry-marker\x00.txt", ".", "",
    )
    invalid_names = (invalid_uploads[0], invalid_uploads[3], invalid_uploads[5],
                     " private-entry-marker ", "private-entry-marker\x00.txt")
    evidence = []
    operation_ids = []
    for kind, invalids in (("upload", invalid_uploads), ("create", invalid_names)):
        for invalid in invalids:
            command = await entry_intent(client, target.name)
            operation_ids.append(command["client_operation_id"])
            if kind == "upload":
                response = await client.post(TRANSFER, params={"path": str(target)},
                    json={**upload_manifest(("first.txt", b"first"), (invalid, b"invalid")), "intent": command})
            else:
                response = await client.post("/api/v1/workspace/files/entries", params={"path": str(target)},
                    json={"name": invalid, "kind": "file", "intent": command})
            assert response.status_code == 400, response.text
            assert response.headers["X-Request-ID"]
            assert "文件" in response.json()["detail"]
            assert "private-entry-marker" not in response.text and str(root) not in response.text
            assert list(target.iterdir()) == []
            evidence.append({"kind": kind, "response": response.json()})
    staging = root / ".bkyd/navigation/workspace-up2k"
    assert not staging.exists() or list(staging.iterdir()) == []
    with closing(sqlite3.connect(f"{(root / '.bkyd/navigation/workspace-files.sqlite').as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM operations WHERE operation_id IN (" +
                          ",".join("?" for _ in operation_ids) + ")", operation_ids).fetchone()[0] == 0
    assert not (root.parent / "private-entry-marker").exists()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (context.artifacts_dir / "file-entry-rejections.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_upload_target_accepts_native_paths_and_uri_while_names_remain_relative(
    communication_case: CommunicationCase,
    request: pytest.FixtureRequest,
) -> None:
    root = communication_case.workspace
    target = root / "upload-target-contract"
    target.mkdir()
    client = communication_case.client
    client.headers.update({"X-Backyard-Target-Gateway-Id": communication_case.gateway_id,
                           "X-Backyard-Workspace-Id": communication_case.backend.workspace_id})
    reference = await client.post("/api/v1/workspace/files/references", json={"paths": [str(target)]})
    assert reference.status_code == 200, reference.text
    uri, = reference.json()["data"]["uris"]
    evidence = []
    for index, destination in enumerate((target.name, str(target), uri)):
        command = await entry_intent(client, destination)
        relative = f"嵌套 目录/文件{index}.txt"
        content = f"第{index}份\r\n原始正文\n".encode()
        claim = upload_manifest((relative.replace("/", "\\"), content))
        response = await client.post(TRANSFER, params={"path": destination}, json={**claim, "intent": command})
        assert response.status_code == 202, response.text
        accepted = response.json()["data"]
        assert accepted["operation_id"] == command["client_operation_id"]
        assert str(root) not in response.text
        url = f"{TRANSFER}/{accepted['operation_id']}"
        claimed = await client.post(f"{url}/claim", json=claim)
        assert claimed.status_code == 200, claimed.text
        headers = {"X-Backyard-Upload-Sender": claimed.json()["data"]["sender"]}
        handshake = await client.post(f"{url}/parts/0/handshake", headers=headers)
        assert handshake.status_code == 200, handshake.text
        chunk_hash, = handshake.json()["data"]["missing"]
        assert chunk_hash == wire_chunk_hash(content)
        uploaded = await client.post(f"{url}/parts/0/chunk", content=content,
                                     headers={**headers, "X-Backyard-Upload-Hash": chunk_hash})
        assert uploaded.status_code == 200, uploaded.text
        ready = await client.post(f"{url}/complete", headers=headers)
        assert ready.status_code == 200, ready.text
        for _ in range(200):
            status = await client.get("/api/v1/workspace/files/operations", params={
                "operation_id": command["client_operation_id"],
                "expected_workspace_id": command["directory_key"]["workspace_id"],
            })
            assert status.status_code == 200, status.text
            operation, = status.json()["data"]["operations"]
            if operation["state"] not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
        assert operation["state"] == "committed" and operation["effect"] == "complete"
        assert str(root) not in status.text
        assert (target / relative).read_bytes() == content
        evidence.append({"accepted": response.json(), "terminal": status.json()})
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (context.artifacts_dir / "file-upload-targets.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [{"trace": True}], indirect=True)
async def test_agent_transfer_registers_same_file_owner_and_preserves_native_download_target(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    (case.workspace / "destination").mkdir()
    source = case.workspace / "agent.txt"
    source.write_bytes("Agent 文件内容\n".encode())
    session_id = await create_session(case.client, "Agent 文件传输")

    def reference(*parts: str) -> str:
        return resource_display_uri(scope="workspace", scope_id=case.backend.workspace_id, kind="files",
                                    tail_segments=("root", *parts), gateway_authority=case.gateway_id)

    calls = await case.plan(session_id, [
        _tool("workspace_file_transfer", {"action": "start", "source": reference("agent.txt"),
                                         "target": reference("destination")}, "call_file_start"),
        _tool("workspace_file_transfer", {"action": "request_download", "target": reference("agent.txt")},
              "call_file_download"),
        {"content": "文件工具执行完毕。"},
    ])
    response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
        "message": {"content": "复制文件并给出原文件的下载链接。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    receipt = json.loads(case.tool_result(session_id, calls[0] + ":tool-call:call_file_start")["content"])
    handoff = json.loads(case.tool_result(session_id, calls[1] + ":tool-call:call_file_download")["content"])
    assert receipt["state"] in {"queued", "running", "committed"}, receipt
    assert handoff["state"] == "awaiting_user_confirmation", handoff
    assert handoff["download"] == {
        "path": reference("agent.txt"),
        "name": "agent.txt", "gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
    }
    assert "url" not in handoff

    headers = {"X-Backyard-Workspace-Id": case.backend.workspace_id, "X-Backyard-Target-Gateway-Id": case.gateway_id}
    history_path = f"/api/v1/sessions/{session_id}/history"
    tail = await case.client.post(history_path, json={"direction": "tail"}, headers=headers)
    tail.raise_for_status()
    history = tail.json()["data"]
    outline = await case.client.post(history_path, json={
        "turn_ids": [history["items"][0]["turn_id"]], "include": ["activity_outline"],
        **{key: history[key] for key in ("source_view_id", "source_view_revision")},
    }, headers=headers)
    outline.raise_for_status()
    results = [part for part in outline.json()["data"]["items"][0]["response_items"] if part["kind"] == "tool_result"]
    assert [json.loads(part["text"]) for part in results if part["text"]] == [handoff]

    async with asyncio.timeout(10):
        while True:
            result = await case.client.get(TRANSFER + "/" + receipt["operation_id"], headers=headers)
            assert result.status_code == 200, result.text
            published = result.json()["data"]
            if published["state"] not in {"queued", "running"}:
                break
            await asyncio.sleep(0.03)
    assert published["state"] == "committed", published
    assert (case.workspace / "destination/agent.txt").read_bytes() == source.read_bytes()
    bound_download = await case.client.get(
        "/api/gateway/files/download-binding", params={"path": handoff["download"]["path"]}, headers=headers,
    )
    assert bound_download.status_code == 200, bound_download.text
    partial = await case.client.get(bound_download.json()["data"]["url"], headers={"Range": "bytes=0-4"})
    assert partial.status_code == 206, partial.text
    assert partial.headers["Content-Range"] == f"bytes 0-4/{source.stat().st_size}"
    assert partial.content == source.read_bytes()[:5]
    binding = await case.client.get("/api/gateway/files/download-binding",
                                    params={"path": "destination"}, headers=headers)
    assert binding.status_code == 200, binding.text
    archive = await case.client.get(binding.json()["data"]["url"])
    assert archive.status_code == 200, archive.text
    assert "destination.zip" in archive.headers["Content-Disposition"]
    with zipfile.ZipFile(BytesIO(archive.content)) as members:
        assert members.read("destination/agent.txt") == source.read_bytes()
    case.record("agent-file-transfer", {"accepted": receipt, "published": published,
                "download": handoff["state"], "range": partial.headers["Content-Range"], "archive": "destination.zip"})


@pytest.mark.asyncio
async def test_agent_transfer_retries_original_target_uri(communication_triad: FederatedCommunicationCase) -> None:
    case = communication_triad
    origin, target = case.nodes["a"], case.nodes["b"]
    source = origin.workspace / "agent.txt"
    source.write_bytes(b"source file bytes")
    destination = target.workspace / "destination"
    destination.mkdir()
    conflict = destination / source.name
    source_uri = resource_display_uri(
        scope="workspace", scope_id=origin.workspace_id, kind="files",
        tail_segments=("root", source.name), gateway_authority=origin.gateway_id,
    )
    destination_uri = resource_display_uri(
        scope="workspace", scope_id=target.workspace_id, kind="files",
        tail_segments=("root", destination.name), gateway_authority=target.gateway_id,
    )
    session = await create_session(origin.client, "联邦 Agent 文件重试")

    async def call(action: str, **kwargs) -> dict:
        tool_call_id = "call_file_" + action
        planned = await case.plan(origin, session, [
            _tool("workspace_file_transfer", {"action": action, "target": destination_uri, **kwargs}, tool_call_id),
            {"content": "文件操作已返回。"},
        ])
        response = await origin.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": action},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        await _completed(origin.client, response.raise_for_status().json()["data"]["job_id"])
        result = case.tool_result(session, planned[0] + ":tool-call:" + tool_call_id)
        return json.loads(result["content"])

    # 在真实接收方持久登记服务器源，让测试控制同名文件出现的时机。
    headers = {"X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Workspace-Id": target.workspace_id}
    listed = (await target.client.get("/api/v1/workspace/files", params={"path": destination.name})).raise_for_status().json()["data"]
    operation_id = "op_" + uuid4().hex
    upload = upload_manifest((source.name, source.read_bytes()))
    operation = f"{TRANSFER}/{operation_id}"

    async def post(path: str, *, extra_headers: dict | None = None, **kwargs) -> dict:
        reply = await origin.client.post(path, headers={**headers, **(extra_headers or {})}, **kwargs)
        return reply.raise_for_status().json()["data"]

    accepted = await post(TRANSFER, params={"path": destination.name}, json={
        **upload, "intent": {"client_operation_id": operation_id, "client_sequence": 1,
                             "directory_key": listed["directory_key"], "expected_directory_revision": listed["directory_revision"]},
        "server_source": source_uri, "source_version": digest([(".", source_version(source.stat()))]),
    })
    assert accepted["state"] == "receiving"
    sender = {"X-Backyard-Upload-Sender": (await post(operation + "/claim", json=upload))["sender"]}
    part = operation + "/parts/0/"
    missing, = (await post(part + "handshake", extra_headers=sender))["missing"]
    await post(part + "chunk", extra_headers={**sender, "X-Backyard-Upload-Hash": missing}, content=source.read_bytes())
    conflict.write_bytes(b"existing target")
    await post(operation + "/complete", extra_headers=sender)

    async def settled() -> dict:
        async with asyncio.timeout(25):
            while True:
                response = await origin.client.get(operation, headers=headers)
                assert response.status_code == 200, response.text
                result = response.json()["data"]
                if result["state"] in {"committed", "rejected", "cancelled"}:
                    return result
                await asyncio.sleep(0.1)

    rejected = await settled()
    assert rejected["state"] == "rejected", rejected
    status = await call("status", operation_id=operation_id)
    entry, = status["items"]
    assert entry["path"] == f"{destination_uri}/{source.name}"
    assert conflict.read_bytes() == b"existing target"
    conflict.unlink()
    retried = await call("retry", operation_id=operation_id, retry_path=entry["path"])
    assert retried["operation_id"] == operation_id
    assert (await settled())["state"] == "committed"
    assert conflict.read_bytes() == source.read_bytes()
