from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message
from tests.support.trace import get_trace_payload
from tests.support.workspaces import prepare_test_workspace

WEB_SEARCH_SKILL_NAME = "web-search-fetch"
WEB_SEARCH_WORKSPACE_TEMPLATE_ITEMS = ("AGENTS.md",)


@pytest.fixture(scope="module")
def e2e_workspace_root_path(
    request: pytest.FixtureRequest,
) -> str:
    project_root = Path.cwd().resolve()
    tests_root = project_root / "tests" / "e2e"
    test_file_path = Path(request.node.fspath).resolve()
    relative_test_path = test_file_path.relative_to(tests_root).with_suffix("")
    workspace_root = (
        project_root / "out" / "tests" / "e2e" / relative_test_path / "workspace"
    )
    template_root = (
        project_root
        / "tests"
        / "fixtures"
        / "workspaces"
        / "custom_tool_test_workspace"
    )
    prepare_test_workspace(
        workspace_root=workspace_root,
        template_root=template_root,
        template_items=WEB_SEARCH_WORKSPACE_TEMPLATE_ITEMS,
    )
    shutil.copytree(
        project_root / "resources" / "skills" / WEB_SEARCH_SKILL_NAME,
        workspace_root / ".bkyd" / "skills" / WEB_SEARCH_SKILL_NAME,
    )
    return str(workspace_root)


def _json_object_from_text(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise AssertionError(f"未在文本中找到 JSON object: {text!r}")
    parsed = json.loads(text[start : end + 1])
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
@pytest.mark.parametrize("profile", [None, "direct"], ids=["workspace", "direct"])
async def test_model_searches_web_then_fetches_selected_result(
    client: httpx.AsyncClient, profile: str | None,
) -> None:
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Web Search Fetch E2E"},
    )
    assert create_response.status_code == 200
    session_id = create_response.json()["data"]["session_id"]

    # 两种策略均检索相同的官网，避免把无关站点排名或可达性当作网络选路的差异。
    query = "site:python.org Python documentation"
    prompt = (
        "请先读取当前工作区 AGENTS.md。根据其中说明找到并完整读取 Web 搜索与网页抓取 skill，"
        "然后必须发起真实扩展工具调用，不能只描述。"
        f"先调用 web_search，query='{query}'，"
        "max_results=3，search_type='text'，time_range=null。"
        "优先选择结果中 python.org 的 URL；如果没有才选择第一条 URL。"
        "再调用 fetch_webpage 抓取这个 URL，"
        "max_chars_per_page=2000。"
        "最终只回复一个 JSON 对象：search_result_count 使用搜索实际返回数量；"
        "fetched_url、status_code、title 使用抓取页面的实际字段；"
        "content_contains_python 表示抓取 output 预览忽略大小写后是否包含 python。不要解释。"
    )
    if profile:
        prompt += f"两次网页工具调用均显式传入 network_profile='{profile}'。"
    else:
        prompt += "两次网页工具调用均省略 network_profile，使用各自默认值。"
    message_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": prompt},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert message_response.status_code == 200
    job_id = message_response.json()["data"]["job_id"]
    job = await wait_for_job_done(client, job_id, max_attempts=180)
    assert job["status"] in {"completed", "succeeded"}

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200
    result = _json_object_from_text(
        last_assistant_message(messages_response.json()["data"]["items"])
    )
    assert result["search_result_count"] >= 1
    assert result["status_code"] == 200
    assert str(result["fetched_url"]).startswith(("http://", "https://"))
    assert result["content_contains_python"] is True
    assert str(result["title"]).strip()

    traces_response = await client.get(f"/api/v1/sessions/{session_id}/traces")
    assert traces_response.status_code == 200
    traces = traces_response.json()["data"]["items"]
    loaded = [
        json.loads(get_trace_payload(trace)["result"]) for trace in traces
        if trace.get("type") == "tool_call_end" and get_trace_payload(trace).get("tool_name") == "skill_load"
    ]
    assert any(result["status"] == "success" and result["result"]["name"] == WEB_SEARCH_SKILL_NAME
               and result["result"]["status"] == "loaded" for result in loaded)
    for tool_name in ("web_search", "fetch_webpage"):
        tool_starts = [
            trace
            for trace in traces
            if trace.get("type") == "tool_call_start"
            and get_trace_payload(trace).get("tool_name") == tool_name
        ]
        assert tool_starts
        if profile:
            assert get_trace_payload(tool_starts[-1])["args"]["network_profile"] == profile
        assert tool_starts[-1].get("skill_names", []) == [WEB_SEARCH_SKILL_NAME]
        assert (
            get_trace_payload(tool_starts[-1]).get("invocation_tool_name")
            == EXTENSION_TOOL_INVOKER_NAME
        )

    fetch_ends = [
        trace
        for trace in traces
        if trace.get("type") == "tool_call_end"
        and get_trace_payload(trace).get("tool_name") == "fetch_webpage"
    ]
    assert fetch_ends
    fetch_result = json.loads(str(get_trace_payload(fetch_ends[-1])["result"]))
    assert fetch_result["status"] == "success"
    fetch_result = fetch_result["result"]
    assert fetch_result["network_profile"] == (profile or "workspace")
    page = fetch_result["pages"][0]
    assert page["full_content"]["read_path"].startswith("backyard://")
    assert "python" in fetch_result["output"].lower()
