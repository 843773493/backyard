"""真实三 Gateway、项目记忆、用户文件和记忆工具共享选择，模型出口精确回放。"""

import json
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

import commentjson

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_memory_interaction import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_memory_interaction import (
    memory_network as memory_network,  # noqa: PLC0414
)
from tests.integration.clients.web.test_memory_interaction import (
    memory_replay as memory_replay,  # noqa: PLC0414
)
from tests.integration.gateway.test_gateway_config_source_network import _edit_request
from tests.integration.gateway.test_memory_observation import _select, _write
from tests.integration.gateway.test_user_data_import import PREFIX, _skill
from tests.integration.gateway.test_user_data_routing import (
    third_gateway as third_gateway,  # noqa: PLC0414
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.communication.cases import _tool
from tests.support.e2e_control.harness import control_request


def test_memory_source_agrees_across_management_tool_and_model(memory_network, third_gateway):
    network, replay, endpoint = memory_network
    client, last = network.clients
    gateway, last_id = network.gateway_ids
    source, source_home = third_gateway
    remote = source.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    artifacts = network.context.artifacts_dir
    topology = json.loads((artifacts / "topology.json").read_text())

    def pair(consumer, owner, identity):
        consumer.post("/api/gateway/remote-gateways", json={
            "name": "记忆来源", "host": "127.0.0.1", "port": 22, "username": "memory",
            "private_key_path": topology["private_key"], "remote_gateway_port": owner.base_url.port,
        }).raise_for_status()
        directory = consumer.get("/api/gateway/management/gateways").raise_for_status().json()["data"]
        peer, = [item for item in directory["items"] if item["gateway_id"] == identity]
        return {"gateway_id": identity, "connection_id": peer["gateway_connection_id"]}

    target = pair(client, source, remote)
    _select(source, pair(source, last, last_id))
    _write(last, last_id, "personal-only-c")
    headers = {"X-Backyard-Target-Gateway-Id": gateway, "X-Backyard-Workspace-Id": network.workspace_id}
    _write(client, gateway, "personal-only-a")
    _write(source, remote, "personal-only-b")
    project = "project-stays-a"
    client.post("/api/v1/agent-memory/writes/" + uuid4().hex, headers=headers, json={
        "action": "create", "audience": "workspace", "text": project,
    }).raise_for_status()
    (source_home / "AGENTS.md").write_text("instruction-stays-b", encoding="utf-8")
    _skill(source_home, "skill-stays-b", "skill-body-b")
    evidence = []

    def write_permission(enabled):
        client.patch("/api/v1/tools/selection", headers=headers, json={
            "agent_id": "memory", "changes": [
                {"tool_id": "manage_memory", "execution_enabled": enabled, "model_visible": False},
            ],
        }).raise_for_status()

    def invoke_memory(name, arguments, *, revoke=False, switch_on_approval=False):
        session = client.post("/api/v1/sessions", headers=headers, json={"agent_id": "memory"}).raise_for_status().json()["data"]
        sid = session["session_id"]
        first, last = control_request(json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "plan_chat", "model": "browser-chat-tool-loop-stub", "url": endpoint,
            "session_id": sid, "thread_id": session["thread_id"], "responses": [
                {"response_id": name, "deltas": [{"role": "assistant"}, _tool(
                    "invoke_extension_tool", {"tool_name": name, "arguments": arguments}, "memory-default",
                )], "finish_reason": "tool_calls"},
                {"response_id": "done", "deltas": [{"role": "assistant", "content": "已核对"}], "finish_reason": "stop"},
            ],
        })
        if revoke:
            replay.control.arm(first, "model.response_ready")
        sent = client.post(f"/api/v1/sessions/{sid}/messages", headers=headers, json=with_message_run_operation_id({
            "message": {"content": arguments.get("text", "读取默认记忆")}, "run": {"mode": "single_agent", "agent_id": "memory"},
        })).raise_for_status()
        job = sent.json()["data"]["job_id"]
        if revoke:
            try:
                replay.control.acknowledged(first, "model.response_ready")
                write_permission(False)
            finally:
                replay.control.release(first, "model.response_ready")
        deadline = time.monotonic() + 60
        if switch_on_approval:
            path = f"/api/v1/jobs/{job}/approvals"
            while not (approvals := client.get(path, headers=headers).raise_for_status().json()["data"]):
                assert time.monotonic() < deadline
                time.sleep(.1)
            approval, = approvals
            action, = approval["actions"]
            assert json.loads(action["description"]) == {**arguments, "target": target}
            assert action["allowed_decisions"] == ["approve", "reject"]
            _select(client)
            client.post(path, headers=headers, json={
                "command_id": uuid4().hex, "checkpoint_id": approval["checkpoint_id"],
                "responses": [{"approval_id": approval["approval_id"], "decisions": [
                    {"tool_call_id": action["tool_call_id"], "type": "approve"},
                ]}],
            }).raise_for_status()
        while True:
            state = client.get(f"/api/v1/jobs/{job}", headers=headers).raise_for_status().json()["data"]
            if state["status"] == "completed":
                break
            assert time.monotonic() < deadline and state["status"] not in {"failed", "cancelled", "execution_lost"}, state
            time.sleep(.2)

        def messages(call):
            return json.loads((replay.artifacts / f"{call}.json").read_text())["request"]["messages"]

        tool, = [message for message in messages(last) if message["role"] == "tool"]
        assert tool["tool_call_id"] == "memory-default"
        # 撤权后扩展信封在进入记忆服务之前就拒绝调用，没有记忆写入回执。
        result = json.loads(tool["content"])
        if not revoke:
            result = result["result"]
        evidence.append({"request_id": sent.headers["X-Request-ID"], "calls": [first, last], "tool": result})
        (artifacts / "joint.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        return json.dumps(messages(first), ensure_ascii=False), result

    def read_memory():
        wire, result = invoke_memory("read_memory", {})
        return wire, {entry["text"]: entry["target"] for entry in result["entries"]}

    def select_remote(enabled=True):
        _select(client, target, enabled=enabled)
        # 配置生效和原连接重连相互独立。只在原连接恢复后核实三项资源。
        deadline = time.monotonic() + 20
        while True:
            status = client.get(PREFIX + "/status").raise_for_status().json()["data"]
            assert status["source"] == target
            route, = [row for row in status["directory"]["items"] if row["gateway_connection_id"] == target["connection_id"]]
            if route["status"] == "connected":
                return
            assert time.monotonic() < deadline, route
            time.sleep(.1)

    select_remote()
    # 第一轮启动 Workspace 的常驻用户资源观察，未就绪时显式工具仍由目标库处理。
    _, initial = read_memory()
    assert set(initial) == {project, "personal-only-b"}
    for enabled in (True, False, True):
        if len(evidence) > 1:
            select_remote(enabled)
        for kind, marker in (("skills", "skill-body-b"), ("instructions", "instruction-stays-b")):
            files = client.get(PREFIX + "/files", params={"kind": kind}).raise_for_status().json()["data"]
            assert files["target_gateway_id"] == remote and any(marker in f["text"] for f in files["files"])
        memory = client.get(PREFIX + "/files", params={"kind": "memory"})
        if enabled:
            data = memory.raise_for_status().json()["data"]
            assert data["target_gateway_id"] == remote and [f["text"] for f in data["files"]] == ["personal-only-b"]
        else:
            assert memory.status_code == 409
        wire, entries = read_memory()
        assert "personal-only-a" not in wire and ("personal-only-b" in wire) == enabled
        assert all(marker in wire for marker in (project, "instruction-stays-b", "skill-stays-b"))
        assert entries[project]["workspace_id"] == network.workspace_id and entries[project]["gateway_id"] == gateway
        assert set(entries) == ({project, "personal-only-b"} if enabled else {project})
        if enabled:
            assert entries["personal-only-b"]["gateway_id"] == remote
            assert entries["personal-only-b"]["connection_id"] == target["connection_id"]

    def personal(owner, identity):
        data = owner.post("/api/gateway/agent-memory/read", json={}, headers={
            "X-Backyard-Target-Gateway-Id": identity,
        }).raise_for_status().json()["data"]
        return {entry["text"] for entry in data["entries"]}

    preview = client.get(PREFIX + "/import/preview").raise_for_status().json()["data"]
    manual, = [entry for entry in preview["items"] if entry["kind"] == "memory"]
    assert manual["source_text"] == "personal-only-a" and manual["state"] == "create"

    _, denied = invoke_memory("manage_memory", {
        "action": "create", "audience": "home", "text": "撤权后不允许写入",
    }, revoke=True)
    assert denied["error"]["code"] == "permission_denied" and denied["result"] is None
    assert "manage_memory" in denied["error"]["message"]
    assert personal(source, remote) == {"personal-only-b"}
    write_permission(True)

    def maintain(**arguments):
        _, result = invoke_memory("manage_memory", arguments)
        assert result["operation_id"] != manual["operation_id"]
        return result

    # 各库在相同入口核验版本。只计算当前发起工作区的实际写入，不计预置条目。
    project_target = {"gateway_id": gateway, "workspace_id": network.workspace_id, "connection_id": None}
    for audience, expected, database in (
        ("workspace", project_target, network.workspace_roots[0] / ".bkyd/agent-memory.sqlite"),
        ("home", target, source_home / "state/agent-memory.sqlite"),
        ("home", {"gateway_id": gateway, "connection_id": None}, network.gateway_homes[0] / "state/agent-memory.sqlite"),
    ):
        if audience == "home" and expected["gateway_id"] == gateway:
            _select(client)
        saved = maintain(action="create", audience=audience, text="长期工作约定")
        assert saved["status"] == "committed" and saved["target"] == expected
        entry = {"memory_id": saved["memory_id"], "target": expected}
        edited = maintain(action="update", text="更正后的约定", expected_version=saved["version"], **entry)
        assert edited["status"] == "committed" and edited["version"] == saved["version"] + 1
        conflict = maintain(action="delete", expected_version=saved["version"], **entry)
        assert conflict["status"] == "error" and conflict["reason"] in {"conflict", "MemoryWriteConflict"}, conflict
        _, current = invoke_memory("read_memory", entry)
        assert current["text"] == "更正后的约定" and current["target"] == expected
        deleted = maintain(action="delete", expected_version=current["version"], **entry)
        assert deleted["status"] == "committed" and deleted["version"] == current["version"] + 1
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as owner:
            operations = owner.execute("SELECT operation_id FROM memory_write_receipts WHERE actor=?",
                                       (f"{gateway}/{network.workspace_id}",)).fetchall()
        assert {operation for operation, in operations} == {saved["operation_id"], edited["operation_id"], deleted["operation_id"]}
        assert len(operations) == 3

    stale = client.post(PREFIX + "/import/confirm", json={
        "operation_id": manual["operation_id"], "preview_token": manual["preview_token"], "replace": False,
    }).raise_for_status().json()["data"]
    assert stale["state"] == "conflict"
    # 只有显式策略暂停。恢复后按已展示的原目标复核，不能改投刚选中的本机。
    path = "/api/v1/config/sources/workspace_root_mutable_override"
    current = client.get(path, headers=headers).raise_for_status().json()["data"]
    config = commentjson.loads(current["jsonc"])
    # 本次只调整记忆 Agent 的确认策略，工作区全局工具限制需要重启。
    agent = config["settings"]["workspace"].setdefault("agents", {}).setdefault("memory", {})
    agent.setdefault("tools", {})["confirmation_required"] = ["manage_memory"]
    edit = {**_edit_request(current, json.dumps(config), uuid4().hex), "workspace_id": network.workspace_id}
    applied = client.put(path, headers=headers, json=edit).raise_for_status().json()["data"]
    assert applied["edit"]["state"] == "active"
    select_remote()
    _, switched = invoke_memory("manage_memory", {
        "action": "create", "audience": "home", "text": "不能改投",
    }, switch_on_approval=True)
    assert switched["status"] == "error" and "来源已变更" in switched["message"], switched
    assert personal(client, gateway) == {"personal-only-a"}
    assert personal(source, remote) == {"personal-only-b"}
    assert personal(last, last_id) == {"personal-only-c"}
