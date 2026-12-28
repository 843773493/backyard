"""真实 Gateway、浏览器插件和 Agent 强退。模型使用精确回放，页面提交由独立 HTTP 端点计数。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.integration.backend.sessions.rollout_context.test_tool_continuation_recovery import (
    _restart_during_recovery,
    _wait_pending_result,
)
from tests.integration.backend.sessions.test_communication_observation_recovery import (
    _message,
    _tool_results,
)
from tests.integration.backend.sessions.test_persistent_tasks import _sql
from tests.support.api_helpers import create_session
from tests.support.communication.cases import CommunicationCase, _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.http_server import running_http_server
from tests.support.ports import integration_ports_for_file
from tests.support.resource_owners.lease_storage import read_lease_snapshot


@pytest.fixture
def order_page(request: pytest.FixtureRequest) -> Iterator[tuple[str, list[str]]]:
    orders = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            # 同步提交让页面动作返回前已取得服务端分配的订单号。
            self.wfile.write(b"""<title>ready</title><button id="buy">buy</button>
<script>document.querySelector('#buy').onclick = () => {
  const request = new XMLHttpRequest();
  request.open('POST', '/order', false);
  request.send();
  document.title = request.responseText;
};</script>""")

        def do_POST(self) -> None:
            orders.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f"order-{len(orders)}".encode())

    port = integration_ports_for_file(request.node.path).port(62)
    with running_http_server(ThreadingHTTPServer(("127.0.0.1", port), Handler)):
        yield f"http://127.0.0.1:{port}/", orders


_MEDIA = {
    "resources": True, "backend_asgi_app": "tests.support.e2e_control.media_timing_backend_app:app",
}


@pytest.mark.parametrize(("window", "phase", "at_crash", "communication_case"), [
    pytest.param("before", "test.media.lease_acquire", "active", _MEDIA, id="before"),
    pytest.param("received", "test.media.browser_request", "dispatching", _MEDIA, id="received"),
    pytest.param("confirmed", "canonical.tool_result.before_commit", "released", {
        "resources": True, "backend_asgi_app": "tests.integration.backend.sessions.rollout_context._pending_write_app:app",
    }, id="confirmed"),
], indirect=["communication_case"])
async def test_browser_click_hard_restart(
    communication_case: CommunicationCase, order_page: tuple[str, list[str]],
    window: str, phase: str, at_crash: str,
) -> None:
    case = communication_case
    url, orders = order_page
    session = await create_session(case.client, "页面只提交一次")
    created = await case.client.post("/api/v1/resources/browsers", json={
        "session_id": session, "retention_scope": "workspace", "url": url,
    })
    assert created.status_code == 200, created.text
    rid = created.json()["data"]["resource_id"]
    first, final = await case.plan(session, [
        _tool("invoke_extension_tool", {
            "tool_name": "clickElement", "arguments": {"pageId": rid, "selector": "#buy"},
        }, "place-order"),
        {"content": "核对结束"},
    ])
    thread = case.planned_calls[first]["thread_id"]
    operation = first + ":tool-call:place-order"
    database = case.main_thread_node(session) / "rollout/index.sqlite"
    control = case.replay.control
    expected = [] if window == "before" else ["/order"]

    def lease():
        ledger = read_lease_snapshot(case.workspace / ".bkyd/resources.sqlite")
        current, = [row for row in ledger["leases"] if row["resource_id"] == rid and row["operation_id"] == "place-order"]
        assert (current["holder_session_id"], current["holder_thread_id"]) == (session, thread)
        return current

    with ExitStack() as barriers:
        control.arm(operation, phase)
        barriers.callback(control.release, operation, phase)
        if window == "confirmed":
            checkpoint_phase = "test.tool_checkpoint.before_accept"
            control.arm(thread, checkpoint_phase)
            barriers.callback(control.release, thread, checkpoint_phase)
        dispatch = await _message(case, session, "只点击一次提交按钮")
        if window == "confirmed":
            await _wait_pending_result(case, thread, database)
        else:
            await asyncio.to_thread(control.acknowledged, operation, phase, 40)
        assert not _tool_results(database, operation)
        initial = lease()
        case.record("before-crash", {"lease": initial, "orders": orders, "pid": case.backend.process.pid,
                                     "events": control.events, "dispatch": dispatch})
        assert initial["status"] == at_crash and orders == expected
        await _restart_during_recovery(case, session, dispatch)

    current = (await case.client.get(f"/api/v1/resources/{rid}")).raise_for_status().json()["data"]
    recovered = lease()
    history = (await case.client.post(f"/api/v1/sessions/{session}/history", json={})).raise_for_status().json()["data"]
    case.record("after-crash", {"lease": recovered, "orders": orders, "pid": case.backend.process.pid,
                                "resource": current, "events": control.events, "history": history})
    assert orders == expected and recovered["lease_id"] == initial["lease_id"]
    assert recovered["status"] == ("reconcile_required" if window == "received" else "released")
    assert current["reconciliation_status"] == ("reconcile_required" if window == "received" else "verified")
    metadata = current["metadata"]
    assert metadata["operation_revision"] == len(expected)
    if expected:
        receipt = metadata["last_operation"]
        assert (receipt["action"], receipt["status"], receipt["actor"], receipt["operation_revision"]) == (
            "click", "completed", "agent", 1,
        )
        assert metadata["title"] == "order-1"
    else:
        assert metadata.get("last_operation") is None and metadata["title"] == "ready"

    # 浏览器回执不能替代缺失的工具历史。旧执行不自动续接，下一次显式提问仍须提醒核实。
    assert _sql(case.workspace, session, thread, "SELECT job_id,outcome FROM executions") == [
        (dispatch["job_id"], "execution_lost"),
    ]
    turn, = history["items"]
    call, = turn["response_items"]
    assert (turn["job_id"], call["tool_call_id"], call["kind"]) == (dispatch["job_id"], "place-order", "tool_call")
    assert call["tool_outcome"] is None and call["result"] is None
    continued = await _message(case, session, "核对之前的操作，不要再次点击")
    await _completed(case.client, continued["job_id"])
    assert not _tool_results(database, operation)
    messages = case.request(final)["messages"]
    assert sum(message["role"] == "user" and message["content"] == "只点击一次提交按钮" for message in messages) == 1
    tool, = [message for message in messages if message["role"] == "tool"]
    assert tool["tool_call_id"] == "place-order"
    assert "结果未知，可能已执行" in tool["content"] and "禁止自动重试" in tool["content"]
    assert [event["operation_id"] for event in control.events if event["phase"] == "model.request_received"] == [first, final]
    assert [event["operation_id"] for event in control.events if event["phase"] == "agent.tool.before_invoke"] == [operation]
    assert lease()["status"] == recovered["status"]
    stopped = await case.client.post(f"/api/v1/resources/{rid}/stop", json={"expected_revision": current["owner_revision"]})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["reconciliation_status"] == "verified"
    settled = lease()
    case.record("after-stop", {"lease": settled, "orders": orders, "tool": tool, "events": control.events})
    assert settled["status"] == ("settled" if window == "received" else "released")
    assert orders == expected
