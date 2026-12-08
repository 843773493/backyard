from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, Field

from app.abstractions.browser_resources import (
    BrowserAction,
    BrowserPluginDisabled,
    BrowserRequestError,
)
from app.abstractions.workspace_resources import (
    ResourceAssociationMissing,
    ResourceRequestNotDispatched,
    RetentionScope,
)
from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.turn_execution_scope import get_current_turn_execution_scope
from app.services.business.browser_resources.operations import BrowserOperations

# 浏览器导航类型闭集：输入模型与工具内联签名共用同一事实来源。
NavigatePageType = Literal[
    "url",
    "back",
    "forward",
    "reload",
    "new_tab",
    "activate_tab",
    "close_tab",
]
# 鼠标按钮闭集：输入模型与工具内联签名共用同一事实来源。
MouseButton = Literal["left", "right", "middle"]


def _json_result(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _page_id(value: str) -> str:
    resolved = value.strip()
    if not resolved:
        raise ToolException("pageId 不能为空")
    return resolved


class OpenBrowserPageInput(BaseModel):
    url: str = Field(
        description=(
            "要打开的完整 URL 或裸域名，按目标 Gateway 所在机器解析。"
            "本地预览应使用任务提供的地址，不要猜测端口。"
        )
    )
    forceNew: bool = Field(
        default=False,
        description="为 false 时优先接管当前精确 Thread 已关联且可用的运行中浏览器；为 true 时新建浏览器。",
    )
    retention_scope: RetentionScope = Field(
        default="thread",
        description="thread 为来源 Thread 的临时浏览器；workspace 为持久浏览器，复用临时浏览器时会提升保留范围。",
    )


class ListBrowserPageInput(BaseModel):
    """只读浏览器页面列表无需调用参数。"""


class PageIdInput(BaseModel):
    pageId: str = Field(
        description=(
            "浏览器实例 ID，使用 openBrowserPage 的 pageId 或 listBrowserPage 的 pages[].pageId。"
            "改变标签页不改变 pageId；不要填写 activePageId、tabId 或底层 page_id。"
        )
    )

    tabId: str | None = Field(default=None, description="持久 Chromium 的精确标签，来自 pages[].tabId；普通浏览器保持活动标签合同。")
    runtimeGeneration: str | None = Field(default=None, description="持久 Chromium 的运行代次，来自列表的 runtimeGeneration。")


class NavigatePageInput(PageIdInput):
    type: NavigatePageType = Field(
        default="url",
        description="new_tab 新开标签页；activate_tab 切换已存在的标签页；url 在当前标签页跳转。",
    )
    url: str | None = Field(default=None, description="type=url 时必填；new_tab 时可选，省略将打开空白页。")


class ElementInput(PageIdInput):
    ref: str | None = Field(default=None, description="从当前活动标签页最近一次 readPage 的 summary 复制元素 ref；标签页或页面内容变化后重新读取。")
    selector: str | None = Field(default=None, description="Playwright selector。")
    element: str | None = Field(default=None, description="可选的元素说明，不是定位器；仍需提供 ref 或 selector。")


class ClickElementInput(ElementInput):
    dblClick: bool = Field(default=False, description="是否双击。")
    button: MouseButton = Field(default="left", description="鼠标按钮。")


class TypeInPageInput(ElementInput):
    text: str | None = Field(default=None, description="要输入的文本。")
    submit: bool = Field(default=False, description="输入后是否按 Enter。")
    key: str | None = Field(default=None, description="要按下的键或组合键。")


class DragElementInput(PageIdInput):
    fromRef: str | None = Field(default=None, description="拖拽来源元素 ref。")
    fromSelector: str | None = Field(default=None, description="拖拽来源 Playwright selector。")
    fromElement: str | None = Field(default=None, description="拖拽来源的人类可读说明。")
    toRef: str | None = Field(default=None, description="释放目标元素 ref。")
    toSelector: str | None = Field(default=None, description="释放目标 Playwright selector。")
    toElement: str | None = Field(default=None, description="释放目标的人类可读说明。")


class HandleDialogInput(PageIdInput):
    acceptModal: bool | None = Field(default=None, description="是否接受 modal 对话框。")
    promptText: str | None = Field(default=None, description="prompt 对话框输入文本。")
    selectFiles: list[str] | None = Field(default=None, description="文件选择对话框要选择的绝对路径。")


class ScreenshotPageInput(ElementInput):
    scrollIntoViewIfNeeded: bool = Field(default=False, description="截图前是否滚动目标元素到可见区域。")


class RunPlaywrightCodeInput(PageIdInput):
    code: str = Field(
        description="要执行的 Playwright JS 代码。必须通过 page 对象访问页面；超时后页面会被重置，可在 readPage 后重试。"
    )
    timeoutMs: int = Field(
        default=10000,
        ge=1,
        le=60000,
        description="最大等待毫秒数；超时会取消当前脚本、重置页面并返回可重试错误。",
    )


def _browser_page_summary(browser: dict[str, object]) -> dict[str, object]:
    browser_id = browser.get("browser_id")
    if not isinstance(browser_id, str) or not browser_id:
        raise RuntimeError(f"浏览器记录缺少 browser_id: {browser!r}")

    raw_pages = browser.get("pages")
    if raw_pages is None:
        raw_pages = []
    if not isinstance(raw_pages, list):
        raise TypeError(f"浏览器记录 pages 不是数组: browser_id={browser_id}")
    pages: list[dict[str, object]] = []
    for raw_page in raw_pages:
        if not isinstance(raw_page, dict):
            raise TypeError(f"浏览器标签页记录不是对象: browser_id={browser_id}")
        page_id = raw_page.get("page_id")
        if not isinstance(page_id, str) or not page_id:
            raise RuntimeError(f"浏览器标签页缺少 page_id: browser_id={browser_id}")
        pages.append(
            {
                "tabId": page_id,
                "title": raw_page.get("title"),
                "url": raw_page.get("actual_url") or raw_page.get("url"),
                "active": raw_page.get("active") is True,
            }
        )

    return {
        "pageId": browser_id,
        "browserId": browser_id,
        "title": browser.get("title"),
        "url": browser.get("actual_url") or browser.get("url"),
        "status": browser.get("status"),
        "resourceState": browser.get("resource_state"),
        "clientCount": browser.get("client_count", 0),
        "activePageId": browser.get("active_page_id"),
        "pages": pages,
        "agentAccessLocked": browser.get("agent_access_locked") is True,
        **({"runtimeGeneration": browser["runtime_generation"]} if browser.get("persistent") is True else {}),
        "updatedAt": browser.get("updated_at"),
    }


def _stable_page_tool_result(
    browser: dict[str, object],
    *,
    browser_id: str | None = None,
) -> dict[str, object]:
    """保留页面详情，同时把浏览器会话句柄与内部标签页 ID 明确分开。"""
    resolved_browser_id = browser_id or browser.get("browser_id")
    if not isinstance(resolved_browser_id, str) or not resolved_browser_id:
        raise RuntimeError(f"浏览器记录缺少 browser_id: {browser!r}")
    result = dict(browser)
    result.pop("page_id", None)
    result.pop("active_page_id", None)
    if "pages" in browser:
        summary_browser = {
            "browser_id": resolved_browser_id,
            "title": browser.get("title"),
            "actual_url": browser.get("actual_url"),
            "url": browser.get("url"),
            "status": browser.get("status"),
            "resource_state": browser.get("resource_state"),
            "client_count": browser.get("client_count", 0),
            "active_page_id": browser.get("active_page_id"),
            "pages": browser.get("pages"),
            "persistent": browser.get("persistent"),
            "runtime_generation": browser.get("runtime_generation"),
            "agent_access_locked": browser.get("agent_access_locked"),
            "updated_at": browser.get("updated_at"),
        }
        result.update(_browser_page_summary(summary_browser))
    else:
        result["activePageId"] = browser.get("active_page_id")
    result["pageId"] = resolved_browser_id
    result["browserId"] = resolved_browser_id
    return result


def _retryable_browser_error_result(error: BrowserRequestError) -> str:
    payload: dict[str, object] = {
        "status": "error",
        "error": str(error),
        "retryable": True,
    }
    if isinstance(error.code, str) and error.code:
        payload["code"] = error.code
    if isinstance(error.recovery, str) and error.recovery:
        payload["recovery"] = error.recovery
    timeout_ms = getattr(error, "timeout_ms", None)
    if isinstance(timeout_ms, int) and timeout_ms > 0:
        payload["timeoutMs"] = timeout_ms
    return _json_result(payload)


@asynccontextmanager
async def _browser_operation(context: CustomToolFactoryContext) -> AsyncIterator[BrowserOperations]:
    binding = context.invocation_context.thread_binding
    if binding is None:
        raise RuntimeError("Browser 工具缺少匹配会话的真实 ThreadRuntimeBinding")
    admission = require_current_execution_admission(langgraph_thread_id=binding.thread_id)
    if (admission.session_id, admission.thread_id) != (binding.session_id, binding.thread_id):
        raise RuntimeError("Browser 工具 binding 与 execution admission 冲突")
    scope = get_current_turn_execution_scope()
    if scope is None or scope.is_closed:
        raise RuntimeError("Browser 工具缺少活动 execution scope")
    scope.raise_if_cancelled()
    try:
        async with context.browser_resource_owner.operation(
            session_id=binding.session_id, thread_id=binding.thread_id,
            holder_id=scope.turn_stream_id, operation_id=context.invocation_context.require_tool_call_id(),
            created_by_turn_id=admission.turn_id,
            activity_source={"agent_id": context.agent_id, "execution_id": admission.execution_id,
                             "session_id": admission.session_id, "thread_id": admission.thread_id},
        ) as operations:
            yield operations
    except (BrowserPluginDisabled, ResourceAssociationMissing, ResourceRequestNotDispatched) as error:
        raise ToolException(str(error)) from error
    except BrowserRequestError as error:
        if error.operation_confirmed and not error.retryable:
            raise ToolException(str(error)) from error
        raise


async def _run_browser_action(
    context: CustomToolFactoryContext, browser_id: str,
    action: BrowserAction, payload: dict[str, object] | None = None,
    *, tab_id: str | None = None, generation: str | None = None,
) -> dict[str, object] | str:
    values = dict(payload or {})
    if tab_id is not None:
        values["tab_id"] = tab_id
    if generation is not None:
        values["runtime_generation"] = generation
    try:
        async with _browser_operation(context) as operations:
            return await operations.perform(browser_id, action, values)
    except BrowserRequestError as error:
        if error.retryable is True:
            return _retryable_browser_error_result(error)
        raise


def create_list_browser_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def list_browser_page() -> str:
        async with _browser_operation(context) as operations:
            browsers = await operations.list_resources()
            pages = [_browser_page_summary(browser) for browser in browsers]
            return _json_result({"count": len(pages), "pages": pages})

    return StructuredTool.from_function(
        coroutine=list_browser_page, name="listBrowserPage",
        metadata={"product_tool_contract": ("listBrowserPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("listBrowserPage", plugin_id="browser", service_id="http")},
        description="只读列出当前精确 Thread 已关联的浏览器，返回稳定 pageId 和标签页摘要。",
        args_schema=ListBrowserPageInput,
    )


def create_open_browser_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def open_browser_page(
        url: str, forceNew: bool = False, retention_scope: RetentionScope = "thread",
    ) -> str:
        async with _browser_operation(context) as operations:
            browser = None if forceNew else next((
                candidate for candidate in await operations.list_resources()
                if candidate["source_thread"] is not None
                and candidate["status"] == "running" and candidate["reconciliation_status"] == "verified"
            ), None)
            reused = browser is not None
            if browser is None:
                browser = await operations.create_browser(url=url, retention_scope=retention_scope)
            else:
                browser_id = str(browser["browser_id"])
                if retention_scope == "workspace" and browser["retention_scope"] == "thread":
                    browser = await operations.promote(browser_id)
                receipt = await operations.perform(browser_id, "navigate", {"type": "url", "url": url})
                browser = receipt["browser"]
            browser_id = str(browser["browser_id"])
            page = await operations.perform(browser_id, "read")
            current = page["browser"]
            return _json_result({
                "pageId": browser_id, "browserId": browser_id,
                "url": current.get("url"), "title": current.get("title"),
                "forceNew": forceNew, "reused": reused, "summary": page.get("summary"),
                "retention_scope": current["retention_scope"],
                "owner_revision": current["owner_revision"],
                "source_thread": current["source_thread"],
                "thread_associations": current["thread_associations"],
            })

    return StructuredTool.from_function(
        coroutine=open_browser_page, name="openBrowserPage",
        metadata={"product_tool_contract": ("openBrowserPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("openBrowserPage", plugin_id="browser", service_id="http")},
        description=(
            "打开 URL；默认复用当前精确 Thread 已关联的页面，forceNew=true 时新建。"
            "默认 thread 临时保留，retention_scope=workspace 创建或提升为工作区持久浏览器。"
            "BoxTeam 工作台使用 8011，工作区应用使用已提供的预览端口。"
        ),
        args_schema=OpenBrowserPageInput,
    )


def create_read_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def read_page(pageId: str, tabId: str | None = None, runtimeGeneration: str | None = None) -> str:
        resolved_page_id = _page_id(pageId)
        page = await _run_browser_action(context, resolved_page_id, "read", tab_id=tabId, generation=runtimeGeneration)
        if isinstance(page, str):
            return page
        return _json_result(
            _stable_page_tool_result(page, browser_id=resolved_page_id)
        )

    return StructuredTool.from_function(
        coroutine=read_page,
        name="readPage",
        metadata={"product_tool_contract": ("readPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("readPage", plugin_id="browser", service_id="http")},
        description="读取标签页（普通浏览器默认读取活动标签，持久 Chromium 必须指定 tabId 和 runtimeGeneration）；summary 提供正文和元素 ref，pages[].tabId 用于导航。页面变化后重新读取并使用新的 ref。",
        args_schema=PageIdInput,
    )


def create_navigate_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def navigate_page(
        pageId: str,
        type: NavigatePageType = "url",
        url: str | None = None,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        page = await _run_browser_action(
            context, _page_id(pageId), "navigate", {"type": type, "url": url},
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(page, str):
            return page
        return _json_result(_stable_page_tool_result(page, browser_id=str(page["browser"]["browser_id"])))

    return StructuredTool.from_function(
        coroutine=navigate_page,
        name="navigatePage",
        metadata={"product_tool_contract": ("navigatePage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("navigatePage", plugin_id="browser", service_id="http")},
        description="让浏览器跳转、后退、前进、刷新，或新建、激活、关闭标签页。",
        args_schema=NavigatePageInput,
    )


def create_click_element_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def click_element(
        pageId: str,
        ref: str | None = None,
        selector: str | None = None,
        element: str | None = None,
        dblClick: bool = False,
        button: MouseButton = "left",
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        page = await _run_browser_action(
            context, _page_id(pageId), "click",
                {
                    "ref": ref,
                    "selector": selector,
                    "element": element,
                    "dblClick": dblClick,
                    "button": button,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(page, str):
            return page
        return _json_result(page)

    return StructuredTool.from_function(
        coroutine=click_element,
        name="clickElement",
        metadata={"product_tool_contract": ("clickElement", 1),
                  "ui": context.config_service.get_plugin_tool_ui("clickElement", plugin_id="browser", service_id="http")},
        description=(
            "点击浏览器页面中的元素。优先使用 readPage 返回的 ref，也可使用 Playwright selector；"
            "导航后目标可能短暂重建，selector 会进行一次有限重新定位，ref 失效时请重新 readPage。"
        ),
        args_schema=ClickElementInput,
    )


def create_type_in_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def type_in_page(
        pageId: str,
        text: str | None = None,
        submit: bool = False,
        key: str | None = None,
        ref: str | None = None,
        selector: str | None = None,
        element: str | None = None,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        page = await _run_browser_action(
            context, _page_id(pageId), "type",
                {
                    "text": text,
                    "submit": submit,
                    "key": key,
                    "ref": ref,
                    "selector": selector,
                    "element": element,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(page, str):
            return page
        return _json_result(page)

    return StructuredTool.from_function(
        coroutine=type_in_page,
        name="typeInPage",
        metadata={"product_tool_contract": ("typeInPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("typeInPage", plugin_id="browser", service_id="http")},
        description="在浏览器页面中输入文本或按键。",
        args_schema=TypeInPageInput,
    )


def create_hover_element_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def hover_element(
        pageId: str,
        ref: str | None = None,
        selector: str | None = None,
        element: str | None = None,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        page = await _run_browser_action(
            context, _page_id(pageId), "hover",
                {"ref": ref, "selector": selector, "element": element},
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(page, str):
            return page
        return _json_result(page)

    return StructuredTool.from_function(
        coroutine=hover_element,
        name="hoverElement",
        metadata={"product_tool_contract": ("hoverElement", 1),
                  "ui": context.config_service.get_plugin_tool_ui("hoverElement", plugin_id="browser", service_id="http")},
        description="将鼠标悬停到浏览器页面中的元素上。",
        args_schema=ElementInput,
    )


def create_drag_element_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def drag_element(
        pageId: str,
        fromRef: str | None = None,
        fromSelector: str | None = None,
        fromElement: str | None = None,
        toRef: str | None = None,
        toSelector: str | None = None,
        toElement: str | None = None,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        page = await _run_browser_action(
            context, _page_id(pageId), "drag",
                {
                    "fromRef": fromRef,
                    "fromSelector": fromSelector,
                    "fromElement": fromElement,
                    "toRef": toRef,
                    "toSelector": toSelector,
                    "toElement": toElement,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(page, str):
            return page
        return _json_result(page)

    return StructuredTool.from_function(
        coroutine=drag_element,
        name="dragElement",
        metadata={"product_tool_contract": ("dragElement", 1),
                  "ui": context.config_service.get_plugin_tool_ui("dragElement", plugin_id="browser", service_id="http")},
        description="将浏览器页面中的一个元素拖拽到另一个元素上。",
        args_schema=DragElementInput,
    )


def create_handle_dialog_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def handle_dialog(
        pageId: str,
        acceptModal: bool | None = None,
        promptText: str | None = None,
        selectFiles: list[str] | None = None,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        result = await _run_browser_action(
            context, _page_id(pageId), "dialog",
                {
                    "acceptModal": acceptModal,
                    "promptText": promptText,
                    "selectFiles": selectFiles,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(result, str):
            return result
        return _json_result(result)

    return StructuredTool.from_function(
        coroutine=handle_dialog,
        name="handleDialog",
        metadata={"product_tool_contract": ("handleDialog", 1),
                  "ui": context.config_service.get_plugin_tool_ui("handleDialog", plugin_id="browser", service_id="http")},
        description="响应浏览器页面中的 alert/confirm/prompt 或文件选择对话框。",
        args_schema=HandleDialogInput,
    )


def create_screenshot_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def screenshot_page(
        pageId: str,
        ref: str | None = None,
        selector: str | None = None,
        element: str | None = None,
        scrollIntoViewIfNeeded: bool = False,
        tabId: str | None = None,
        runtimeGeneration: str | None = None,
    ) -> str:
        result = await _run_browser_action(
            context, _page_id(pageId), "screenshot",
                {
                    "ref": ref,
                    "selector": selector,
                    "element": element,
                    "scrollIntoViewIfNeeded": scrollIntoViewIfNeeded,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(result, str):
            return result
        return _json_result(result)

    return StructuredTool.from_function(
        coroutine=screenshot_page,
        name="screenshotPage",
        metadata={"product_tool_contract": ("screenshotPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("screenshotPage", plugin_id="browser", service_id="http")},
        description=(
            "捕获浏览器页面或元素截图，返回截图身份与可寻址的 "
            "screenshot_url（由浏览器管理器只读端点提供），不返回文件系统路径。"
        ),
        args_schema=ScreenshotPageInput,
    )


def create_run_playwright_code_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def run_playwright_code(
        pageId: str, code: str, timeoutMs: int = 10000,
        tabId: str | None = None, runtimeGeneration: str | None = None,
    ) -> str:
        result = await _run_browser_action(
            context, _page_id(pageId), "run",
                {"code": code, "timeoutMs": timeoutMs},
            tab_id=tabId, generation=runtimeGeneration,
        )
        if isinstance(result, str):
            return result
        return _json_result(result)

    return StructuredTool.from_function(
        coroutine=run_playwright_code,
        name="runPlaywrightCode",
        metadata={"product_tool_contract": ("runPlaywrightCode", 1),
                  "ui": context.config_service.get_plugin_tool_ui("runPlaywrightCode", plugin_id="browser", service_id="http")},
        description=(
            "对浏览器页面执行一段 Playwright JS 代码。只有其它浏览器工具不足时使用。"
            "pageId 始终使用 openBrowserPage 返回的浏览器会话 ID；超时会返回 status=error、"
            "retryable=true 和 page_reset，可先 readPage 再把长等待拆成有界步骤重试。"
        ),
        args_schema=RunPlaywrightCodeInput,
    )
