"""核验真实 Agent 的 Python 工具结果、失败后续跑及冷读历史。"""

from __future__ import annotations

import json

import pytest

from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - fixture 沿当前文件隔离
)


@pytest.fixture(autouse=True)
def local_model_metadata(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")


async def test_python_tool_result_preserves_streams_without_interpreter_locator(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "Python 结果位置边界")
    calls = await case.plan(session, [
        _tool("python_exec", {"code": (
            "import sys\nfrom pathlib import Path\n"
            "Path('python-result-proof.txt').write_text('target workspace\\n')\n"
            "print('python stdout Ω')\nprint('python stderr Ω', file=sys.stderr)"
        )}, "call_python_result"), {"content": "Python 结果验证完成"},
    ])
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "python-result-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    accepted_data = accepted.json()["data"]
    job_id = accepted_data["job_id"]
    turn_id = accepted_data["turn_id"]
    await _completed(case.client, job_id)
    assert "python_exec" in {entry["function"]["name"] for entry in case.request(calls[0])["tools"]}
    tool_results = [message for message in case.request(calls[-1])["messages"] if message["role"] == "tool"]
    result, = [json.loads(message["content"])["result"] for message in tool_results]
    assert result == {"returncode": 0, "stdout": "python stdout Ω\n", "stderr": "python stderr Ω\n"}
    assert str(case.workspace) not in json.dumps(result, ensure_ascii=False)
    assert len(tool_results) == 1
    assert (case.workspace / "python-result-proof.txt").read_text() == "target workspace\n"

    async def events():
        response = await case.client.get(
            f"/api/v1/sessions/{session}/turns/{turn_id}/message-stream/events",
        )
        assert response.status_code == 200, response.text
        payload = response.json()["data"]
        wire = json.dumps(payload, ensure_ascii=False)
        assert "python stdout Ω" in wire and "python stderr Ω" in wire
        assert "python_executable" not in wire
        return payload

    async def history():
        response = await case.client.post(f"/api/v1/sessions/{session}/history", json={
            "turn_ids": [turn_id], "tool_call_ids": [canonical_tool_call_id],
            "include": ["tool_call", "tool_result"],
        })
        assert response.status_code == 200, response.text
        payload = response.json()["data"]
        detail, = payload["items"]
        result, = [part for part in detail["response_items"] if part["kind"] == "tool_result"]
        source = result["source"]
        assert source["item_id"] and source["model_call_id"] == calls[0]
        assert provider_tool_call_id(ItemProjectionIdentity(model_call_id=source["model_call_id"]),
                                     result["tool_call_id"]) == tool_results[0]["tool_call_id"]
        assert json.loads(result["result"]) == json.loads(tool_results[0]["content"])
        assert "python_executable" not in json.dumps(payload)
        return payload

    before = await events()
    completed, = [event["payload"] for event in before if event["type"] == "tool.completed"]
    assert completed["tool_name"] == "python_exec"
    canonical_tool_call_id = completed["tool_call_id"]
    before_history = await history()
    await case.hard_restart()
    assert await events() == before
    assert await history() == before_history
    case.record("python-tool-result", {
        "provider_tool_results": tool_results, "events": before, "history": before_history,
    })


async def test_python_script_failures_return_to_model_without_ending_turn(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "Python 工具失败后续跑")
    missing_module = "backyard_python_test_missing_module"
    calls = await case.plan(session, [
        _tool("python_exec", {"code": (
            "import sys\n"
            "print('Debugger warning', file=sys.stderr)\n"
            f"import {missing_module}\n"
        )}, "call_python_import_failure"),
        _tool("python_exec", {
            "code": "import time\nprint('before timeout', flush=True)\ntime.sleep(30)",
            "timeout_seconds": 1,
        }, "call_python_timeout"),
        _tool("python_exec", {"code": (
            "from math import isqrt\n"
            "n = 789135489\n"
            "def prime(k):\n"
            "    return all(k % d for d in range(2, isqrt(k) + 1))\n"
            "print(next(k for delta in range(n) for k in (n - delta, n + delta) if prime(k)))"
        )}, "call_python_stdlib"),
        {"content": "最近的质数是 789135509。"},
    ])
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "找出 789135489 最近的质数"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    data = accepted.json()["data"]
    await _completed(case.client, data["job_id"])

    provider_results = []
    for call in calls[1:]:
        message = [m for m in case.request(call)["messages"] if m["role"] == "tool"][-1]
        provider_results.append(json.loads(message["content"])["result"])
    import_failure, timeout, success = provider_results
    cause = f"ModuleNotFoundError: No module named '{missing_module}'"
    assert import_failure["result"] == f"{cause}（退出码 1）"
    assert import_failure["returncode"] == 1
    stderr = import_failure["diagnostics"]["stderr"]
    assert "Debugger warning\nTraceback (most recent call last):" in stderr
    assert cause in stderr
    assert timeout["result"] == "Python 代码执行超时（1s）"
    assert timeout["returncode"] != 0
    assert timeout["diagnostics"]["stdout"] == "before timeout\n"
    assert success == {"returncode": 0, "stdout": "789135509\n", "stderr": ""}

    turn_id = data["turn_id"]
    response = await case.client.get(f"/api/v1/sessions/{session}/turns/{turn_id}/message-stream/events")
    assert response.status_code == 200, response.text
    events = response.json()["data"]
    assert not any(event["type"] == "stream.failed" for event in events)
    completed = [event["payload"] for event in events if event["type"] == "tool.completed"]
    assert [entry["status"] for entry in completed] == ["failed", "failed", "completed"]
    assert [json.loads(entry["result"])["result"] for entry in completed] == provider_results
    history = await case.client.post(f"/api/v1/sessions/{session}/history", json={
        "turn_ids": [turn_id], "tool_call_ids": [entry["tool_call_id"] for entry in completed],
        "include": ["tool_call", "tool_result", "final_response"],
    })
    assert history.status_code == 200, history.text
    detail, = history.json()["data"]["items"]
    results = [item for item in detail["response_items"] if item["kind"] == "tool_result"]
    assert [item["tool_outcome"] for item in results] == ["failure", "failure", "success"]
    assert [json.loads(item["result"])["result"] for item in results] == provider_results
    assert "789135509" in detail["final_response"]
    case.record("python-script-failure-recovery", {"provider_results": provider_results, "events": events})
