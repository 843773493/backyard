from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, Field

from app.abstractions.browser_resources import (
    BrowserAction,
    BrowserRequestError,
)
from app.abstractions.workspace_resources import (
    ResourceAdmissionTimeout,
    ResourceAssociationMissing,
    ResourceRequestNotDispatched,
    RetentionScope,
)
from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import bounded_failure_text
from app.core.turn_execution_scope import get_current_turn_execution_scope
from app.services.business.browser_resources.operations import BrowserOperations
from app.services.infrastructure.tool_output_store import ToolOutputStore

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
_SCRIPT_INLINE_BYTES = 4096
_MODEL_ERROR_BYTES = 2048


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
        description="false 优先复用当前 Thread 已关联的普通实例并导航；true 强制新建。只查询请用 listBrowserPage。",
    )
    retention_scope: RetentionScope = Field(
        default="thread",
        description="thread 随来源 Thread 保留，可跨轮复用；workspace 显式保留到工作区，可提升原实例，不开启保活或切换原生 profile。",
    )


class ListBrowserPageInput(BaseModel):
    """只读浏览器页面列表无需调用参数。"""


class CloseBrowserInput(BaseModel):
    resource_id: str = Field(description="整个浏览器的精确 browserId，不是 tabId、URL 或当前焦点。")


class PageIdInput(BaseModel):
    pageId: str = Field(
        description=(
            "浏览器实例 ID，使用 openBrowserPage 的 pageId 或 listBrowserPage 的 pages[].pageId。"
            "改变标签页不改变 pageId；不要填写 activePageId、tabId 或底层 page_id。"
        )
    )

    tabId: str | None = Field(default=None, description="目标标签 ID：活动标签用最近回执的 activePageId，其他标签用 pages[].tabId。")
    runtimeGeneration: str | None = Field(default=None, description="持久 Chromium 的运行代次，复用该浏览器最近回执的 runtimeGeneration。")


class NavigatePageInput(PageIdInput):
    type: NavigatePageType = Field(
        default="url",
        description="new_tab 新开标签；activate_tab 切换已有标签；url 导航目标标签；close_tab 不可关闭普通实例的最后一页。",
    )
    url: str | None = Field(default=None, description="type=url 时必填；new_tab 时可选，省略将打开空白页。")


class ElementInput(PageIdInput):
    ref: str | None = Field(default=None, description="从目标标签页最近一次 readPage 的 summary 复制元素 ref；失效时重新读取。")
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
        description="通过 page 操作目标页面的 Playwright JS；只返回任务需要的字段。"
    )
    timeoutMs: int = Field(
        default=10000,
        ge=1,
        le=60000,
        description="最大等待毫秒数；超时查看错误回执中的 recovery。",
    )


def _preview_text(value: object, limit: int) -> object:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…[已截断]"
    return value


def _page_label(page: dict[str, object]) -> dict[str, object]:
    url = page.get("actual_url") or page.get("url")
    return {
        "title": _preview_text(page.get("title"), 160),
        "url": _preview_text(url, 512),
        **({"urlTruncated": True} if isinstance(url, str) and len(url) > 512 else {}),
    }


def _browser_page_summary(
    browser: dict[str, object], *, include_tabs: bool = False,
    observation: dict[str, object] | None = None,
) -> dict[str, object]:
    browser_id = browser["browser_id"]
    page = observation if observation is not None else browser
    result = {
        "pageId": browser_id,
        "browserId": browser_id,
        **_page_label(page),
        "status": browser["status"],
        "resourceState": browser.get("resource_state"),
        "activePageId": browser.get("active_page_id"),
    }
    if browser.get("persistent") is True:
        result["runtimeGeneration"] = browser["runtime_generation"]
        if observation is not None:
            result["tabId"] = observation["page_id"]
    if include_tabs:
        result["reconciliationStatus"] = browser["reconciliation_status"]
        result["pages"] = [
            {"tabId": tab["page_id"], **_page_label(tab), "active": tab.get("active") is True}
            for tab in (browser.get("pages") or [])
        ]
    if browser.get("agent_access_locked") is True:
        result["agentAccessLocked"] = True
    dialog = page.get("pending_dialog")
    if isinstance(dialog, dict):
        result["pending_dialog"] = {
            "type": dialog["type"],
            "message": _preview_text(dialog.get("message"), 512),
            "defaultValue": _preview_text(dialog.get("defaultValue"), 160),
        }
    if page.get("pending_file_chooser") is True:
        result["pending_file_chooser"] = True
    return result


def _browser_failure(error: BrowserRequestError | ConnectionError | TimeoutError, stage: str) -> dict[str, object]:
    remote = error if isinstance(error, BrowserRequestError) else None
    payload: dict[str, object] = {
        "status": "error",
        "stage": stage,
    }
    if isinstance(error, ResourceAdmissionTimeout):
        return {
            **payload, "outcome": "not_dispatched",
            "error": "等待原资源的操作准入超时；未派发本次动作，请先查询原资源。",
        }
    if remote is None or not remote.operation_confirmed:
        payload.update(outcome="unknown", retryable=False, recovery="inspect_resource",
                       error="未获得核实回执。请先查原资源和操作结果，不要重发来探测。")
        if remote is not None and remote.code == "browser_tool_timeout":
            payload.update(code=remote.code, timeoutMs=remote.timeout_ms)
        return payload
    payload["outcome"] = "not_accepted" if remote.code in (
        "browser_last_tab_requires_stop", "browser_agent_stop_unavailable",
        "browser_agent_stop_protected", "browser_agent_access_locked",
    ) else "failed"
    if stage == "create" and isinstance(remote.creation_receipt, dict):
        payload["outcome"] = remote.creation_receipt["outcome"]
        if payload["outcome"] == "failed":
            payload["resource_id"] = remote.creation_receipt["resource_id"]
    code = remote.code
    if isinstance(code, str):
        payload["code"] = code
    guidance = {
        "browser_workspace_logical_limit_exceeded": "未新建浏览器。复用当前 Thread 可用实例，或由获授权者停止不需要的实例；断开或冷回收不释放逻辑名额。",
        "browser_checkpoint_workspace_quota_exceeded": "工作区检查点预算不足。复用可用实例，或请用户检查并停止不再需要的实例；不要手工删除检查点。",
        "browser_creation_paused_memory_pressure": "目标机器可用内存不足。复用可用实例，或等待压力缓解后再试，不要连续重试。",
        "browser_stale_element_ref": "引用已失效；请重新读取同一目标标签并获取 ref。",
        "browser_tab_stale": "标签或运行代次已失效；请重新查询同一浏览器并确认目标标签。",
    }.get(code) if isinstance(code, str) else None
    payload["error"] = bounded_failure_text(str(remote), max_bytes=_MODEL_ERROR_BYTES)
    if guidance is not None:
        payload["hint"] = guidance
    if remote.confirmed_capacity_code is not None and remote.capacity_limit is not None:
        payload["limit"] = remote.capacity_limit
    if isinstance(remote.retryable, bool):
        payload["retryable"] = remote.retryable
    if isinstance(remote.recovery, str) and remote.recovery:
        payload["recovery"] = remote.recovery
        if code == "browser_tool_timeout" and remote.recovery == "page_reset":
            payload["hint"] = "页面已重置；请重新读取目标。先前操作可能已有部分副作用，不要直接重发。"
    if isinstance(remote.timeout_ms, int) and remote.timeout_ms > 0:
        payload["timeoutMs"] = remote.timeout_ms
    return payload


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
    except (ResourceAssociationMissing, ResourceRequestNotDispatched) as error:
        raise ToolException(bounded_failure_text(str(error), max_bytes=_MODEL_ERROR_BYTES)) from error


async def _run_browser_action(
    context: CustomToolFactoryContext, browser_id: str,
    action: BrowserAction, payload: dict[str, object] | None = None,
    *, tab_id: str | None = None, generation: str | None = None,
) -> str:
    values = dict(payload or {})
    if tab_id is not None:
        values["tab_id"] = tab_id
    if generation is not None:
        values["runtime_generation"] = generation
    try:
        async with _browser_operation(context) as operations:
            receipt = await operations.perform(browser_id, action, values)
    except (BrowserRequestError, ConnectionError, TimeoutError) as error:
        result = _browser_failure(error, action)
        raise ToolException(_json_result({**result, "resource_id": browser_id})) from error
    except ToolException as error:
        raise ToolException(_json_result({"status": "error", "stage": action, "outcome": "not_dispatched",
                                         "resource_id": browser_id, "error": str(error)})) from error

    # 完整回执已由资源 owner 核验并发布；这里只投影本次操作需要的模型观察数据。
    result = _browser_page_summary(
        receipt["browser"], include_tabs=action in {"read", "navigate"},
        observation=receipt.get("page_observation"),
    )
    if action == "read":
        result["summary"] = receipt["summary"]
    elif action == "navigate" and "created_page_id" in receipt:
        result["created_page_id"] = receipt["created_page_id"]
    elif action == "screenshot":
        result.update({key: receipt[key] for key in ("screenshot_id", "screenshot_url", "mime_type", "byte_length")})
    elif action == "run":
        value = receipt["result"]
        serialized = json.dumps(value, ensure_ascii=False, indent=2)
        if len(serialized.encode("utf-8")) <= _SCRIPT_INLINE_BYTES:
            result["result"] = value
        else:
            binding = context.invocation_context.thread_binding
            assert binding is not None  # _browser_operation 已校验归属。
            call_id = context.invocation_context.require_tool_call_id()
            reference = await asyncio.to_thread(
                ToolOutputStore(workspace_root=context.workspace_root).materialize,
                session_id=binding.session_id, tool_name="runPlaywrightCode", tool_call_id=call_id,
                text=serialized, output_key=f"{call_id}:browser-script-result",
            )
            result["full_result"] = {
                "read_path": reference.read_path, "byte_count": reference.byte_count,
                "line_count": reference.line_count,
            }
            result["result_preview"] = _preview_text(serialized, 480)
    if action in {"dialog", "run"} and "summary" in receipt:
        result["summary"] = _preview_text(receipt["summary"], 768)
    return _json_result(result)


def create_list_browser_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def list_browser_page() -> str:
        async with _browser_operation(context) as operations:
            browsers = await operations.list_resources()
            pages = [_browser_page_summary(browser, include_tabs=True) for browser in browsers]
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
        stage = "discover"
        browser = None
        promoted = False
        try:
            async with _browser_operation(context) as operations:
                browser = None if forceNew else next((
                    candidate for candidate in await operations.list_resources()
                    if candidate["source_thread"] is not None
                    and candidate["status"] == "running" and candidate["reconciliation_status"] == "verified"
                ), None)
                reused = browser is not None
                if browser is None:
                    stage = "create"
                    browser = await operations.create_browser(url=url, retention_scope=retention_scope)
                else:
                    browser_id = str(browser["browser_id"])
                    if retention_scope == "workspace" and browser["retention_scope"] == "thread":
                        stage = "promote"
                        browser = await operations.promote(browser_id)
                        promoted = True
                    stage = "navigate"
                    receipt = await operations.perform(browser_id, "navigate", {"type": "url", "url": url})
                    browser = receipt["browser"]
                return _json_result({
                    **_browser_page_summary(browser), "forceNew": forceNew, "reused": reused,
                    "retention_scope": browser["retention_scope"],
                })
        except (BrowserRequestError, ConnectionError, TimeoutError, ToolException) as error:
            result = (
                {"status": "error", "stage": stage, "outcome": "not_dispatched", "error": str(error)}
                if isinstance(error, ToolException) else _browser_failure(error, stage)
            )
            if browser is not None:
                result["resource_id"] = browser["browser_id"]
            if promoted and browser is not None:
                result.update(status="partial", retention_scope=browser["retention_scope"], promoted=True)
            raise ToolException(_json_result(result)) from error

    return StructuredTool.from_function(
        coroutine=open_browser_page, name="openBrowserPage",
        metadata={"product_tool_contract": ("openBrowserPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("openBrowserPage", plugin_id="browser", service_id="http")},
        description=(
            "打开 URL；默认复用当前 Thread 已关联的普通浏览器并导航，不是只读发现。"
            "只查找请用 listBrowserPage；forceNew=true 强制新建。普通浏览器可跨轮复用。"
            "retention_scope=workspace 保留到工作区，不开启保活或原生 Chromium profile。"
            "返回页面身份，不自动读取正文；使用任务提供的地址，不猜测端口。"
        ),
        args_schema=OpenBrowserPageInput,
    )


def create_close_browser_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def close_browser(resource_id: str) -> str:
        # TODO：仅在明确模型删除权限、用户协作与历史保留语义后评估删除；本入口只停止。
        browser_id = resource_id.strip()
        if not browser_id:
            raise ToolException("resource_id 不能为空")
        try:
            async with _browser_operation(context) as operations:
                return _json_result(await operations.stop_browser(browser_id))
        except (BrowserRequestError, ConnectionError, TimeoutError) as error:
            raise ToolException(_json_result({**_browser_failure(error, "stop"), "resource_id": browser_id})) from error
        except ToolException as error:
            raise ToolException(_json_result({"status": "error", "stage": "stop", "outcome": "not_dispatched",
                                             "resource_id": browser_id, "error": str(error)})) from error

    return StructuredTool.from_function(
        coroutine=close_browser, name="closeBrowser",
        metadata={"product_tool_contract": ("closeBrowser", 1),
                  "ui": context.config_service.get_plugin_tool_ui("closeBrowser", plugin_id="browser", service_id="http")},
        description=(
            "停止当前 Thread 所属且仍已关联的普通 Thread 浏览器及其所有标签，保留记录，不删除。"
            "不要停止工作区资源、原生持久浏览器或用户正在连接的实例；保护拒绝后等待或与用户协调。"
        ),
        args_schema=CloseBrowserInput,
    )


def create_read_page_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def read_page(pageId: str, tabId: str | None = None, runtimeGeneration: str | None = None) -> str:
        return await _run_browser_action(
            context, _page_id(pageId), "read", tab_id=tabId, generation=runtimeGeneration,
        )

    return StructuredTool.from_function(
        coroutine=read_page,
        name="readPage",
        metadata={"product_tool_contract": ("readPage", 1),
                  "ui": context.config_service.get_plugin_tool_ui("readPage", plugin_id="browser", service_id="http")},
        description="读取标签页（普通实例默认活动标签；持久 Chromium 必须指定 tabId 和 runtimeGeneration）。冻结或冷回收后可按原入口恢复，不保证连接和网页内存续跑；失效时先核对原目标。",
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
        return await _run_browser_action(
            context, _page_id(pageId), "navigate", {"type": type, "url": url},
            tab_id=tabId, generation=runtimeGeneration,
        )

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
        return await _run_browser_action(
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
        return await _run_browser_action(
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
        return await _run_browser_action(
            context, _page_id(pageId), "hover",
                {"ref": ref, "selector": selector, "element": element},
            tab_id=tabId, generation=runtimeGeneration,
        )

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
        return await _run_browser_action(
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
        return await _run_browser_action(
            context, _page_id(pageId), "dialog",
                {
                    "acceptModal": acceptModal,
                    "promptText": promptText,
                    "selectFiles": selectFiles,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )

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
        return await _run_browser_action(
            context, _page_id(pageId), "screenshot",
                {
                    "ref": ref,
                    "selector": selector,
                    "element": element,
                    "scrollIntoViewIfNeeded": scrollIntoViewIfNeeded,
                },
            tab_id=tabId, generation=runtimeGeneration,
        )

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
        return await _run_browser_action(
            context, _page_id(pageId), "run",
                {"code": code, "timeoutMs": timeoutMs},
            tab_id=tabId, generation=runtimeGeneration,
        )

    return StructuredTool.from_function(
        coroutine=run_playwright_code,
        name="runPlaywrightCode",
        metadata={"product_tool_contract": ("runPlaywrightCode", 1),
                  "ui": context.config_service.get_plugin_tool_ui("runPlaywrightCode", plugin_id="browser", service_id="http")},
        description=(
            "仅在其它工具不足时运行 Playwright；只返回任务需要的少量字段、文本或计数。"
            "大结果通过 full_result.read_path 按需读取，不要回传整页 HTML 或图像数据。"
            "超时检查 recovery；可能已产生副作用时先核实，不自动重试。"
        ),
        args_schema=RunPlaywrightCodeInput,
    )
