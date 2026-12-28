from __future__ import annotations

import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from tests.e2e.system.agent.live_tools.harness import LiveTools, ToolRun, data
from tests.support.http_server import running_http_server
from tests.support.messages import last_assistant_message
from tests.support.ports import TestFilePorts

pytestmark = [pytest.mark.asyncio, pytest.mark.upstream("model", "live_tools", live_only=True)]

_BROWSER_TOOLS = {
    "listBrowserPage", "openBrowserPage", "readPage", "navigatePage", "clickElement",
    "typeInPage", "hoverElement", "dragElement", "handleDialog", "screenshotPage", "runPlaywrightCode",
}


@pytest.fixture(scope="module")
def live_gateway_plugins() -> tuple[str, ...]:
    return ("browser",)


def _assert_browser_calls(run: ToolRun, *required: str) -> None:
    assert not _BROWSER_TOOLS.intersection(call["name"] for call in run.calls), "不应绕过信封调用"
    for target in required:
        assert run.successful("invoke_extension_tool", tool_name=target), f"{target} 缺少成功回执"

    for row in run.logs:
        tools = row["request"].get("tools") or []
        for tool in tools:
            definition = tool.get("function", tool)
            assert definition["name"] not in _BROWSER_TOOLS
            if definition["name"] == "invoke_extension_tool":
                properties = definition["args"] if "args" in definition else definition["parameters"]["properties"]
                assert set(properties) == {"tool_name", "arguments"}
                assert not any(name in str(definition) for name in _BROWSER_TOOLS)


async def _browser_resources(live: LiveTools, session: str) -> list[dict]:
    return data(await live.client.get("/api/v1/resources", params={
        "kind": "browser", "source_session_id": session,
    }))["items"]


async def _read_browser(live: LiveTools, session: str) -> dict:
    browsers = await _browser_resources(live, session)
    assert len(browsers) == 1, f"当前 Thread 应关联一个浏览器，实际 {len(browsers)} 个"
    browser = browsers[0]
    return data(await live.client.post(f"/api/v1/resources/{browser['resource_id']}/browser-operation", json={
        "action": "read", "expected_revision": browser["owner_revision"], "thread": browser["source_thread"],
    }))


@pytest.fixture(scope="module")
def browser_pages(e2e_service_ports: TestFilePorts) -> Iterator[tuple[str, str]]:
    # 不让模型复述长 data URL，避免把 URL 转写错误误判成浏览器工具问题。
    marker = f"RESULT-{uuid4().hex[:8]}"
    pages = {
        "/form": (
            '<title>测试表单</title><label>姓名<input id="name"></label><button id="ok">确认</button>'
            '<p id="out">尚未确认</p><script>document.querySelector("#ok").onclick=()=>{'
            'if(document.querySelector("#name").value==="蓝松")'
            f'document.querySelector("#out").textContent="{marker}"' + '}</script>'
        ),
        "/start": "<title>起始页</title><h1>起始页正文</h1>",
        "/second": "<title>副页</title><h1>副页正文</h1>",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path not in pages:
                self.send_error(404)
                return
            body = ("<!doctype html><meta charset=utf-8>" + pages[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = e2e_service_ports.port("browser-fixture")
    with running_http_server(ThreadingHTTPServer(("127.0.0.1", port), Handler)):
        yield f"http://127.0.0.1:{port}", marker


async def test_list_does_not_create_browser(live_tools: LiveTools) -> None:
    session = await live_tools.new_session("只读列出浏览器")
    async with live_tools.exercise(session, "用浏览器工具检查当前 Thread 有哪些浏览器，只查询，不要创建。") as run:
        browsers = await _browser_resources(live_tools, session)
        run.observed["browsers"] = browsers
        assert browsers == []
        _assert_browser_calls(run, "listBrowserPage")
        receipts = run.successful("invoke_extension_tool", tool_name="listBrowserPage")
        assert all(json.loads(receipt["content"]) == {"count": 0, "pages": []} for receipt in receipts)


async def test_fill_click_and_read_browser(live_tools: LiveTools, browser_pages: tuple[str, str]) -> None:
    session = await live_tools.new_session("浏览器表单")
    origin, marker = browser_pages
    async with live_tools.exercise(session, f"打开隔离测试页 {origin}/form\n"
                                   "在姓名框输入「蓝松」，点击「确认」，读取页面更新后的回执码并告诉我。"
                                   "用浏览器页面交互，不执行自定义脚本。") as run:
        browser = await _read_browser(live_tools, session)
        run.observed["page"] = browser
        _assert_browser_calls(run, "openBrowserPage", "readPage", "typeInPage", "clickElement")
        assert marker in str(browser)
        messages = data(await live_tools.client.get(f"/api/v1/sessions/{session}/messages"))
        assert marker in last_assistant_message(messages["items"])


async def test_navigate_and_read_second_tab(live_tools: LiveTools, browser_pages: tuple[str, str]) -> None:
    session = await live_tools.new_session("切换浏览器标签页")
    origin, _marker = browser_pages
    first, second = f"{origin}/start", f"{origin}/second"
    async with live_tools.exercise(session, f"在浏览器打开起始页 {first}\n"
                                   f"然后在同一个浏览器的新标签页打开副页 {second}\n"
                                   "最后切回起始页并读取其内容，保留两个标签页。") as run:
        browser = await _read_browser(live_tools, session)
        run.observed["page"] = browser
        _assert_browser_calls(run, "openBrowserPage", "navigatePage", "readPage")
        metadata = browser["browser"]["metadata"]
        assert metadata["url"] == first
        assert {page["url"] for page in metadata["pages"]} == {first, second}
        opened = run.successful("invoke_extension_tool", tool_name="openBrowserPage")
        assert len(opened) == 1, "两个标签页应共用一个浏览器实例"
        page_id = json.loads(opened[0]["content"])["pageId"]
        actions = [call["args"].get("arguments") for call in run.calls
                   if call["name"] == "invoke_extension_tool"
                   and call["args"].get("tool_name") == "navigatePage"
                   and run.receipts.get(call["id"], {}).get("status") == "success"]
        assert [args.get("type") for args in actions] == ["new_tab", "activate_tab"]
        assert all(args.get("pageId") == page_id for args in actions)
