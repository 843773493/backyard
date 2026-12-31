"""通用导航通过正式 Gateway API、SSH channel 与目标文件 owner 的闭包。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from uuid import uuid4

import commentjson
import pytest
from langchain_core.messages import ToolMessage

from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.gateway.credentials import FederationCredentialStore
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from tests.integration.backend.agents.test_resource_navigation import _tracking_counts
from tests.support.api_helpers import (
    create_session,
    read_job_trace,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 正式 fixture 按当前测试文件隔离
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.developer_tools import enable_developer_tools_plugins
from tests.support.e2e_control.harness import control_request


async def test_navigation_uses_original_star_channels_and_fixed_owner(communication_triad) -> None:
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, hub, target = nodes["b"], nodes["a"], nodes["c"]
    external = target.workspace.parent / "unregistered-native"
    external.mkdir(exist_ok=True)
    (external / "native.txt").write_text("目标原生目录正文 Ω\n")
    def registry_snapshot():
        with closing(sqlite3.connect(f"file:{target.gateway_root / 'gateway.sqlite'}?mode=ro", uri=True)) as database:
            return database.execute("SELECT * FROM gateway_workspace_registry ORDER BY workspace_id").fetchall()

    registered_before = registry_snapshot()
    references = await target.client.post("/api/v1/workspace/files/references", json={"paths": [str(external)]})
    assert references.status_code == 200, references.text
    native_root = references.json()["data"]["uris"][0]
    assert native_root.startswith(f"backyard://gateway/{target.gateway_id}/resources/files/")
    child = target.workspace / "src/联邦 文件.v2.md"
    child.write_text("跨 Gateway 正文 Ω\n")
    search_file = target.workspace / "src/联邦 搜索%.txt"
    search_file.write_text("needle-on-target\nneedle-on-target second\n")
    decoy = source.workspace / "src/联邦 搜索%.txt"
    decoy.write_text("SOURCE DECOY\n")
    skill = target.workspace / ".bkyd/skills/navigation/references"
    skill.mkdir(parents=True)
    (skill.parent / "SKILL.md").write_text("---\nname: navigation\ndescription: 导航验证\n---\n正文\n")
    (skill / "远端.md").write_text("工作区技能 child\n")
    assert target.gateway_home is not None
    gateway_skill = target.gateway_home / "skills/navigation/scripts"
    gateway_skill.mkdir(parents=True)
    (gateway_skill.parent / "SKILL.md").write_text("---\nname: navigation\ndescription: 导航验证\n---\n正文\n")
    (gateway_skill / "run.py").write_text("print('远端')\n")
    before = _tracking_counts(target.workspace / ".bkyd")
    evidence = []

    def uri(kind: str, *tail: str, scope: str = "workspace", authority: str | None = target.gateway_id, workspace_id: str = target.workspace_id) -> str:
        return resource_display_uri(scope=scope, scope_id=workspace_id if scope == "workspace" else target.gateway_id, kind=kind, tail_segments=tail, gateway_authority=authority)

    async def navigate(node, address: str, operation: str, **extra: object) -> dict:
        response = await node.client.post("/api/v1/resources/navigation", json={"uri": address, "operation": operation, **extra})
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        for member in nodes.values():
            assert str(member.workspace) not in response.text
            assert str(member.gateway_home) not in response.text
        data = response.json()["data"]
        assert data["node"]["uri"] == address
        evidence.append({"source": node.gateway_id, "uri": address, "operation": operation, "data": data})
        return data

    native_uri = native_root.replace("backyard://", f"backyard://{target.gateway_id}/")
    native_listing = await navigate(source, native_uri, "list")
    assert len(native_listing["entries"]) == 1
    assert (await navigate(source, native_listing["entries"][0]["uri"], "read"))["content"] == "目标原生目录正文 Ω\n"
    assert (await navigate(target, native_root, "list"))["node"]["uri"] == native_root
    assert str(external) not in json.dumps(native_listing, ensure_ascii=False)
    assert not (external / ".bkyd").exists()
    assert registry_snapshot() == registered_before

    root = uri("files", "root", "src")
    # hub 一跳直达与 spoke 经唯一 hub 的两跳返回相同可继续访问的目标 URI。
    direct = await navigate(hub, root, "list")
    relayed = await navigate(source, root, "list")
    assert direct == relayed
    file_uri = uri("files", "root", "src", "联邦 搜索%.txt")
    searched = await navigate(source, file_uri, "search", search_mode="content", query="needle-on-target", limit=1)
    match, = searched["matches"]
    assert match["uri"] == searched["entries"][0]["uri"] == file_uri
    assert (match["line"], match["column"], match["text"]) == (1, 1, "needle-on-target")
    assert searched["truncated"] and searched["next_cursor"]
    following_match = await navigate(source, file_uri, "search", search_mode="content", query="needle-on-target", limit=1, cursor=searched["next_cursor"])
    assert following_match["matches"][0]["line"] == 2 and not following_match["truncated"]
    assert (await navigate(source, file_uri, "read"))["content"] == search_file.read_text()
    assert decoy.read_text() == "SOURCE DECOY\n"
    first = await navigate(source, root, "list", limit=1)
    assert first["truncated"] and first["next_cursor"]
    following = await navigate(source, root, "list", limit=1, cursor=first["next_cursor"])
    assert following["entries"][0]["uri"] != first["entries"][0]["uri"]
    assert following["entries"][0]["uri"].startswith(f"backyard://{target.gateway_id}/")
    for address in (root, uri("skills", "navigation", scope="gateway")):
        limited = await source.client.post("/api/v1/resources/navigation", json={
            "uri": address, "operation": "list", "scan_limit": 1,
        })
        assert limited.status_code == 200, limited.text
        assert limited.json()["data"]["coverage"] == "partial"
        assert limited.json()["data"]["truncation_reason"] == "scan_limit"
    # canonical remote route 也必须使用同一 read grant；不能依赖对端 HTTP 凭据直读。
    local_root = uri("files", "root", "src", authority=None)
    canonical_path = f"/api/v1/workspaces/{target.workspace_id}/resources/navigation"
    canonical = await hub.client.post(canonical_path, json={"uri": local_root, "operation": "list"},
        headers={TARGET_GATEWAY_ID_HEADER: target.gateway_id})
    assert canonical.status_code == 200, canonical.text
    assert canonical.json()["data"] == direct
    assert canonical.headers["X-Request-ID"] == canonical.json()["request_id"]
    credential = FederationCredentialStore(storage_path=hub.gateway_root / "credentials/federation.json").get("rgw_c3_c")
    for path in ("/api/v1/resources/navigation", canonical_path):
        rejected = await target.client.post(path, json={"uri": local_root, "operation": "list"}, headers={
            "X-Local-Token": "", "X-Backyard-Federation-Token": credential.token,
        })
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["detail"] == "联邦资源导航必须通过原 read grant relay"
    entry = next(item for item in relayed["entries"] if item["uri"].endswith("%E8%81%94%E9%82%A6%20%E6%96%87%E4%BB%B6.v2.md"))
    assert entry["uri"].startswith(f"backyard://{target.gateway_id}/")
    assert (await navigate(source, entry["uri"], "read"))["content"] == "跨 Gateway 正文 Ω\n"
    found = await navigate(source, root, "search", query="联邦", limit=1)
    assert len(found["entries"]) == 1 and found["truncated"]
    remaining = await navigate(source, root, "search", query="联邦", limit=1, cursor=found["next_cursor"])
    assert len(remaining["entries"]) == 1 and not remaining["truncated"]
    assert {found["entries"][0]["uri"], remaining["entries"][0]["uri"]} == {entry["uri"], file_uri}
    assert (await navigate(source, entry["uri"], "read", max_bytes=3))["truncated"] is True
    for scope, segments, expected in (
        ("workspace", ("navigation", "references", "远端.md"), "工作区技能 child\n"),
        ("gateway", ("navigation", "scripts", "run.py"), "print('远端')\n"),
    ):
        address = uri("skills", *segments, scope=scope)
        assert (await navigate(source, address, "read"))["content"] == expected
    # 缺省与本机 authority 同解，且不把 active workspace 当 URI 的补全来源。
    local = uri("files", "root", "src", child.name, authority=None)
    explicit = uri("files", "root", "src", child.name)
    local_data = await navigate(target, local, "read")
    same = await target.client.post("/api/v1/resources/navigation", json={"uri": explicit, "operation": "read"})
    assert same.status_code == 200 and same.json()["data"] == local_data
    owner_missing = await source.client.post("/api/v1/resources/navigation", json={
        "uri": uri("files", "root", "missing.txt"), "operation": "read",
    })
    assert owner_missing.status_code == 404, owner_missing.text
    assert owner_missing.json()["detail"] == {
        "owner": "resource_file_operations", "code": "file_not_found",
        "reason": "not_found", "message": "目标文件不存在", "workspace_status": 404,
    }
    assert owner_missing.headers["X-Request-ID"] == owner_missing.json()["request_id"]
    assert str(target.workspace) not in owner_missing.text

    missing_codes = []
    for address, code in (
        (uri("files", "root", workspace_id=str(uuid4())), "target_not_resolvable"),
        (uri("files", "root", authority="gateway_" + "d" * 32), "federation-unknown-peer"),
    ):
        response = await source.client.post("/api/v1/resources/navigation", json={"uri": address, "operation": "read"})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == code
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        assert str(target.workspace) not in response.text
        missing_codes.append(response.json()["detail"])
    backyard_file = uri("files", "root", ".bkyd", "workspace-identity.json")
    assert json.loads((await navigate(source, backyard_file, "read"))["content"])["workspace_id"] == target.workspace_id
    assert _tracking_counts(target.workspace / ".bkyd") == before
    assert not case.requests()
    assert {(peer, direction) for peer, direction in source.channels()} == {(hub.gateway_id, "inbound")}
    assert {(peer, direction) for peer, direction in target.channels()} == {(hub.gateway_id, "inbound")}

    sibling = await target.client.post("/api/gateway/managed-workspaces", json={
        "root_path": str(target.workspace.parent / "directory-executor"),
    })
    sibling_id = sibling.raise_for_status().json()["data"]["created_workspace_id"]
    remote_headers = {
        TARGET_GATEWAY_ID_HEADER: target.gateway_id, "X-Backyard-Gateway-Connection-Id": "rgw_c3_c",
    }
    # 远端登记由选定连接的管理入口更新，普通目录读取只消费当前投影。
    inventory = (await hub.client.get("/api/gateway/managed-workspaces",
        params={"gateway_connection_id": "rgw_c3_c"})).raise_for_status().json()["data"]["items"]
    assert any(item["workspace_id"] == sibling_id and item["gateway_id"] == target.gateway_id for item in inventory)
    fixed = f"/api/v1/workspaces/{sibling_id}/resources/navigation"
    local_read = await target.client.post(fixed, json={"uri": native_root + "/native.txt", "operation": "read"})
    remote_read = await hub.client.post(fixed, headers=remote_headers,
        json={"uri": native_uri + "/native.txt", "operation": "read"})
    assert local_read.status_code == remote_read.status_code == 200, (local_read.text, remote_read.text)
    assert local_read.json()["data"]["node"]["uri"] == native_root + "/native.txt"
    assert remote_read.json()["data"]["node"]["uri"] == native_uri + "/native.txt"
    assert local_read.json()["data"]["content"] == remote_read.json()["data"]["content"] == "目标原生目录正文 Ω\n"
    stopped = await target.client.post(f"/api/gateway/workspaces/{sibling_id}/runtime/stop")
    assert stopped.status_code == 200, stopped.text
    local_rejected = await target.client.post(fixed, json={"uri": native_root, "operation": "list"})
    remote_rejected = await hub.client.post(fixed, headers=remote_headers,
        json={"uri": native_uri, "operation": "list"})
    assert local_rejected.status_code == 503, local_rejected.text
    assert remote_rejected.status_code == 409, remote_rejected.text
    assert remote_rejected.json()["detail"]["code"] == "target_not_resolvable"
    assert (await navigate(target, native_root, "list"))["entries"] == [
        {**entry, "uri": entry["uri"].replace(f"backyard://{target.gateway_id}/", "backyard://")}
        for entry in native_listing["entries"]
    ]
    assert await navigate(hub, native_uri, "list") == native_listing
    evidence.append({"executor": sibling_id, "local_read": local_read.json(), "relay_read": remote_read.json(),
                     "stopped_local": local_rejected.json(), "stopped_relay": remote_rejected.json()})
    (artifacts / "navigation-federation.json").write_text(json.dumps({"requests": evidence, "rejected": missing_codes}, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.parametrize("communication_triad", [{"browser_plugin_nodes": ("c",)}], indirect=True)
async def test_model_reads_retained_terminal_by_uri_across_gateways(communication_triad, prepared_developer_tools_package):
    case = communication_triad
    source, target = case.nodes["b"], case.nodes["c"]
    await enable_developer_tools_plugins(
        target.client, gateway_id=target.gateway_id, workspace_id=target.workspace_id,
        package_version=prepared_developer_tools_package.name, plugin_ids=("terminal",),
    )

    async def invoke(node, name, args):
        session = await create_session(node.client, f"终端 URI {name}")
        calls = await case.plan(node, session, [_tool(name, args, f"terminal-{name}"), {"content": "完成"}])
        accepted = await node.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": f"验证终端 {name}"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        opened = await wait_for_opened_message(node.client, accepted.raise_for_status().json()["data"])
        await _completed(node.client, opened["job_id"])
        result, = [item for item in case.request(calls[-1])["messages"] if item["role"] == "tool"]
        body = json.loads(result["content"])
        assert body["status"] == "success", body
        return body["result"]

    marker = f"TERMINAL_{uuid4().hex}"
    command = await invoke(target, "exec_command", {"cmd": f"echo {marker}", "retention_scope": "workspace"})
    uri = command["uri"]
    assert "terminal_id" not in command and "terminal_uri" not in command
    assert uri == resource_display_uri(
        scope="workspace", scope_id=target.workspace_id, kind="terminal",
        tail_segments=parse_resource_uri(uri).tail_segments, gateway_authority=target.gateway_id,
    )
    assert marker in await invoke(source, "read_file", {"path": uri})

    # 用目标端自己的交互式 Shell 核实默认名称，再从另一条 Gateway 路由读取真实输出。
    created = await target.client.post("/api/v1/resources/terminals", json={"retention_scope": "workspace"})
    terminal = created.raise_for_status().json()["data"]
    assert terminal["source_thread"] is None
    rid = terminal["resource_id"]
    address = resource_display_uri(
        scope="workspace", scope_id=target.workspace_id, kind="terminal",
        tail_segments=(rid,), gateway_authority=target.gateway_id,
    )
    try:
        await invoke(target, "write_stdin", {"uri": address, "chars": 'printf "REMOTE_%s_%s\\n" SHELL "${0##*/}"\r',
                                              "yield_time_ms": 1000})
        assert "REMOTE_SHELL_" + terminal["metadata"]["title"] in await invoke(source, "read_file", {"path": address})
    finally:
        deleted = await target.client.post(f"/api/v1/resources/{rid}/delete", json={"expected_revision": terminal["owner_revision"]})
        deleted.raise_for_status()


async def test_model_file_tools_execute_on_fixed_federated_owner(communication_triad) -> None:
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["b"], nodes["c"]
    (target.workspace / "src/remote-model.txt").write_text("needle TARGET OWNER\n")
    (source.workspace / "src/remote-model.txt").write_text("SOURCE DECOY\n")
    (source.workspace / "src/missing-remote.txt").write_text("LOCAL FALLBACK MUST NOT BE READ\n")
    bounded_directory = target.workspace / 'src/search-response-budget'
    bounded_directory.mkdir()
    for index in range(80):
        (bounded_directory / (f'{index:03}-' + '长' * 20 + '.txt')).write_text('针' + '长' * 1000)
    root = resource_display_uri(scope="workspace", scope_id=target.workspace_id, kind="files",
        tail_segments=("root", "src"), gateway_authority=target.gateway_id)
    file_uri, missing_uri = root + "/remote-model.txt", root + "/missing-remote.txt"
    # 来源只看得到允许的链接名，实际目标的拒绝规则必须穿过两跳交给目标执行。
    (target.workspace / "src/alias.txt").symlink_to("remote-model.txt")
    alias = {"uri": root + "/alias.txt", "operation": "read"}
    allowed = await source.client.post("/api/v1/resources/navigation", json=alias)
    assert allowed.status_code == 200 and "TARGET OWNER" in allowed.json()["data"]["content"]
    denied = await source.client.post("/api/v1/resources/navigation", json={
        **alias, "read_rules": [{"paths": ["/src/remote-model.txt"], "mode": "deny"}],
    })
    # 目标拒绝不向联邦调用方披露资源存在性。
    assert denied.status_code == 409, denied.text
    assert denied.json()["detail"]["code"] == "target_not_resolvable"
    assert "TARGET OWNER" not in denied.text and "remote-model.txt" not in denied.text
    session = await create_session(source.client, "模型远端文件导航")
    before = _tracking_counts(target.workspace / ".bkyd")
    calls = await case.plan(source, session, [
        _tool("glob", {"path": root}, "call_remote_overview"),
        _tool("glob", {"path": root, "pattern": "remote-model.txt"}, "call_remote_glob"),
        _tool("grep", {"path": file_uri, "pattern": "needle", "output_mode": "content"}, "call_remote_grep"),
        _tool("read_file", {"path": file_uri}, "call_remote_read"),
        _tool("read_file", {"path": missing_uri}, "call_remote_missing"),
        _tool("grep", {"path": root + "/search-response-budget", "pattern": "针", "output_mode": "content", "limit": 1000}, "call_remote_bounded"),
        {"content": "远端文件工具完成"},
    ])
    accepted = await source.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "federated-file-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }), headers={"X-Request-ID": "req-model-federated-files"})
    assert accepted.status_code == 200, accepted.text
    opened = await wait_for_opened_message(source.client, accepted.json()["data"])
    await _completed(source.client, opened["job_id"])
    wire_messages = case.request(calls[-1])["messages"]
    assert any(message["role"] == "user" and "federated-file-trigger" in str(message["content"]) for message in wire_messages)
    tool_results = [message for message in wire_messages if message["role"] == "tool"]
    assert len(tool_results) == 6
    assert file_uri in {entry["uri"] for entry in json.loads(tool_results[0]["content"])["result"]["entries"]}
    assert [entry["uri"] for entry in json.loads(tool_results[1]["content"])["result"]["entries"]] == [file_uri]
    assert file_uri in tool_results[2]["content"] and "TARGET OWNER" in tool_results[2]["content"]
    assert "1\tneedle TARGET OWNER" in json.loads(tool_results[3]["content"])["result"]
    assert "sha256:" not in tool_results[3]["content"]
    missing = json.loads(tool_results[4]["content"])["result"]
    assert missing['owner'] == 'resource_file_operations'
    assert missing['code'] == 'file_not_found' and missing['reason'] == 'not_found'
    bounded = json.loads(tool_results[5]['content'])["result"]
    assert bounded['coverage'] == 'partial' and bounded['truncation_reason'] == 'response_byte_limit'
    assert bounded['matches'] and bounded['next_cursor']
    assert all(hit['uri'].startswith(root + '/search-response-budget/') for hit in bounded['matches'])
    receipt = ToolMessage(content=tool_results[5]['content'], name='grep',
        tool_call_id=tool_results[5]['tool_call_id'], status='success')
    assert len(receipt.model_dump_json().encode()) <= 32768
    assert "SOURCE DECOY" not in json.dumps(tool_results) and "LOCAL FALLBACK" not in json.dumps(tool_results)
    assert (source.workspace / "src/remote-model.txt").read_text() == "SOURCE DECOY\n"
    assert _tracking_counts(target.workspace / ".bkyd") == before
    wire = json.dumps(case.requests(), ensure_ascii=False)
    assert all(str(node.workspace) not in wire for node in nodes.values())
    (artifacts / "model-federated-files.json").write_text(json.dumps({"results": tool_results,
        "target_tracking_before": before, "target_tracking_after": _tracking_counts(target.workspace / ".bkyd")},
        ensure_ascii=False, indent=2) + "\n")


async def test_model_conditional_patch_shows_current_git_diff_without_snapshots(communication_triad):
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source = nodes["b"]
    (source.workspace / "src/patch-source.txt").write_bytes(b"old\n")
    (source.workspace / "src/patch-delete.txt").write_bytes(b"delete\n")
    root = resource_display_uri(scope="workspace", scope_id=source.workspace_id, kind="files", tail_segments=("root", "src"))
    session = await create_session(source.client, "模型条件补丁")
    for args in (("init",), ("add", "src/patch-source.txt", "src/patch-delete.txt"), ("commit", "-m", "baseline")):
        await asyncio.to_thread(
            subprocess.run, ("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args),
            cwd=source.workspace, check=True, timeout=10, capture_output=True,
        )
    patch = "*** Begin Patch\n*** Update File: patch-source.txt\n*** Move to: patch-destination.txt\n@@\n-old\n+new\n*** Delete File: patch-delete.txt\n*** Add File: patch-created.txt\n+created\n*** End Patch"

    read_calls = await case.plan(source, session, [
        _tool("read_file", {"path": root + "/patch-source.txt"}, "call_patch_read_source"),
        _tool("read_file", {"path": root + "/patch-delete.txt"}, "call_patch_read_delete"),
    ])
    control = case.replay.control
    read_delete = read_calls[-1] + ":tool-call:call_patch_read_delete"
    control.arm(read_delete, "test.tool_result.accepted")
    accepted = await source.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "conditional-patch-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }), headers={"X-Request-ID": "req-model-conditional-patch"})
    assert accepted.status_code == 200, accepted.text
    async with asyncio.timeout(60):
        try:
            await asyncio.to_thread(control.acknowledged, read_delete, "test.tool_result.accepted", 30)
            for call, tool in zip(read_calls, ("call_patch_read_source", "call_patch_read_delete"), strict=True):
                assert "sha256:" not in case.tool_result(session, call + ":tool-call:" + tool)["content"]
            patch_calls = await case.plan(source, session, [
                _tool("apply_patch", {"input": patch, "explanation": "新增、删除和同根移动", "target": root}, "call_conditional_patch"),
                _tool("read_file", {"path": root + "/patch-created.txt"}, "call_edit_read"),
            ])
            edit_read = patch_calls[-1] + ":tool-call:call_edit_read"
            control.arm(edit_read, "test.tool_result.accepted")
        finally:
            control.release(read_delete, "test.tool_result.accepted")
        try:
            await asyncio.to_thread(control.acknowledged, edit_read, "test.tool_result.accepted", 30)
            receipt = json.loads(case.tool_result(session, patch_calls[0] + ":tool-call:call_conditional_patch")["content"])["result"]
            assert receipt["status"] == "success" and receipt["effect"] == "completed", receipt
            assert all(item["state"] == "published" for item in receipt["files"])
            assert receipt["target"] == root
            assert (source.workspace / "src/patch-created.txt").read_bytes() == b"created"
            assert "created" in case.tool_result(session, edit_read)["content"]
            following = await case.plan(source, session, [
                _tool("edit_file", {"file_path": root + "/patch-created.txt", "old_string": "created", "new_string": "edited"}, "call_conditional_edit"),
                _tool("write_file", {"file_path": root + "/written.txt", "content": "written\r\n"}, "call_conditional_write"),
                {"content": "已核实条件补丁、精确编辑和创建的统一发布回执"},
            ])
        finally:
            control.release(edit_read, "test.tool_result.accepted")
        opened = await wait_for_opened_message(source.client, accepted.json()["data"])
        await _completed(source.client, opened["job_id"])
    results = [message for message in case.request(following[-1])["messages"] if message["role"] == "tool"]
    assert len(results) == 6
    edited, written = (json.loads(message["content"])["result"] for message in results[4:])
    assert edited["status"] == "success" and edited["effect"] == "completed", edited
    assert written["status"] == "success" and written["files"][0]["state"] == "published", written
    assert receipt is not None
    assert (source.workspace / "src/patch-destination.txt").read_bytes() == b"new\n"
    assert (source.workspace / "src/patch-created.txt").read_bytes() == b"edited"
    assert (source.workspace / "src/written.txt").read_bytes() == b"written\r\n"
    assert not (source.workspace / "src/patch-source.txt").exists() and not (source.workspace / "src/patch-delete.txt").exists()
    response = await source.client.get("/api/v1/workspace/git/status")
    assert response.status_code == 200, response.text
    expected_names = ("patch-source.txt", "patch-destination.txt", "patch-delete.txt", "patch-created.txt", "written.txt")
    expected = {root + "/" + name for name in expected_names}
    data, = response.json()["data"]["repositories"]
    assert data["repository_id"] and expected <= {change["path"] for change in data["changes"]}
    # 后续用户编辑同一文件；详情必须显示 Git 现态而不是当时的后件。
    (source.workspace / "src/patch-created.txt").write_text("USER CURRENT\n", encoding="utf-8")
    detail = await source.client.get("/api/v1/workspace/git/comparison", params={
        "repository_id": data["repository_id"], "path": root + "/patch-created.txt", "comparison": "untracked",
    })
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["modified"] == "USER CURRENT\n"
    events = await read_job_trace(source.client, session, opened["job_id"])
    edits = [edit for event in events for edit in event["payload"].get("file_edits", [])]
    assert {edit["file_path"] for edit in edits} == {root + "/" + name for name in expected_names}
    from app.core.path_utils import get_session_path_resolver
    session_path = get_session_path_resolver(source.workspace / ".bkyd/sessions").resolve_session_node(session)
    assert not (session_path / "changes").exists()
    assert not (source.workspace / ".bkyd/cache/text_mutations").exists()
    await asyncio.to_thread(source.restart_backend)
    cold = await source.client.get("/api/v1/workspace/git/status")
    assert cold.status_code == 200 and expected <= {change["path"] for change in cold.json()["data"]["repositories"][0]["changes"]}, cold.text
    assert cold.json()["request_id"] == cold.headers["X-Request-ID"]
    wire = json.dumps(case.requests())
    assert all(str(node.workspace) not in wire for node in nodes.values())
    (artifacts / "model-conditional-patch.json").write_text(json.dumps({"receipt": receipt,
        "git_changes": response.json(), "events": events, "cold_git_changes": cold.json()}, ensure_ascii=False, indent=2) + "\n")


async def test_model_remote_text_mutations_preserve_owner_versions_and_source_changes(communication_triad):
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["b"], nodes["c"]
    raw = b"\xef\xbb\xbfTARGET old\r\n"
    (target.workspace / "src/remote-edit.txt").write_bytes(raw)
    (target.workspace / "src/remote-delete.txt").write_bytes(b"delete on target\n")
    names = ("remote-edit.txt", "remote-delete.txt", "remote-moved.txt", "remote-added.txt", "remote-written.txt")
    for name in names:
        (source.workspace / "src" / name).write_text("SOURCE DECOY " + name)
    # 每个用例拥有独立工作区，先提交源端基线再核远端操作没有产生本地变更。
    for args in (("init",), ("add", *(f"src/{name}" for name in names)), ("commit", "-m", "baseline")):
        await asyncio.to_thread(
            subprocess.run, ("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args),
            cwd=source.workspace, check=True, timeout=10, capture_output=True,
        )
    root = resource_display_uri(scope="workspace", scope_id=target.workspace_id, kind="files",
        tail_segments=("root", "src"), gateway_authority=target.gateway_id)
    session = await create_session(source.client, "模型远端条件写入")
    patch = "*** Begin Patch\n*** Update File: remote-edit.txt\n*** Move to: remote-moved.txt\n@@\n-\ufeffTARGET edited\n+\ufeffTARGET patched\n*** Delete File: remote-delete.txt\n*** Add File: remote-added.txt\n+target added\n*** End Patch"

    first_call, = await case.plan(source, session, [
        _tool("read_file", {"path": root + "/remote-edit.txt"}, "call_remote_text_read"),
    ])
    control = case.replay.control
    read_call = first_call + ":tool-call:call_remote_text_read"
    control.arm(read_call, "test.tool_result.accepted")
    accepted = await source.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "remote-text-mutation-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }), headers={"X-Request-ID": "req-model-remote-text"})
    assert accepted.status_code == 200, accepted.text
    async with asyncio.timeout(60):
        try:
            await asyncio.to_thread(control.acknowledged, read_call, "test.tool_result.accepted", 30)
            assert "old" in case.tool_result(session, read_call)["content"]
            edit_calls = await case.plan(source, session, [
                _tool("edit_file", {"file_path": root + "/remote-edit.txt", "old_string": "old", "new_string": "edited"}, "call_remote_text_edit"),
                _tool("read_file", {"path": root + "/remote-delete.txt"}, "call_remote_text_delete_read"),
            ])
            delete_read = edit_calls[-1] + ":tool-call:call_remote_text_delete_read"
            control.arm(delete_read, "test.tool_result.accepted")
        finally:
            control.release(read_call, "test.tool_result.accepted")
        try:
            await asyncio.to_thread(control.acknowledged, delete_read, "test.tool_result.accepted", 30)
            edited = json.loads(case.tool_result(session, edit_calls[0] + ":tool-call:call_remote_text_edit")["content"])["result"]
            assert edited["status"] == "success" and edited["effect"] == "completed", edited
            assert edited["files"][0]["path"] == root + "/remote-edit.txt"
            assert edited["files"][0]["content_hash"] == "sha256:" + hashlib.sha256(raw.replace(b"old", b"edited")).hexdigest()
            following = await case.plan(source, session, [
                _tool("apply_patch", {"input": patch, "target": root, "explanation": "在固定远端新增、删除和移动文本"}, "call_remote_text_patch"),
                _tool("write_file", {"file_path": root + "/remote-written.txt", "content": "target written\r\n"}, "call_remote_text_write"),
                _tool("read_file", {"path": root + "/remote-moved.txt"}, "call_remote_text_verify"),
                {"content": "远端条件写入完成"},
            ])
        finally:
            control.release(delete_read, "test.tool_result.accepted")
        opened = await wait_for_opened_message(source.client, accepted.json()["data"])
        await _completed(source.client, opened["job_id"])
    results = [message for message in case.request(following[-1])["messages"] if message["role"] == "tool"]
    patched, written = (json.loads(message["content"])["result"] for message in results[3:5])
    assert patched["status"] == "success" and patched["effect"] == "completed", patched
    assert [item["state"] for item in patched["files"]] == ["published"] * 4
    assert written["status"] == "success" and written["effect"] == "completed", written
    assert "TARGET patched" in results[5]["content"]
    assert len(results) == 6
    assert not (target.workspace / "src/remote-edit.txt").exists()
    assert not (target.workspace / "src/remote-delete.txt").exists()
    assert (target.workspace / "src/remote-moved.txt").read_bytes() == raw.replace(b"old", b"patched")
    assert (target.workspace / "src/remote-added.txt").read_bytes() == b"target added"
    assert (target.workspace / "src/remote-written.txt").read_bytes() == b"target written\r\n"
    for name in names:
        assert (source.workspace / "src" / name).read_text() == "SOURCE DECOY " + name
    response = await source.client.get("/api/v1/workspace/git/status")
    assert response.status_code == 200, response.text
    assert not any(change["path"].rsplit("/", 1)[-1] in names for change in response.json()["data"]["repositories"][0]["changes"])
    from app.core.path_utils import get_session_path_resolver
    session_path = get_session_path_resolver(source.workspace / ".bkyd/sessions").resolve_session_node(session)
    assert not (session_path / "changes").exists()
    assert not (target.workspace / ".bkyd/cache/text_mutations").exists()
    wire = json.dumps(case.requests(), ensure_ascii=False)
    assert all(str(node.workspace) not in wire for node in nodes.values())
    credential = FederationCredentialStore(storage_path=nodes["a"].gateway_root / "credentials/federation.json").get("rgw_c3_c")
    for path in ("/api/v1/resources/text-mutations", f"/api/v1/workspaces/{target.workspace_id}/resources/text-mutations"):
        denied = await target.client.post(path, json={"create": {"target": root + "/bypass.txt", "content": "forbidden"}},
            headers={"X-Local-Token": "", "X-Backyard-Federation-Token": credential.token})
        assert denied.status_code == 400, denied.text
        assert denied.json()["detail"] == "联邦文本修改必须通过独立 file_write grant relay"
    assert not (target.workspace / "src/bypass.txt").exists()
    readable = await source.client.post("/api/v1/resources/navigation", json={"uri": root + "/remote-moved.txt", "operation": "read"})
    assert readable.status_code == 200, readable.text
    assert readable.json()["data"]["content"] == raw.replace(b"old", b"patched").decode()
    (artifacts / "model-remote-text-mutations.json").write_text(json.dumps({"results": results, "git_changes": response.json()}, ensure_ascii=False, indent=2) + "\n")


def _prepare_media_workspace(context, model_port, gateway_port):
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    config_path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(config_path.read_text())
    for provider in config["settings"]["workspace"]["llm"]["providers"].values():
        profile_name = provider["config_ref"].removeprefix("#/profiles/")
        config["profiles"][profile_name]["settings"]["model_options"]["api_mode"]["model_info"]["supports_vision"] = True
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return workspace


@pytest.mark.parametrize("communication_triad", [{"prepare_workspace": _prepare_media_workspace}], indirect=True)
async def test_model_attachment_uri_reads_media_through_original_owner(communication_triad):
    import base64
    from io import BytesIO

    from PIL import Image

    from app.core.resource_uri import file_uri_child, parse_attachment_uri
    from tests.support.session_navigation.http_operations import (
        submit_navigation_operation,
    )

    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source = nodes["b"]
    session = await create_session(source.client, "附件 URI 媒体读取")
    image = BytesIO()
    Image.new("RGB", (900, 600), color="navy").save(image, format="PNG")
    original = image.getvalue()
    control = case.replay.control
    control.arm_match("attachment-ready", "thread.runtime.acquired", {"session_id": session})
    accepted = await source.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "artifact-media-trigger", "attachments": [{
            "file_id": "inline:media.png", "name": "media.png", "content_type": "image/png",
            "data_url": "data:image/png;base64," + base64.b64encode(original).decode(),
        }]}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    async with asyncio.timeout(60):
        try:
            await asyncio.to_thread(control.acknowledged_match, "attachment-ready")
            opened = await wait_for_opened_message(source.client, accepted.json()["data"])
            history = await source.client.post(f"/api/v1/sessions/{session}/history", json={
                "turn_ids": [opened["turn_id"]],
            })
            assert history.status_code == 200, history.text
            accepted_turn, = history.json()["data"]["items"]
            assert accepted_turn["turn_id"] == opened["turn_id"]
            accepted_message, = accepted_turn["user_messages"]
            attachment, = accepted_message["attachments"]
            file_id = attachment["file_id"]
            parsed = parse_attachment_uri(file_id, require_file=True)
            assert (parsed.scope_id, parsed.kind, parsed.gateway_authority) == (
                source.workspace_id, "attachments", source.gateway_id,
            )
            assert file_id == file_uri_child(attachment["directory_uri"], "original", "content")
            calls = await case.plan(source, session, [
                _tool("read_file", {"path": file_id}, "call_attachment_media"),
                {"content": "附件原件经原 owner 读取并完整投影给支持图像的 Provider。"},
            ])
        finally:
            control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": "attachment-ready"})
        await _completed(source.client, opened["job_id"])
    first_wire = json.dumps(case.request(calls[0])["messages"], ensure_ascii=False)
    assert "artifact-media-trigger" in first_wire and file_id in first_wire
    messages = case.request(calls[-1])["messages"]
    reply, = [message for message in messages if message["role"] == "tool"]
    assert reply["tool_call_id"] == "call_attachment_media"
    envelope, text = reply["content"]
    assert json.loads(envelope["text"]) == {"status": "success", "result": None}
    local_uri = parse_attachment_uri(file_id, local_gateway_id=source.gateway_id, require_file=True).display_uri
    assert text["type"] == "text" and local_uri in text["text"] and "invalid_encoding" not in text["text"]
    media = messages[-1]
    assert messages[-2] == reply and media["role"] == "user"
    label, preview = media["content"]
    assert label["type"] == "text" and reply["tool_call_id"] in label["text"]
    assert preview["type"] == "image_url"
    media_type, encoded = preview["image_url"]["url"].split(",", 1)
    assert media_type == "data:image/webp;base64"
    with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as decoded:
        assert decoded.format == "WEBP" and decoded.size == (900, 600)
        red, green, blue = decoded.convert("RGB").getpixel((450, 300))
        assert max(red, green, abs(blue - 128)) <= 5
    assert base64.b64encode(original).decode() not in json.dumps(messages)
    await asyncio.to_thread(source.restart_backend)
    receipts = []
    for variant in ("original", "thumbnail"):
        response = await source.client.get(f"/api/v1/sessions/{session}/attachments/content", params={
            "file_id": file_id, "variant": variant, "max_edge": 512,
        })
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"]
        if variant == "original":
            assert response.content == original and response.headers["content-type"] == "image/png"
        else:
            with Image.open(BytesIO(response.content)) as thumbnail:
                assert thumbnail.size == (512, 341)
        receipts.append({"variant": variant, "bytes": len(response.content), "mime": response.headers["content-type"]})
    navigation = await source.client.post("/api/v1/resources/navigation", json={
        "uri": file_id, "operation": "read", "read_format": "auto",
    })
    assert navigation.status_code == 200, navigation.text
    assert base64.b64decode(navigation.json()["data"]["content"]) == original
    assert "content_hash" not in navigation.json()["data"]
    assert navigation.headers["X-Request-ID"] == navigation.json()["request_id"]
    assert all(str(node.workspace) not in json.dumps(case.requests()) for node in nodes.values())
    deleted = await submit_navigation_operation(source.client, "delete_session", target_node_id=session, wait_for_settlement=True)
    assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
    missing = await source.client.get(f"/api/v1/sessions/{session}/attachments/content", params={"file_id": file_id, "variant": "original"})
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"] == f"Session {session} not found"
    (artifacts / "model-attachment-uri.json").write_text(json.dumps({"uri": file_id, "tool": reply, "media": media, "variants": receipts,
        "deletion": deleted, "after_delete": missing.json()}, ensure_ascii=False, indent=2) + "\n")
