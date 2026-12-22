"""经真实 Gateway、Backend 和接收进程验证恢复证明与排他发布。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import select
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4

import commentjson
import httpx
import psutil
import pytest

from app.core.resource_uri import resource_display_uri
from app.services.infrastructure.file_transfers.up2k import wire_chunk_hash
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import create_session
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import ensure_local_port_available

TRANSFER = "/api/v1/workspace/files/transfers"
CHUNKS = (b"a" * 2**20, b"b" * 2**20, "最后一片".encode())


def upload_receiver(gateway: GatewayProcess) -> psutil.Process:
    # 原生命令位于监督器之下，通过实际 Python 模块参数辨别。
    (receiver,) = [
        child for child in psutil.Process(gateway.process.pid).children(recursive=True)
        if child.cmdline()[1:5] == ["-B", "-u", "-m", "copyparty"]
    ]
    return receiver


async def test_attachment_transfer_over_ssh_rechecks_target_policy() -> None:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    async with open_communication_triad(
        context, prepare_communication_workspace, entry_nodes=("a", "c"),
        backend_environment={"LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    ) as nodes:
        source, target, other = (nodes[name] for name in ("a", "b", "c"))
        local = target.client
        via = source.client
        destination = {"X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Workspace-Id": target.workspace_id}
        via.headers.update(destination)
        other.client.headers.update(destination)
        session = await create_session(local, "SSH 附件验收")
        thread = (await local.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        operation_id = "op_" + uuid4().hex
        task = f"{TRANSFER}/{operation_id}"
        hashes = list(map(wire_chunk_hash, CHUNKS))
        file = {"path": "远程原件.txt", "size": sum(map(len, CHUNKS)), "hashes": hashes}
        claim = {"client_id": uuid4().hex, "files": [file]}
        intent = {"operation_id": operation_id, "client_id": claim["client_id"], "file": file,
                  "session_id": session, "thread_id": thread, "result_key": uuid4().hex, "content_type": "text/plain"}
        private = {"X-Backyard-Attachment-Result-Key": intent["result_key"]}

        async def post(path: str, **kwargs):
            reply = await via.post(path, **kwargs)
            assert reply.is_success, reply.text
            return reply.json()["data"]

        async def edit_policy(*denied: str) -> None:
            path = "/api/gateway/config/sources/gateway_mutable_override"
            document = (await local.get(path)).raise_for_status().json()["data"]
            config = commentjson.loads(document["jsonc"])
            permissions = config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})
            permissions["federation"] = {"default_effect": "allow", "rules": [
                {"origin_gateway_id": source.gateway_id, "capability": capability, "effect": "deny"}
                for capability in denied
            ]}
            request = {"gateway_id": target.gateway_id, "source_key": "gateway_mutable_override",
                       "jsonc": json.dumps(config, ensure_ascii=False), "base_file_digest": document["file_digest"],
                       "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
                       "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
                       "idempotency_key": uuid4().hex}
            reply = await local.put(path, json=request)
            assert reply.raise_for_status().json()["data"]["edit"]["state"] == "active", reply.text

        async def restart_receiver() -> None:
            assert target.gateway is not None
            receiver = upload_receiver(target.gateway)
            receiver.send_signal(signal.SIGKILL)
            async with asyncio.timeout(8):
                while receiver.is_running() and receiver.status() != psutil.STATUS_ZOMBIE:
                    await asyncio.sleep(0.02)

        assert (await post(TRANSFER + "/attachments", json=intent))["state"] == "receiving"
        initial = {"X-Backyard-Upload-Sender": (await post(task + "/claim", json=claim))["sender"]}
        parts = task + "/parts/0/"
        assert (await post(parts + "handshake", headers=initial))["missing"] == hashes
        await post(parts + "chunk", content=CHUNKS[0], headers={**initial, "X-Backyard-Upload-Hash": hashes[0]})
        assert (await other.client.get(task, headers=private)).status_code == 404
        assert operation_id not in (await other.client.get(TRANSFER)).raise_for_status().text

        await edit_policy("file_write")
        assert (await via.post(task + "/claim", json=claim)).status_code == 403
        assert (await via.post(parts + "chunk", content=CHUNKS[1],
                               headers={**initial, "X-Backyard-Upload-Hash": hashes[1]})).status_code == 403
        assert (await via.get(task, headers=private)).status_code == 403
        await edit_policy()
        await restart_receiver()
        changed = {"X-Backyard-Upload-Sender": (await post(task + "/claim", json={**claim, "client_id": uuid4().hex}))["sender"]}
        assert changed != initial
        remaining = (await post(parts + "handshake", headers=changed))["missing"]
        assert remaining[-2:] == hashes[-2:]
        assert (await via.post(parts + "handshake", headers=initial)).status_code == 409
        for content, digest in zip(CHUNKS, hashes, strict=True):
            if digest in remaining:
                await post(parts + "chunk", content=content, headers={**changed, "X-Backyard-Upload-Hash": digest})
        await edit_policy("file_write")
        assert (await via.post(task + "/complete", headers=changed)).status_code == 403
        await edit_policy()
        assert (await post(task + "/complete", headers=changed))["state"] == "committed"
        assert (await other.client.get(task, headers=private)).status_code == 404
        assert (await via.get(task, headers={"X-Backyard-Attachment-Result-Key": uuid4().hex})).status_code == 403
        reference = (await via.get(task, headers=private)).raise_for_status().json()["data"]["result"]["file_id"]
        for relay in (source, other):
            assert not (relay.workspace / ".bkyd/navigation/workspace-up2k" / operation_id).exists()
        assert not (target.workspace / ".bkyd/navigation/workspace-up2k" / operation_id).exists()
        bind = "/api/gateway/files/download-binding"
        query = {"session_id": session, "thread_id": thread, "path": reference}
        first = (await via.get(bind, params=query)).raise_for_status().json()["data"]["url"]
        content = (await via.get(first)).raise_for_status()
        assert content.content == b"".join(CHUNKS)
        disposition = content.headers["Content-Disposition"]
        assert disposition.startswith("attachment;")
        encoding, filename = disposition.split("filename*=", 1)[1].split("''", 1)
        assert encoding.lower() == "utf-8" and unquote(filename) == file["path"]
        assert content.headers["Content-Type"].split(";")[0] == "text/plain"
        native_source = target.workspace / "ssh-source.txt"
        native_source.write_bytes(CHUNKS[-1])
        from_file = {"operation_id": "op_" + uuid4().hex, "client_id": claim["client_id"],
                     "session_id": session, "thread_id": thread, "result_key": uuid4().hex,
                     "name": native_source.name, "source": str(native_source), "content_type": "text/plain"}
        assert (await post(TRANSFER + "/attachments/from-file", json=from_file))["state"] == "committed"

        # 服务器源由源 Backend 启动真实 u2c，源端与目标端均走原发布入口。
        server_file = source.workspace / "source-to-remote.bin"
        server_bytes = b"".join(CHUNKS)
        server_file.write_bytes(server_bytes)
        source_headers = {"X-Backyard-Target-Gateway-Id": source.gateway_id,
                          "X-Backyard-Workspace-Id": source.workspace_id}
        target_listing = (await local.get("/api/v1/workspace/files")).raise_for_status().json()["data"]
        server_operation = "op_" + uuid4().hex
        server_receipt = await post(TRANSFER + "/server", headers=source_headers, json={
            "source_uri": resource_display_uri(scope="workspace", scope_id=source.workspace_id, kind="files",
                                                tail_segments=("root", server_file.name),
                                                gateway_authority=source.gateway_id),
            "target_gateway": target.gateway_id, "client_id": uuid4().hex,
            "intent": {"client_operation_id": server_operation, "client_sequence": 1,
                       "directory_key": target_listing["directory_key"],
                       "expected_directory_revision": target_listing["directory_revision"]},
        })
        assert server_receipt["operation_id"] == server_operation
        async with asyncio.timeout(25):
            while server_receipt["state"] in {"receiving", "applying", "accepted", "queued", "running"}:
                await asyncio.sleep(0.1)
                server_receipt = (await via.get(f"{TRANSFER}/{server_operation}")).raise_for_status().json()["data"]
        assert server_receipt["state"] == "committed", server_receipt
        assert (target.workspace / server_file.name).read_bytes() == server_file.read_bytes() == server_bytes

        await edit_policy("read")
        assert (await via.get(first)).status_code == 403
        assert (await via.get(bind, params=query)).status_code == 403
        assert (await via.get(TRANSFER)).status_code == 403
        assert (await via.post(TRANSFER + "/attachments/from-file",
                               json={**from_file, "operation_id": "op_" + uuid4().hex})).status_code == 403
        shutdown = {}
        if sys.platform == "linux":
            assert target.gateway is not None and source.gateway is not None
            receiver = upload_receiver(target.gateway)
            command = receiver.cmdline()
            port = int(command[command.index("-p") + 1])
            exit_fd = os.pidfd_open(receiver.pid)
            started = time.monotonic()
            try:
                target.gateway.process.kill()
                assert await asyncio.to_thread(target.gateway.process.wait, 5) == -signal.SIGKILL
                ready, _, _ = await asyncio.to_thread(select.select, [exit_fd], [], [], 5)
                assert ready == [exit_fd], "Gateway 被强杀后，私有上传进程未退出"
                ensure_local_port_available(port, service_name="Gateway 私有上传监听")
                assert source.gateway.process.poll() is None
                shutdown = {"gateway_killed": target.gateway.process.pid, "receiver_exited": receiver.pid,
                            "listener_port": port, "rebind_ms": (time.monotonic() - started) * 1000}
            finally:
                os.close(exit_fd)
                try:
                    if receiver.status() != psutil.STATUS_ZOMBIE:
                        receiver.kill()
                        await asyncio.to_thread(receiver.wait, 5)
                except psutil.NoSuchProcess:
                    pass
                if target.gateway.process.returncode == -signal.SIGKILL:
                    await asyncio.to_thread(close_gateway_process, target.gateway, force=True)
        (context.artifacts_dir / "ssh-attachment.json").write_text(json.dumps({
            "target": destination, "operation_id": operation_id, "confirmed_after_restart": remaining,
            "bytes": len(content.content), "sha256": hashlib.sha256(content.content).hexdigest(),
            "request_id": content.headers["X-Request-ID"],
            "shutdown": shutdown,
        }), encoding="utf-8")


@pytest.fixture
def local_gateway(unused_tcp_port: int) -> Iterator[tuple[TestRunContext, GatewayProcess]]:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    gateway = start_gateway_process(
        workspace_root=context.workspace_root,
        default_backend_url=None,
        port=unused_tcp_port,
        backyard_home=context.backyard_home,
        artifacts_dir=context.artifacts_dir,
        extra_env={"LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    try:
        yield context, gateway
    finally:
        close_gateway_process(gateway)


@pytest.mark.skipif(os.name != "posix", reason="该场景分别核验 POSIX SIGTERM 和 SIGKILL")
def test_up2k_restart_and_exclusive_publication(
    local_gateway: tuple[TestRunContext, GatewayProcess],
) -> None:
    context, gateway = local_gateway
    observations = []
    with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
                      timeout=20, trust_env=False) as client:
        target = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"][0]
        client.headers.update({"X-Backyard-Workspace-Id": target["workspace_id"],
                               "X-Backyard-Target-Gateway-Id": target["gateway_id"],
                               "X-Request-ID": "workspace-upload-integrity"})

        def post(path, **kwargs):
            response = client.post(path, **kwargs)
            assert response.headers["X-Request-ID"] == "workspace-upload-integrity"
            return response.raise_for_status().json()["data"]

        def terminal(path):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                receipt = client.get(path).raise_for_status().json()["data"]
                if receipt["state"] in {"committed", "rejected"}:
                    return receipt
                time.sleep(0.02)
            pytest.fail(f"发布没有终态: {receipt}")

        for stopped_by, conflict in ((signal.SIGTERM, False), (signal.SIGKILL, True)):
            folder = context.workspace_root / stopped_by.name
            folder.mkdir()
            target_path = folder / "测试.bin"
            listing = client.get("/api/v1/workspace/files", params={"path": folder.name}).raise_for_status().json()["data"]
            operation = "op_" + uuid4().hex
            operation_url = f"{TRANSFER}/{operation}"
            part_url = operation_url + "/parts/0/"
            hashes = [wire_chunk_hash(content) for content in CHUNKS]
            upload = {"client_id": uuid4().hex, "files": [{
                "path": target_path.name, "size": sum(map(len, CHUNKS)), "hashes": hashes,
            }]}
            intent = {"client_operation_id": operation, "client_sequence": 1,
                      "directory_key": listing["directory_key"],
                      "expected_directory_revision": listing["directory_revision"]}
            assert post(TRANSFER, params={"path": folder.name}, json={**upload, "intent": intent})["state"] == "receiving"
            sender = {"X-Backyard-Upload-Sender": post(operation_url + "/claim", json=upload)["sender"]}
            assert post(part_url + "handshake", headers=sender)["missing"] == hashes
            post(part_url + "chunk", headers={**sender, "X-Backyard-Upload-Hash": hashes[0]}, content=CHUNKS[0])
            assert not target_path.exists()
            receiver = upload_receiver(gateway)
            assert "--no-fpool" in receiver.cmdline()
            receiver.send_signal(stopped_by)
            stop_deadline = time.monotonic() + 8
            while receiver.is_running() and receiver.status() != psutil.STATUS_ZOMBIE:
                assert time.monotonic() < stop_deadline, "copyparty 未完成进程退出"
                time.sleep(0.02)
            new_sender = {"X-Backyard-Upload-Sender": post(operation_url + "/claim", json=upload)["sender"]}
            recovered = post(part_url + "handshake", headers=new_sender)["missing"]
            assert recovered[-2:] == hashes[-2:]
            assert set(recovered) <= set(hashes)
            assert client.post(part_url + "handshake", headers=sender).status_code == 409
            if conflict:
                target_path.write_bytes(b"external owner")
            # 缺失快照可以要求重发首片。已经完整接收的分片仍由目标内容校验。
            for content, key in zip(CHUNKS, hashes, strict=True):
                if key in recovered:
                    post(part_url + "chunk", headers={**new_sender, "X-Backyard-Upload-Hash": key}, content=content)
            staging = context.workspace_root / ".bkyd/navigation/workspace-up2k" / operation / "parts"
            stage, = staging.glob("*/payload")
            before = stage.stat()
            assert hashlib.sha256(stage.read_bytes()).digest() == hashlib.sha256(b"".join(CHUNKS)).digest()
            assert post(operation_url + "/complete", headers=new_sender)["state"] == "queued"
            receipt = terminal(operation_url)
            if conflict:
                assert receipt["state"] == "rejected" and receipt["effect"] == "none"
                assert target_path.read_bytes() == b"external owner"
            else:
                assert receipt["state"] == "committed" and len(receipt["snapshots"]) == 1
                after = target_path.stat()
                assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
                assert hashlib.sha256(target_path.read_bytes()).digest() == hashlib.sha256(b"".join(CHUNKS)).digest()
            observations.append({"signal": stopped_by.name, "missing": recovered, "receipt": receipt,
                                 "published_sha256": hashlib.sha256(target_path.read_bytes()).hexdigest()})

        # 上游宣称分片已齐之后，磁盘上的等长损坏仍须在任何可见发布之前被发现。
        listing = client.get("/api/v1/workspace/files").raise_for_status().json()["data"]
        operation = "op_" + uuid4().hex
        operation_url = f"{TRANSFER}/{operation}"
        part_url = operation_url + "/parts/0/"
        raw = b"verified payload"
        expected = wire_chunk_hash(raw)
        upload = {"client_id": uuid4().hex, "files": [{"path": "corruption.bin", "size": len(raw), "hashes": [expected]}]}
        intent = {"client_operation_id": operation, "client_sequence": 1, "directory_key": listing["directory_key"],
                  "expected_directory_revision": listing["directory_revision"]}
        post(TRANSFER, json={**upload, "intent": intent})
        sender = {"X-Backyard-Upload-Sender": post(operation_url + "/claim", json=upload)["sender"]}
        assert post(part_url + "handshake", headers=sender)["missing"] == [expected]
        post(part_url + "chunk", headers={**sender, "X-Backyard-Upload-Hash": expected}, content=raw)
        staging = context.workspace_root / ".bkyd/navigation/workspace-up2k" / operation / "parts"
        staged, = staging.glob("*/payload")
        staged.write_bytes(b"!" + raw[1:])
        rejected = client.post(operation_url + "/complete", headers=sender)
        assert rejected.status_code == 409
        assert not (context.workspace_root / "corruption.bin").exists()
        assert client.get(operation_url).raise_for_status().json()["data"]["state"] == "paused"
        sender = {"X-Backyard-Upload-Sender": post(operation_url + "/claim", json={**upload, "resume": True})["sender"]}
        assert post(part_url + "handshake", headers=sender)["missing"] == [expected]
        post(part_url + "chunk", headers={**sender, "X-Backyard-Upload-Hash": expected}, content=raw)
        assert post(operation_url + "/complete", headers=sender)["state"] == "queued"
        recovered = terminal(operation_url)
        assert recovered["state"] == "committed" and (context.workspace_root / "corruption.bin").read_bytes() == raw
        observations.append({"corrupted_stage_rejected": True, "recovered_operation": operation})

        # 取消只撤销登记的未完成项，保留上一笔已发布文件和外部同名文件。
        listing = client.get("/api/v1/workspace/files").raise_for_status().json()["data"]
        operation = "op_" + uuid4().hex
        operation_url = f"{TRANSFER}/{operation}"
        part_url = operation_url + "/parts/0/"
        upload = {
            "client_id": uuid4().hex,
            "files": [{"path": "cancel.bin", "size": sum(map(len, CHUNKS)), "hashes": hashes}],
        }
        intent = {"client_operation_id": operation, "client_sequence": 1,
                  "directory_key": listing["directory_key"],
                  "expected_directory_revision": listing["directory_revision"]}
        post(TRANSFER, json={**upload, "intent": intent})
        sender = {"X-Backyard-Upload-Sender": post(operation_url + "/claim", json=upload)["sender"]}
        post(part_url + "handshake", headers=sender)
        post(part_url + "chunk", headers={**sender, "X-Backyard-Upload-Hash": hashes[0]}, content=CHUNKS[0])
        stage_root = context.workspace_root / ".bkyd/navigation/workspace-up2k" / operation
        assert list(stage_root.glob("parts/*/.payload.PARTIAL"))
        outside = context.workspace_root / "cancel.bin"
        outside.write_bytes(b"external owner")
        assert post(operation_url + "/cancel")["state"] == "cancelled"
        assert not stage_root.exists()
        assert outside.read_bytes() == b"external owner"
        assert client.post(part_url + "handshake", headers=sender).status_code == 409
        observations.append({"cancel": "confirmed", "external_target": outside.read_text()})

        # 发布冲突后按原 ID 一次重试一个条目。先成功的文件不能因后续重试被重写。
        folder = context.workspace_root / "retry"
        folder.mkdir()
        listing = client.get("/api/v1/workspace/files", params={"path": folder.name}).raise_for_status().json()["data"]
        names = ("keep.txt", "retry.txt")
        originals = (b"original first", b"original second")
        files = [{"path": name, "size": len(raw), "hashes": [wire_chunk_hash(raw)]}
                 for name, raw in zip(names, originals, strict=True)]
        upload = {"client_id": uuid4().hex, "files": files}
        operation = "op_" + uuid4().hex
        url = f"{TRANSFER}/{operation}"
        intent = {"client_operation_id": operation, "client_sequence": 1, "directory_key": listing["directory_key"],
                  "expected_directory_revision": listing["directory_revision"]}
        post(TRANSFER, params={"path": folder.name}, json={**upload, "intent": intent})
        sender = {"X-Backyard-Upload-Sender": post(url + "/claim", json=upload)["sender"]}
        assert post(url + "/pause")["state"] == "receiving"
        assert client.get(url + "/details").raise_for_status().json()["data"]["pause_requested"] is True
        assert client.post(url + "/claim", json={**upload, "resume": True}).status_code == 409
        assert client.post(url + "/parts/0/handshake", headers=sender).status_code == 409
        assert post(url + "/source-stopped", headers=sender)["state"] == "paused"
        sender = {"X-Backyard-Upload-Sender": post(url + "/claim", json={**upload, "resume": True})["sender"]}

        def send_part(index, descriptor, contents, owner):
            part = f"{url}/parts/{index}/"
            pending = post(part + "handshake", headers=owner)["missing"]
            assert pending == descriptor["hashes"]
            post(part + "chunk", headers={**owner, "X-Backyard-Upload-Hash": pending[0]}, content=contents)

        for index, (descriptor, contents) in enumerate(zip(files, originals, strict=True)):
            send_part(index, descriptor, contents, sender)
        obstruction = folder / names[1]
        obstruction.write_bytes(b"external owner")
        post(url + "/complete", headers=sender)
        rejected = terminal(url)
        assert rejected["state"] == "rejected" and rejected["effect"] == "none"
        assert obstruction.read_bytes() == b"external owner"
        obstruction.unlink()
        stage_root = context.workspace_root / ".bkyd/navigation/workspace-up2k" / operation

        for index, (descriptor, contents) in enumerate(zip(files, originals, strict=True)):
            limit = time.monotonic() + 5
            while stage_root.exists():
                assert time.monotonic() < limit, "原失败尝试暂存未清理"
                time.sleep(0.02)
            path = rejected["items"][index]["path"]
            raw_claim = {**upload, "resume": True, "files": [descriptor], "retry_path": path}
            sender = {"X-Backyard-Upload-Sender": post(url + "/claim", json=raw_claim)["sender"]}
            send_part(0, descriptor, contents, sender)
            post(url + "/complete", headers=sender)
            settled = terminal(url)
            assert settled["operation_id"] == operation
            assert post(url + "/complete", headers=sender) == settled
            assert (folder / names[index]).read_bytes() == contents
            if index == 0:
                assert (settled["state"], settled["effect"]) == ("rejected", "partial")
                first_inode = (folder / names[0]).stat().st_ino
            else:
                assert (settled["state"], settled["effect"]) == ("committed", "complete")
                assert (folder / names[0]).stat().st_ino == first_inode
                assert [item["state"] for item in settled["items"]] == ["published", "published"]
        observations.append({"source_pause_ack": True, "retry_operation_id": operation, "terminal": settled})

    (context.artifacts_dir / "integrity.json").write_text(json.dumps(observations, ensure_ascii=False), encoding="utf-8")


def test_attachment_transfers_preserve_drafts_and_read_latency(
    local_gateway: tuple[TestRunContext, GatewayProcess],
) -> None:
    context, gateway = local_gateway
    raw = "仅冻结目标端的实际原件".encode()
    data = [raw, raw, raw]
    with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
                      timeout=20, trust_env=False) as client:
        target = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"][0]
        client.headers.update({"X-Backyard-Workspace-Id": target["workspace_id"],
                               "X-Backyard-Target-Gateway-Id": target["gateway_id"]})
        session = client.post("/api/v1/sessions", json={"title": "共用传输验收"}).raise_for_status().json()["data"]["session_id"]
        thread = client.get(f"/api/v1/sessions/{session}/main-thread").raise_for_status().json()["data"]["thread_id"]
        client_id = uuid4().hex

        def request(path, *, method="GET", **kwargs):
            return client.request(method, path, **kwargs).raise_for_status().json()["data"]

        def new_intent():
            return {"operation_id": "op_" + uuid4().hex, "client_id": client_id, "session_id": session,
                    "thread_id": thread, "result_key": uuid4().hex}

        references = []
        for content in data:
            intent = new_intent()
            task = f"{TRANSFER}/{intent['operation_id']}"
            upload_hash = wire_chunk_hash(content)
            file = {"path": "草稿.txt", "size": len(content), "hashes": [upload_hash]}
            start = {**intent, "file": file, "content_type": "text/plain"}
            first = request(TRANSFER + "/attachments", method="POST", json=start)
            assert first["state"] == "receiving"
            assert request(TRANSFER + "/attachments", method="POST", json=start) == first
            assert client.post(TRANSFER + "/attachments", json={**start, "content_type": "application/pdf"}).status_code == 409
            if len(references) == 2:
                assert request(task + "/cancel", method="POST")["state"] == "cancelled"
                assert client.post(task + "/claim", json={"client_id": client_id, "files": [file]}).status_code == 409
                continue
            sender = request(task + "/claim", method="POST", json={"client_id": client_id, "files": [file]})["sender"]
            headers = {"X-Backyard-Upload-Sender": sender}
            assert request(task + "/parts/0/handshake", method="POST", headers=headers)["missing"] == [upload_hash]
            request(task + "/parts/0/chunk", method="POST",
                    headers={**headers, "X-Backyard-Upload-Hash": upload_hash}, content=content)
            completed = request(task + "/complete", method="POST", headers=headers)
            assert completed["state"] == "committed" and completed["result"] is None
            assert request(task + "/complete", method="POST", headers=headers) == completed
            assert request(task)["result"] is None
            assert client.get(task, headers={"X-Backyard-Attachment-Result-Key": uuid4().hex}).status_code == 403
            key = {"X-Backyard-Attachment-Result-Key": intent["result_key"]}
            attachment = request(task, headers=key)["result"]
            assert request(task, headers=key)["result"] == attachment
            evidence = request(task + "/details")
            assert evidence["receipt"]["queue_seq"] == completed["queue_seq"]
            assert evidence["session_id"] == session and evidence["thread_id"] == thread
            assert "result" not in evidence["receipt"]
            assert not (context.workspace_root / ".bkyd/navigation/workspace-up2k" / intent["operation_id"]).exists()
            references.append(attachment)
        assert references[0]["file_id"] != references[1]["file_id"]
        draft_api = f"/api/v1/sessions/{session}/threads/{thread}/attachments"
        removed = client.delete(draft_api, params={"file_id": references[-1]["file_id"]})
        assert removed.status_code == 200, removed.text
        assert client.get(f"{TRANSFER}/{completed['operation_id']}", headers=key).status_code == 404
        assert request(f"{TRANSFER}/{completed['operation_id']}")["state"] == "committed"

        direct = request(draft_api, method="POST", params={"name": "外部入口.txt"}, content=raw,
                         headers={"Content-Type": "text/plain"})
        direct_content = client.get(f"/api/v1/sessions/{session}/attachments/content",
                                    params={"file_id": direct["file_id"]})
        assert direct_content.raise_for_status().content == raw

        too_large = 30 * 2**20 + 1
        oversized = {**new_intent(), "content_type": "text/plain", "file": {
            "path": "超限.txt", "size": too_large, "hashes": [wire_chunk_hash(raw)] * 31,
        }}
        assert client.post(TRANSFER + "/attachments", json=oversized).status_code == 400

        source = context.workspace_root / "server-source.txt"
        source.write_bytes(raw)
        native = {**new_intent(), "source": str(source), "name": source.name}
        task = f"{TRANSFER}/{native['operation_id']}"
        receipt = request(TRANSFER + "/attachments/from-file", method="POST", json=native)
        assert receipt["state"] == "committed" and receipt["result"] is None
        source.unlink()
        assert request(TRANSFER + "/attachments/from-file", method="POST", json=native) == receipt
        references.append(request(task, headers={"X-Backyard-Attachment-Result-Key": native["result_key"]})["result"])

        warmups = {}
        source.write_bytes(raw)
        routes = {"directory": ("/api/v1/workspace/files", {}),
                  "file": ("/api/v1/workspace/files/raw", {"path": source.name}),
                  "attachment": (f"/api/v1/sessions/{session}/attachments/content", {"file_id": references[-1]["file_id"]})}
        for name, (path, params) in routes.items():
            samples = []
            for index in range(21):
                request_id = f"transfer-warm-{name}-{index}"
                before = time.perf_counter()
                response = client.get(path, params=params, headers={"X-Request-ID": request_id})
                elapsed = (time.perf_counter() - before) * 1000
                assert response.status_code == 200, response.text
                assert response.headers["X-Request-ID"] == request_id
                if name != "directory":
                    assert response.content == raw
                samples.append({"elapsed_ms": elapsed, "bytes": len(response.content), "request_id": request_id})
            ordered = sorted(sample["elapsed_ms"] for sample in samples[1:])
            warmups[name] = {"first": samples[0], "warm": samples[1:], "p50": ordered[9], "p95": ordered[18], "max": ordered[-1]}
        navigation = []
        for index in range(20):
            started = time.perf_counter()
            steps = []
            for path in ("/api/gateway/workspaces", "/api/v1/workspace", "/api/v1/workspace/files"):
                request_id = f"transfer-nav-{index}-{len(steps)}"
                response = client.get(path, headers={"X-Request-ID": request_id}).raise_for_status()
                assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
                steps.append({"path": path, "request_id": request_id, "bytes": len(response.content)})
                result = response.json()["data"]
                if path == "/api/gateway/workspaces":
                    assert any(item["workspace_id"] == target["workspace_id"] for item in result["items"])
                elif path == "/api/v1/workspace":
                    assert result["workspace_id"] == target["workspace_id"]
                else:
                    assert source.name in [item["name"] for item in result["items"]]
            navigation.append({"elapsed_ms": (time.perf_counter() - started) * 1000, "steps": steps})
        timings = sorted(sample["elapsed_ms"] for sample in navigation)
        (context.artifacts_dir / "navigation-latency.json").write_text(json.dumps({
            "samples": navigation, "p50": timings[9], "p95": timings[18], "max": timings[-1],
        }), encoding="utf-8")
        assert timings[18] <= 1000 and timings[-1] <= 2000, navigation
        (context.artifacts_dir / "read-latency.json").write_text(json.dumps(warmups), encoding="utf-8")
        for name, timings in warmups.items():
            assert timings["first"]["elapsed_ms"] <= 3000, (name, timings)
            assert timings["p95"] <= 500 and timings["max"] <= 1500, (name, timings)
