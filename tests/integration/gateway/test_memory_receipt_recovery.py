"""真实 Thread 跨 Gateway 写入和重新查询；仅在入口的 HTTP 输出注入回执故障。"""

import json
import re

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.communication.cases import (
    FederatedCommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 使用原三端装具
)


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{
    "gateway_asgi_apps": {"a": "tests.integration.gateway.memory_receipt_fault:app"},
}], indirect=True)
async def test_truncated_write_and_failed_verification_never_replay(
    request: pytest.FixtureRequest, communication_triad: FederatedCommunicationCase,
) -> None:
    case = communication_triad
    source, remote = case.nodes["a"], case.nodes["c"]
    owner = {"gateway_id": remote.gateway_id, "workspace_id": remote.workspace_id, "connection_id": "rgw_c3_c"}
    body = {"action": "create", "audience": "workspace", "text": "回执故障期间仍然只能写入一次", "target": owner}
    created = await source.client.post("/api/v1/sessions", json={"title": "验证跨端记忆回执", "agent_id": "memory"})
    session = created.raise_for_status().json()["data"]["session_id"]

    async def invoke(name: str, arguments: dict, key: str) -> dict:
        call, _ = await case.plan(source, session, [
            _tool("invoke_extension_tool", {"tool_name": name, "arguments": arguments}, key),
            {"content": "已核对操作状态"},
        ])
        sent = await source.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": key}, "run": {"mode": "single_agent", "agent_id": "memory"},
        }))
        job = sent.raise_for_status().json()["data"]["job_id"]
        await _completed(source.client, job)
        return json.loads(case.tool_result(session, f"{call}:tool-call:{key}")["content"])["result"]

    lost = await invoke("manage_memory", body, "original-write")
    assert lost["status"] == "unknown" and lost["reason"] == "invalid_receipt", lost
    identity = lost["operation_id"]
    lookup = {"write_operation_id": identity}
    failed = await invoke("read_memory", lookup, "lookup-failed")
    assert failed["status"] == "unknown" and failed["reason"] == "http_error", failed
    assert failed["request_id"] != lost["request_id"]
    recovered = await invoke("read_memory", lookup, "lookup-recovered")
    assert recovered["status"] == "committed", recovered
    assert all(result["operation_id"] == identity and result["target"] == owner and "text" not in result
               for result in (lost, failed, recovered))
    view = (await remote.client.post("/api/v1/agent-memory/read", json={}, headers={
        "X-Backyard-Target-Gateway-Id": remote.gateway_id,
        "X-Backyard-Workspace-Id": remote.workspace_id,
        "X-Backyard-Memory-Workspace-Id": remote.workspace_id,
    })).raise_for_status().json()["data"]
    assert view["entries"] == [{"memory_id": recovered["memory_id"], "version": recovered["version"], "text": body["text"]}]
    artifacts = TestRunContext.from_test_file(request.node.path).prepare().artifacts_dir
    path = f"/api/v1/agent-memory/writes/{identity}"
    hops = {}
    for label, log in (("entry", "gateway-a/gateway"), ("target", "gateway-c/gateway"), ("owner", "backend-c/c3-backend")):
        lines = (artifacts / f"{log}.stderr.log").read_text(encoding="utf-8").splitlines()
        hops[label] = [match.groups() for line in lines if "logger=uvicorn.access" in line and path in line
                       if (match := re.search(r'request_id="([^"]+)".*"(POST|GET) [^"]+" (\d+)', line))]
    (artifacts / "memory-receipts.json").write_text(json.dumps({
        "write": lost, "verification": failed, "recovery": recovered, "hops": hops,
    }, indent=2), encoding="utf-8")
    assert [method for _, method, _ in hops["entry"]] == ["POST", "GET", "GET", "GET"], hops
    assert [status for _, _, status in hops["entry"]] == ["200", "404", "404", "200"]
    assert [row[0] for row in hops["entry"][:3]] == [lost["request_id"], lost["request_id"], failed["request_id"]]
    assert len({row[0] for row in hops["entry"]}) == 3
    for label in ("target", "owner"):
        assert hops[label] == [(request_id, method, "200") for request_id, method, _ in hops["entry"]], hops
