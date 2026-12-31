import { PanelToolbar, type PanelToolbarControl } from "./PanelToolbar";
import { afterEach, describe, expect, test } from "bun:test";
import { ChatItemMenuContext, type ChatItemMenuAction } from "../../chat/itemContextMenu";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import type { BrowserResourcePolicy, ResourceAction, ResourceThreadRef, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import type { WorkspaceResourcesController } from "../../../hooks/workspace/useWorkspaceResources";
import WarmConfirmProvider from "../../shell/WarmConfirmProvider";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { BrowserContent } from "./BrowserContent";

const currentThread: ResourceThreadRef = { session_id: "ses_current", thread_id: "thr_main" };
const renderers: ReactTestRenderer[] = [];
const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
const elementGlobals = ["HTMLElement", "HTMLInputElement", "HTMLTextAreaElement"] as const;
const originalElements = elementGlobals.map(key => Object.getOwnPropertyDescriptor(globalThis, key));

afterEach(() => {
  for (const renderer of renderers.splice(0)) act(() => renderer.unmount());
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
  restoreGlobalDescriptor("document", originalDocument);
  elementGlobals.forEach((key, index) => restoreGlobalDescriptor(key, originalElements[index]));
});

function resource(overrides: Partial<WorkspaceResourceDTO> = {}): WorkspaceResourceDTO {
  return {
    resource_id: "browser_" + "a".repeat(32), workspace_id: "backend-workspace", kind: "browser",
    retention_scope: "workspace", source_thread: currentThread, owner_revision: 7,
    status: "running", reconciliation_status: "verified", available_actions: ["stop", "delete"],
    metadata: { title: "工作区浏览器" }, created_at: "2026-10-31T00:00:00Z", updated_at: "2026-10-31T00:00:00Z",
    ...overrides,
  };
}

function mount(item: WorkspaceResourceDTO, thread: ResourceThreadRef | null = currentThread, selectedId: string | null = null,
  createResource: WorkspaceResourcesController["createResource"] = async () => { throw new Error("本场景不得创建浏览器"); },
  controllerOverrides: Partial<WorkspaceResourcesController> = {}) {
  const calls: Array<{ resource: WorkspaceResourceDTO; action: ResourceAction }> = [];
  const policies: Array<{ resource: WorkspaceResourceDTO; policy: BrowserResourcePolicy }> = [];
  const controller: WorkspaceResourcesController = {
    items: [item], loading: false, isResourceBusy: () => false, isCreatePending: false, isPersistentBrowserPending: false, error: null,
    openPersistentBrowser: async () => { throw new Error("本场景不得打开持久 Chromium"); },
    changeTerminalAppearance: async () => { throw new Error("浏览器不支持终端外观操作"); },
    setBrowserPolicy: async (target, policy) => {
      policies.push({ resource: target, policy });
      return target;
    },
    refresh: async () => {}, createResource,
    runResourceAction: async (target, action) => {
      calls.push({ resource: target, action });
      return target;
    },
    ...controllerOverrides,
  };
  let renderer!: ReactTestRenderer;
  let actions: readonly ChatItemMenuAction[] = [];
  let toolbar: readonly PanelToolbarControl[] = [];
  act(() => {
    renderer = create(<ChatItemMenuContext.Provider value={menu => { actions = menu.actions; }}>
      <WarmConfirmProvider><BrowserContent controller={controller} workspaceId={JSON.stringify(["gw", "ws"])}
      currentThread={thread} active selectedId={selectedId} onSelect={() => {}} onReplaceSelection={() => {}} onResourceOpened={() => {}}
      renderToolbar={controls => { toolbar = controls; return <PanelToolbar controls={controls} />; }}
      onOpenEditor={() => {}} onBrowseCaptures={() => {}} onChooseHtml={async () => undefined} /></WarmConfirmProvider></ChatItemMenuContext.Provider>);
  });
  renderers.push(renderer);
  const menu = (index = 0) => {
    const button = renderer.root.findAllByType("button").filter(button => button.props["aria-haspopup"] === "menu")[index];
    act(() => button.props.onClick({ currentTarget: {} }));
    return actions;
  };
  const action = (id: string, index = 0) => menu(index).find(item => item.id === id)!;
  return { renderer, calls, policies, menu, action, toolbar };
}

test("删除中的 Browser 只禁用本行，其他行和创建入口仍可操作", () => {
  const target = resource({ available_actions: ["delete"] });
  const other = resource({ resource_id: "browser_other", available_actions: ["delete", "resource-policy"] });
  const { renderer, action } = mount(target, null, null, undefined, {
    items: [target, other], isResourceBusy: resource => resource.resource_id === target.resource_id,
  });
  const rows = renderer.root.findAllByType("button").filter(button => button.props.className === "resource-tree-main");
  expect(rows.map(row => row.props.disabled)).toEqual([true, false]);
  expect(action("delete").enabled).toBe(false);
  expect(action("delete", 1).enabled).toBe(true);
  expect(action("keepAlive", 1).checked).toBe(false);
  expect(renderer.root.findByProps({ "aria-label": "新建浏览器" }).props.disabled).toBe(false);
  expect(renderer.root.findByProps({ "aria-label": "打开工作区 Chromium" }).props.disabled).toBe(false);
});

test("停止按钮把 owner 的 stop 动作原样派发", async () => {
  const item = resource({ available_actions: ["stop"] });
  const { action, calls } = mount(item);
  await act(async () => action("stop").run());
  expect(calls).toEqual([{ resource: item, action: "stop" }]);
});

test("未打开会话时可以新建工作区 Browser，选择临时范围后须先打开 Thread", async () => {
  const item = resource({ source_thread: undefined, metadata: { resource_policy: "automatic" }, available_actions: ["resource-policy"] });
  const creates: Array<[ResourceThreadRef | null, string]> = [];
  const { renderer, toolbar, action } = mount(item, null, null, async (source, scope) => {
    creates.push([source, scope]);
    return item;
  });
  const createButton = renderer.root.findByProps({ "aria-label": "新建浏览器" });
  expect(createButton.props.disabled).toBe(false);
  await act(async () => { createButton.props.onClick(); });
  expect(creates).toEqual([[null, "workspace"]]);
  expect(action("keepAlive").checked).toBe(false);
  const create = toolbar.find(control => control.id === "create");
  expect(create?.kind === "action" && create.alternatives).toBeUndefined();
});

test("后台保活继承 owner 的策略与冷回收事实，按钮只提交原资源和新策略", async () => {
  const item = resource({ available_actions: ["resource-policy"], metadata: { resource_policy: "keep_alive", resource_state: "discarded" } });
  const { action, calls, policies } = mount(item);
  const toggle = action("keepAlive");
  expect(toggle.checked).toBe(true);
  await act(async () => toggle.run());
  expect(policies).toEqual([{ resource: item, policy: "automatic" }]);
  expect(calls).toEqual([]);
});

test.each([
  { retention_scope: "thread", source_thread: currentThread },
  { retention_scope: "workspace", source_thread: undefined },
] as const)("没有 owner 保活动作的资源不向用户提供保活开关", (overrides) => {
  expect(mount(resource(overrides)).action("keepAlive")).toBeUndefined();
});

/** 仅替换浏览器能力；复制仍经过真实资源行和共享剪贴板实现。 */
function fallbackClipboard(succeeds: boolean) {
  const copied: string[] = [];
  for (const key of elementGlobals) {
    Object.defineProperty(globalThis, key, { configurable: true, value: class {} });
  }
  const textarea = {
    value: "", style: { position: "", left: "", top: "" },
    setAttribute() {}, focus() {}, select() {}, remove() {},
  };
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    createElement: () => textarea, activeElement: null, body: { appendChild() {} },
    execCommand(command: string) {
      expect(command).toBe("copy");
      copied.push(textarea.value);
      return succeeds;
    },
  } });
  return copied;
}

describe("工作区 Browser 的复制入口", () => {
  test("Clipboard API 缺失时仍复制精确实例 URI，不发出资源变更", async () => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    const copied = fallbackClipboard(true);
    const item = resource();
    const mounted = mount(item);
    await act(async () => { mounted.action("copyUri").run(); });
    expect(copied).toEqual([`backyard://gw/workspace/ws/resources/browser/${item.resource_id}`]);
    expect(mounted.renderer.root.findAllByProps({ role: "alert" })).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });

  test("Clipboard API 与兼容复制均拒绝时，在当前面板保留完整错误", async () => {
    const written: string[] = [];
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      async writeText(value: string) { written.push(value); throw new Error("fixture-clipboard-rejected"); },
    } });
    const copied = fallbackClipboard(false);
    const item = resource();
    const mounted = mount(item);
    await act(async () => { mounted.action("copyUri").run(); });
    expect(written).toEqual([`backyard://gw/workspace/ws/resources/browser/${item.resource_id}`]);
    expect(copied).toEqual([`backyard://gw/workspace/ws/resources/browser/${item.resource_id}`]);
    expect(mounted.renderer.root.findByProps({ role: "alert" }).props.children)
      .toBe("Clipboard API 失败：fixture-clipboard-rejected；兼容复制失败：浏览器拒绝复制文本");
    expect(mounted.calls).toEqual([]);
  });
});

describe("工作区 Browser 的精确定位", () => {
  test("明确选择的 Browser 消失后报告原 ID，不连接其它 Browser", () => {
    const mounted = mount(resource(), currentThread, "browser_deleted");
    expect(String(mounted.renderer.root.findByProps({ role: "alert" }).props.children))
      .toContain("browser_deleted");
    expect(mounted.renderer.root.findAllByType("iframe")).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });

  test("没有活动 Thread 也能按 URI 移交临时 Browser，保留命令不改变创建者", async () => {
    const item = resource({ retention_scope: "thread", available_actions: ["promote", "stop"] });
    const mounted = mount(item, null);
    expect(mounted.menu().map(action => action.id)).toEqual(["open", "editor", "copyUri", "keep", "stop"]);
    await act(async () => mounted.action("keep").run());
    expect(mounted.calls).toEqual([{ resource: item, action: "promote" }]);
  });
});
