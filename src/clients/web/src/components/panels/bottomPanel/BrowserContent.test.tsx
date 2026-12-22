import { PanelToolbar, type RenderPanelToolbar } from "./PanelToolbar";
import { afterEach, describe, expect, test } from "bun:test";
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
    resource_id: "browser_shared", workspace_id: "backend-workspace", kind: "browser",
    retention_scope: "workspace", source_thread: currentThread, thread_associations: [], owner_revision: 7,
    status: "running", reconciliation_status: "verified", available_actions: ["attach", "detach"],
    metadata: { title: "工作区浏览器" }, created_at: "2026-10-31T00:00:00Z", updated_at: "2026-10-31T00:00:00Z",
    ...overrides,
  };
}

function mount(item: WorkspaceResourceDTO, thread: ResourceThreadRef | null = currentThread, selectedId: string | null = null,
  createResource: WorkspaceResourcesController["createResource"] = async () => { throw new Error("本场景不得创建浏览器"); },
  controllerOverrides: Partial<WorkspaceResourcesController> = {}) {
  const calls: Array<{ resource: WorkspaceResourceDTO; action: ResourceAction; thread?: ResourceThreadRef }> = [];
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
    runResourceAction: async (target, action, ref) => {
      calls.push({ resource: target, action, thread: ref });
      return target;
    },
    ...controllerOverrides,
  };
  let renderer!: ReactTestRenderer;
  act(() => {
    renderer = create(<WarmConfirmProvider><BrowserContent controller={controller} workspaceId="gateway-workspace"
      currentThread={thread} active selectedId={selectedId} onSelect={() => {}} onReplaceSelection={() => {}} onResourceOpened={() => {}}
      renderToolbar={controls => <PanelToolbar controls={controls} />}
      onOpenEditor={() => {}} onBrowseCaptures={() => {}} onChooseHtml={async () => undefined} /></WarmConfirmProvider>);
  });
  renderers.push(renderer);
  for (const toggle of renderer.root.findAllByProps({ className: "resource-tree-chevron" })) act(() => toggle.props.onClick());
  return { renderer, calls, policies, attach: () => renderer.root.findAllByProps({ children: "关联当前会话" }) };
}

test("删除中的 Browser 只禁用本行，其他行和创建入口仍可操作", () => {
  const target = resource({ available_actions: ["delete"] });
  const other = resource({ resource_id: "browser_other", available_actions: ["delete", "resource-policy"] });
  const { renderer } = mount(target, null, null, undefined, {
    items: [target, other], isResourceBusy: resource => resource.resource_id === target.resource_id,
  });
  const rows = renderer.root.findAllByType("button").filter(button => button.props.className === "resource-tree-main");
  expect(rows.map(row => row.props.disabled)).toEqual([true, false]);
  const deleteButtons = renderer.root.findAllByType("button").filter(button => button.props.className === "resource-action-delete");
  expect(deleteButtons.map(button => button.props.disabled)).toEqual([true, false]);
  expect(renderer.root.findByProps({ "aria-pressed": false }).props.disabled).toBe(false);
  expect(renderer.root.findByProps({ "aria-label": "新建浏览器" }).props.disabled).toBe(false);
  expect(renderer.root.findByProps({ "aria-label": "打开工作区 Chromium" }).props.disabled).toBe(false);
});

test("停止按钮把 owner 的 stop 动作原样派发", async () => {
  const item = resource({ available_actions: ["stop"] });
  const { renderer, calls } = mount(item);
  await act(async () => renderer.root.findByProps({ className: "resource-action-stop" }).props.onClick());
  expect(calls).toEqual([{ resource: item, action: "stop", thread: undefined }]);
});

test("未打开会话时可以新建工作区 Browser，选择临时范围后须先打开 Thread", async () => {
  const item = resource({ source_thread: undefined, metadata: { resource_policy: "automatic" }, available_actions: ["resource-policy"] });
  const creates: Array<[ResourceThreadRef | null, string]> = [];
  const { renderer } = mount(item, null, null, async (source, scope) => {
    creates.push([source, scope]);
    return item;
  });
  const createButton = renderer.root.findByProps({ "aria-label": "新建浏览器" });
  expect(createButton.props.disabled).toBe(false);
  await act(async () => { createButton.props.onClick(); });
  expect(creates).toEqual([[null, "workspace"]]);
  expect(renderer.root.findByProps({ "aria-pressed": false }).props.children).toBe("后台保持运行");
  act(() => renderer.root.findByType("select").props.onChange({ target: { value: "thread" } }));
  expect(createButton.props.disabled).toBe(true);
});

test("后台保活继承 owner 的策略与冷回收事实，按钮只提交原资源和新策略", async () => {
  const item = resource({ available_actions: ["resource-policy"], metadata: { resource_policy: "keep_alive", resource_state: "discarded" } });
  const { renderer, calls, policies } = mount(item);
  const toggle = renderer.root.findByProps({ "aria-pressed": true });
  expect(toggle.props.children).toBe("后台保持运行");
  expect(renderer.root.findByProps({ children: "运行内存已释放；打开可尝试从检查点恢复" })).toBeDefined();
  await act(async () => { toggle.props.onClick(); });
  expect(policies).toEqual([{ resource: item, policy: "automatic" }]);
  expect(calls).toEqual([]);
  expect(toggle.props["aria-pressed"]).toBe(true);
});

test.each([
  { retention_scope: "thread", source_thread: currentThread },
  { retention_scope: "workspace", source_thread: undefined },
] as const)("没有 owner 保活动作的资源不向用户提供保活开关", (overrides) => {
  const { renderer } = mount(resource(overrides));
  expect(renderer.root.findAllByProps({ children: "后台保持运行" })).toHaveLength(0);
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
  test("Clipboard API 缺失时仍复制精确资源 ID，不发出资源变更", async () => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    const copied = fallbackClipboard(true);
    const item = resource();
    const mounted = mount(item);
    await act(async () => { mounted.renderer.root.findByProps({ children: "复制 ID" }).props.onClick(); });
    expect(copied).toEqual([item.resource_id]);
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
    await act(async () => { mounted.renderer.root.findByProps({ children: "复制 ID" }).props.onClick(); });
    expect(written).toEqual([item.resource_id]);
    expect(copied).toEqual([item.resource_id]);
    expect(mounted.renderer.root.findByProps({ role: "alert" }).props.children)
      .toBe("Clipboard API 失败：fixture-clipboard-rejected；兼容复制失败：浏览器拒绝复制文本");
    expect(mounted.attach()).toHaveLength(1);
    expect(mounted.calls).toEqual([]);
  });
});

describe("工作区 Browser 的精确 Thread 关联", () => {
  test("明确选择的 Browser 消失后报告原 ID，不连接其它 Browser", () => {
    const mounted = mount(resource(), currentThread, "browser_deleted");
    expect(String(mounted.renderer.root.findByProps({ role: "alert" }).props.children))
      .toContain("browser_deleted");
    expect(mounted.renderer.root.findAllByType("iframe")).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });

  test("定位临时 Browser 不借用其它 Session 的同名 Thread，也不自动关联", () => {
    const item = resource({ retention_scope: "thread", thread_associations: [{ session_id: "ses_other", thread_id: currentThread.thread_id }] });
    const mounted = mount(item, currentThread, item.resource_id);
    expect(mounted.renderer.root.findAllByType("iframe")).toHaveLength(0);
    expect(mounted.renderer.root.findByProps({ role: "status" }).props.children).toContain("已关联");
    expect(mounted.calls).toEqual([]);
  });

  test.each([
    { label: "其它 Session 的相同 Thread ID", retention_scope: "workspace", association: { session_id: "ses_other", thread_id: currentThread.thread_id } },
    { label: "当前 Session 已关联的 child", retention_scope: "thread", association: { session_id: currentThread.session_id, thread_id: "thr_child" } },
  ] as const)("$label 不吞掉当前 Thread 的关联入口", async ({ retention_scope, association }) => {
    const item = resource({ retention_scope, thread_associations: [association] });
    const mounted = mount(item);
    expect(mounted.attach()).toHaveLength(1);
    expect(mounted.attach()[0]!.props.disabled).toBe(false);
    await act(async () => { mounted.attach()[0]!.props.onClick(); });
    expect(mounted.calls).toEqual([{ resource: item, action: "attach", thread: currentThread }]);
    expect(mounted.calls[0]!.resource.owner_revision).toBe(7);
  });

  test("完整 Session/Thread pair 已关联时不再提供关联入口", () => {
    const mounted = mount(resource({ thread_associations: [currentThread] }));
    expect(mounted.attach()).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });

  test("其它来源的临时 Browser 不允许关联当前 Thread", () => {
    const mounted = mount(resource({ retention_scope: "thread", source_thread: { session_id: "ses_other", thread_id: currentThread.thread_id } }));
    expect(mounted.attach()).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });

  test("当前原版编辑器没有 Thread 时不提供关联入口", () => {
    const mounted = mount(resource(), null);
    expect(mounted.attach()).toHaveLength(0);
    expect(mounted.calls).toEqual([]);
  });
});
