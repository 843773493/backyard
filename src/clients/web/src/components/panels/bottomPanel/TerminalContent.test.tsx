import TooltipButton from "../../overlays/TooltipButton";
import { PanelToolbar, type PanelToolbarControl, type RenderPanelToolbar } from "./PanelToolbar";
import { afterEach, describe, expect, jest, test } from "bun:test";
import React from "react";
import { act, create as createRenderer, type ReactTestRenderer } from "react-test-renderer";
import type { WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { TerminalContent } from "./TerminalContent";
import { TerminalSnapshotView } from "./TerminalSnapshotView";
import { publishResourceAppearance } from "../../../hooks/workspace/useResourceAppearance";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";

const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
let owner: Document;

function create(element: React.ReactElement, postMessage = jest.fn()) {
  const slot = {
    ownerDocument: owner,
    frame: null as HTMLIFrameElement | null,
    append(frame: HTMLIFrameElement) { this.frame = frame; },
  };
  Object.assign(owner, { createElement: () => Object.assign(new EventTarget(), {
    ownerDocument: owner, parentElement: slot, contentWindow: { postMessage }, remove() { slot.frame = null; },
  }) });
  return createRenderer(element, { createNodeMock: node => node.props.className === "terminal-panel-frame-slot"
    ? slot : { replaceChildren() {} } });
}

function renderedFrame(renderer: ReactTestRenderer) {
  return renderer.root.findByProps({ className: "terminal-panel-frame-slot" }).instance.frame;
}

function publishFrameReady(renderer: ReactTestRenderer, overrides: Record<string, unknown> = {}): void {
  const frame = renderedFrame(renderer);
  const request = (frame.contentWindow.postMessage.mock.calls as [Record<string, string>, string][])
    .findLast(([message]) => message.type === "backyard.terminal.appearance.request")?.[0];
  const event = new Event("message");
  for (const [key, value] of Object.entries({
    origin: window.location.origin, source: frame.contentWindow,
    data: { type: "backyard.terminal.ready", resourceId: new URL(frame.src).searchParams.get("terminalId"),
      url: frame.src, requestId: request?.requestId, documentId: "terminal-document" },
    ...overrides,
  })) Object.defineProperty(event, key, { value });
  window.dispatchEvent(event);
}

afterEach(() => {
  jest.useRealTimers();
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

/** buildGatewayAttachUrl 依赖 window.location.origin；测试环境没有 DOM。 */
function installWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: Object.assign(new EventTarget(), {
      location: { origin: "http://127.0.0.1:8011", port: "8011" },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      getComputedStyle: () => ({ colorScheme: "light", getPropertyValue: () => "" }),
    }),
  });
  owner = Object.assign(new EventTarget(), { defaultView: window, baseURI: window.location.origin }) as Document;
}

function entry(workspaceId: string, resourceId: string): WorkspaceResourceDTO {
  return {
    resource_id: resourceId, workspace_id: workspaceId, kind: "terminal",
    retention_scope: "workspace", owner_revision: 1, source_thread: { session_id: "ses_owner", thread_id: "thr_owner" },
    status: "running", reconciliation_status: "verified", available_actions: [],
    metadata: { title: "主终端" }, created_at: "2026-07-26T01:00:00Z", updated_at: "2026-07-26T02:00:00Z",
  };
}

function panelProps(entries: WorkspaceResourceDTO[], threadTargetUnavailable = false) {
  return {
    apiPort: 0,
    controller: {
      items: entries, loading: false, isResourceBusy: () => false, isCreatePending: false, error: null, refresh: async () => {},
      runResourceAction: async () => entries[0]!, createResource: async () => entries[0]!,
      changeTerminalAppearance: async () => entries[0]!,
    },
    currentThread: null,
    threadTargetUnavailable,
    workspaceId: entries[0]?.workspace_id ? gatewayWorkspaceKey({ gatewayId: "gateway_test", workspaceId: entries[0].workspace_id }) : "",
    workspaceName: "测试工作区",
    selectedId: null,
    onSelect: () => {},
    onResourceOpened: (_resource: WorkspaceResourceDTO) => {},
    onReplaceSelection: (_expectedId: string, _replacementId: string | null) => {},
    showAll: entries.some(item => item.retention_scope === "thread"),
    onShowAll: jest.fn(),
    renderToolbar: (controls => <PanelToolbar controls={controls} />) satisfies RenderPanelToolbar,
    showTerminalMenu: jest.fn(),
    renderNameInput: () => null,
    pickTerminalIcon: async () => undefined,
  };
}

function renderPanel(entries: WorkspaceResourceDTO[], threadTargetUnavailable = false): ReactTestRenderer {
  let renderer!: ReactTestRenderer;
  act(() => {
    renderer = create(<TerminalContent {...panelProps(entries, threadTargetUnavailable)} />);
  });
  return renderer;
}

function deleteAction(renderer: ReactTestRenderer, props: ReturnType<typeof panelProps>, id: string) {
  const row = renderer.root.findByProps({ "data-resource-id": id });
  const more = row.findByProps({ className: "terminal-panel-list-action terminal-panel-list-more" });
  act(() => more.props.onClick({ currentTarget: { getBoundingClientRect: () => ({ left: 5, bottom: 10 }) } }));
  const actions = props.showTerminalMenu.mock.calls.at(-1)![1] as readonly Extract<PanelToolbarControl, { kind: "action" }>[];
  return actions.find(action => action.id === "delete")!;
}

function findFrameFallback(renderer: ReactTestRenderer) {
  return renderer.root.findAll(
    (node) => typeof node.props.className === "string"
      && node.props.className.split(" ").includes("terminal-panel-frame-fallback"),
  )[0];
}

/** 递归收集子节点文本，避开 React 元素树的循环引用。 */
function textOf(node: unknown): string {
  if (typeof node === "string") return node;
  if (typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  if (node && typeof node === "object" && "props" in node) {
    return textOf((node as { props: { children?: unknown } }).props.children);
  }
  return "";
}

describe("TerminalContent 终端连接兜底", () => {
  test("临时终端按资源授权连接；没有焦点 Thread 或切换 Thread 不改变连接", () => {
    installWindow();
    const source = { session_id: "ses_owner", thread_id: "thr_owner" };
    const terminal = { ...entry("workspace_test", "term_temporary"), retention_scope: "thread",
      source_thread: source };
    const props = panelProps([terminal]);
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} />); });
    const url = renderedFrame(renderer).src;
    expect(new URL(url).searchParams.get("sessionId")).toBeNull();
    expect(new URL(url).searchParams.get("threadId")).toBeNull();
    expect(new URL(url).searchParams.get("embedded")).toBe("1");
    act(() => renderer.update(<TerminalContent {...props} currentThread={{ session_id: "ses_other", thread_id: "thr_other" }} />));
    expect(renderedFrame(renderer).src).toBe(url);
    expect(findFrameFallback(renderer)).toBeUndefined();
    act(() => renderer.unmount());
  });

  test("工作区终端没有焦点 Thread仍可连接，不附带 Thread 授权参数", () => {
    installWindow();
    const renderer = renderPanel([entry("workspace_test", "term_independent")]);
    const url = new URL(renderedFrame(renderer).src);
    expect(url.searchParams.has("threadId")).toBe(false);
    expect(url.searchParams.has("sessionId")).toBe(false);
    expect(findFrameFallback(renderer)).toBeUndefined();
    act(() => renderer.unmount());
  });

  test("重命名非选中行不切换终端，原版本失效后关闭编辑且不自动重开", () => {
    installWindow();
    const first = entry("workspace_test", "term_first");
    const second = { ...entry("workspace_test", "term_second"), available_actions: ["terminal-appearance"] };
    const props = panelProps([first, second]);
    const save = jest.fn(async () => second);
    const select = jest.fn();
    let finish!: (title?: string) => void;
    const panel = (target: WorkspaceResourceDTO) => <TerminalContent {...props} onSelect={select}
      controller={{ ...props.controller, items: [first, target], changeTerminalAppearance: save }}
      renderNameInput={(name, done) => { finish = done; return <input defaultValue={name} />; }} />;
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(panel(second)); });
    const row = renderer.root.findByProps({ "data-resource-id": second.resource_id });
    act(() => row.props.onContextMenu({ preventDefault() {}, clientX: 12, clientY: 40 }));
    const [, actions] = props.showTerminalMenu.mock.calls[0]! as unknown as [
      unknown, readonly Extract<PanelToolbarControl, { kind: "action" }>[]];
    act(() => { void actions.find(action => action.id === "rename")!.run(); });
    expect(row.findByType("input").props.defaultValue).toBe("主终端");
    act(() => finish(" 测试名称 "));
    expect(save).toHaveBeenCalledWith(second, { title: "测试名称" });
    const f2 = () => row.findAllByType("button")[0]!.props.onKeyDown({ key: "F2", preventDefault() {}, stopPropagation() {} });
    act(f2);
    expect(row.findAllByType("input")).toHaveLength(1);
    act(() => renderer.update(panel({ ...second, owner_revision: 2 })));
    expect(row.findAllByType("input")).toHaveLength(0);
    act(() => renderer.update(panel(second)));
    expect(row.findAllByType("input")).toHaveLength(0);
    expect(save).toHaveBeenCalledTimes(1);
    expect(select).not.toHaveBeenCalled();
    expect(renderedFrame(renderer).src).toContain(first.resource_id);
    act(() => renderer.unmount());
  });

  test("右侧更多菜单沿 iframe 执行搜索，沿 owner 停止；失效的帧不接收旧资源操作", async () => {
    installWindow();
    const terminal = { ...entry("workspace_test", "term_11111111111111111111111111111111"), available_actions: ["stop"] };
    const props = panelProps([terminal]);
    const postMessage = jest.fn();
    const control = jest.fn(async () => ({ ...terminal, status: "terminated" }));
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} controller={{ ...props.controller, runResourceAction: control }} />, postMessage); });
    const frame = renderedFrame(renderer);
    act(() => publishFrameReady(renderer));
    expect(postMessage).toHaveBeenCalledWith(expect.objectContaining({ type: "backyard.terminal.theme", resourceId: terminal.resource_id }), window.location.origin);
    const more = renderer.root.findByProps({ className: "terminal-panel-list-action terminal-panel-list-more" });
    act(() => more.props.onClick({ currentTarget: { getBoundingClientRect: () => ({ left: 100, bottom: 200 }) } }));
    const [anchor, actions] = props.showTerminalMenu.mock.calls[0]! as unknown as [
      { x: number; y: number }, readonly Extract<PanelToolbarControl, { kind: "action" }>[]];
    expect(anchor).toEqual({ x: 100, y: 200 });
    expect(control).not.toHaveBeenCalled();
    const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
    const writeText = jest.fn(async (_text: string) => {});
    try {
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText } } });
      await actions.find(action => action.id === "copyUri")!.run();
      expect(writeText).toHaveBeenCalledWith("backyard://gateway_test/workspace/workspace_test/resources/terminal/term_11111111111111111111111111111111");
      expect(control).not.toHaveBeenCalled();
    } finally {
      restoreGlobalDescriptor("navigator", originalNavigator);
    }
    const search = actions.find(action => action.id === "search")!;
    expect(search.disabled).toBe(false);
    search.run();
    expect(postMessage).toHaveBeenCalledWith({ type: "backyard.terminal.action", terminalId: terminal.resource_id, action: "search" }, window.location.origin);
    await act(async () => { await actions.find(action => action.id === "stop")!.run(); });
    expect(control).toHaveBeenCalledWith(terminal, "stop");
    // 同一终端曾换路由时，旧菜单也不能控制已改用其他连接的 iframe。
    const changedRoute = new URL(frame.src);
    changedRoute.searchParams.set("gateway_connection_id", "other-connection");
    frame.src = changedRoute.href;
    postMessage.mockClear();
    expect(() => search.run()).toThrow();
    expect(postMessage).not.toHaveBeenCalled();
    act(() => renderer.unmount());
  });
  test("主题变更更新当前帧的完整配色，不重新连接终端或读取资源", () => {
    installWindow();
    const terminal = entry("workspace_test", "term_theme");
    const props = panelProps([terminal]);
    const postMessage = jest.fn();
    const light = {
      terminal: { background: "#ffffff", foreground: "#222222", green: "#008000" },
      terminalSearch: { activeMatchColorOverviewRuler: "#445566", matchOverviewRuler: "#bb9988" },
    };
    const dark = {
      terminal: { background: "#181818", foreground: "#eeeeee", green: "#11ff11" },
      terminalSearch: { activeMatchColorOverviewRuler: "#ffcc88", matchOverviewRuler: "#eeddaa" },
    };
    publishResourceAppearance(owner, light);
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} />, postMessage); });
    const url = renderedFrame(renderer).src;
    act(() => publishFrameReady(renderer));
    expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: "backyard.terminal.theme", resourceId: terminal.resource_id, ...light }), window.location.origin);
    act(() => publishResourceAppearance(owner, dark));
    expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: "backyard.terminal.theme", resourceId: terminal.resource_id, ...dark }), window.location.origin);
    expect(renderedFrame(renderer).src).toBe(url);
    act(() => renderer.unmount());
  });
  test("行尾菜单一次删除运行中的非选中终端，不切换当前选择", async () => {
    installWindow();
    const selected = entry("workspace_test", "terminal_selected");
    const other = { ...entry("workspace_test", "terminal_other"), owner_revision: 7, available_actions: ["stop", "delete"] };
    const control = jest.fn(async () => ({ ...other, status: "deleted" }));
    const select = jest.fn();
    const props = panelProps([selected, other]);
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} selectedId={selected.resource_id}
      onSelect={select} controller={{ ...props.controller, runResourceAction: control }} />); });
    const action = deleteAction(renderer, props, other.resource_id);
    expect(action.disabled).toBe(false);
    await act(async () => { await action.run(); });
    expect(control).toHaveBeenCalledTimes(1);
    expect(control).toHaveBeenCalledWith(other, "delete");
    expect(select).not.toHaveBeenCalled();
    expect(renderedFrame(renderer).src).toContain(selected.resource_id);
    act(() => renderer.unmount());
  });

  test("Delete 键删除当前终端成功后选相邻项，删除最后一项清空选择", async () => {
    installWindow();
    const deleted = { ...entry("workspace_test", "terminal_delete"), status: "exited", available_actions: ["delete"] };
    const sibling = { ...entry("workspace_test", "terminal_keep"), available_actions: ["delete"] };
    const select = jest.fn();
    for (const items of [[deleted, sibling], [deleted]]) {
      const props = panelProps(items);
      const control = jest.fn(async () => ({ ...deleted, status: "deleted" }));
      let renderer!: ReactTestRenderer;
      act(() => { renderer = create(<TerminalContent {...props} selectedId={deleted.resource_id}
        onReplaceSelection={select} controller={{ ...props.controller, runResourceAction: control }} />); });
      const row = renderer.root.findByProps({ "data-resource-id": deleted.resource_id });
      const main = row.findAllByType("button")[0]!;
      await act(async () => { await main.props.onKeyDown({ key: "Delete", preventDefault() {} }); });
      expect(control).toHaveBeenLastCalledWith(deleted, "delete");
      expect(select).toHaveBeenLastCalledWith(deleted.resource_id, items.length === 2 ? sibling.resource_id : null);
      act(() => renderer.unmount());
    }
  });

  test("删除等待期间其他控制独立，只有成功才请求替换原选择", async () => {
    installWindow();
    const target = { ...entry("workspace_test", "terminal_delete"), status: "exited", available_actions: ["delete"] };
    const sibling = { ...entry("workspace_test", "terminal_keep"), available_actions: ["delete"] };
    for (const failed of [false, true]) {
      const pending = Promise.withResolvers<WorkspaceResourceDTO>();
      const select = jest.fn();
      const props = panelProps([target, sibling]);
      const controller = { ...props.controller, runResourceAction: async () => pending.promise };
      let renderer!: ReactTestRenderer;
      act(() => { renderer = create(<TerminalContent {...props} selectedId={target.resource_id}
        onReplaceSelection={select} controller={controller} />); });
      act(() => { void deleteAction(renderer, props, target.resource_id).run(); });
      const busyController = { ...controller, isResourceBusy: (resource: WorkspaceResourceDTO) => resource.resource_id === target.resource_id };
      act(() => renderer.update(<TerminalContent {...props} selectedId={target.resource_id}
        onReplaceSelection={select} controller={busyController} />));
      expect(deleteAction(renderer, props, target.resource_id).disabled).toBe(true);
      expect(deleteAction(renderer, props, sibling.resource_id).disabled).toBe(false);
      expect(renderer.root.findByProps({ "aria-label": "新建交互终端" }).props.disabled).toBe(false);
      expect(renderer.root.findByProps({ "aria-label": "显示临时终端" }).props.disabled).toBeFalsy();
      if (!failed) act(() => renderer.update(<TerminalContent {...props} selectedId={sibling.resource_id}
        onReplaceSelection={select} controller={busyController} />));
      await act(async () => {
        if (failed) pending.reject(new Error("删除失败"));
        else pending.resolve({ ...target, status: "deleted" });
      });
      if (failed) expect(select).not.toHaveBeenCalled();
      else expect(select).toHaveBeenCalledWith(target.resource_id, sibling.resource_id);
      act(() => renderer.unmount());
    }
  });

  test("owner 未允许的终端禁用菜单删除，不调用 writer", () => {
    installWindow();
    const target = { ...entry("workspace_test", "terminal_associated"), status: "exited",
      available_actions: ["stop"] };
    const props = panelProps([target]);
    const control = jest.fn();
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} controller={{ ...props.controller, runResourceAction: control }} />); });
    const row = renderer.root.findByProps({ "data-resource-id": target.resource_id });
    expect(deleteAction(renderer, props, target.resource_id).disabled).toBe(true);
    row.findAllByType("button")[0]!.props.onKeyDown({ key: "Delete", preventDefault() {} });
    expect(control).not.toHaveBeenCalled();
    act(() => renderer.unmount());
  });
  test("右侧终端列表向左拖动扩大，键盘沿分隔线方向调整并限制两端", () => {
    installWindow();
    const renderer = renderPanel([entry("workspace_test", "terminal_ready")]);
    const sash = renderer.root.findByProps({ role: "separator" });
    const list = renderer.root.findByProps({ className: "terminal-panel-list" });
    const target = {
      parentElement: { clientWidth: 1000, getBoundingClientRect: () => ({ left: 100, right: 1100, width: 1000 }) },
      setPointerCapture() {}, hasPointerCapture: () => true, releasePointerCapture() {},
    };
    act(() => sash.props.onPointerDown({ preventDefault() {}, currentTarget: target, pointerId: 1 }));
    act(() => sash.props.onPointerMove({ currentTarget: target, clientX: 900 }));
    expect(list.props.style.flex).toBe("0 1 200px");
    act(() => sash.props.onKeyDown({ preventDefault() {}, currentTarget: target, key: "ArrowLeft" }));
    expect(list.props.style.flex).toBe("0 1 220px");
    act(() => sash.props.onKeyDown({ preventDefault() {}, currentTarget: target, key: "ArrowRight" }));
    expect(list.props.style.flex).toBe("0 1 200px");
    act(() => sash.props.onPointerMove({ currentTarget: target, clientX: 0 }));
    expect(list.props.style.flex).toBe("0 1 460px");
    act(() => sash.props.onPointerMove({ currentTarget: target, clientX: 1200 }));
    expect(list.props.style.flex).toBe("0 1 40px");
    act(() => sash.props.onPointerUp({ currentTarget: target, pointerId: 1 }));
    act(() => sash.props.onPointerMove({ currentTarget: target, clientX: 900 }));
    expect(list.props.style.flex).toBe("0 1 40px");
    act(() => renderer.unmount());
  });

  test("新建分体菜单向原 writer 传递明确的保留范围，选择器按 ID 切换", async () => {
    installWindow();
    const first = entry("workspace_test", "terminal_first");
    const second = entry("workspace_test", "terminal_second");
    const props = panelProps([first, second]);
    const currentThread = { session_id: "ses_owner", thread_id: "thr_owner" };
    const createTerminal = jest.fn(async () => second);
    const select = jest.fn();
    const opened = jest.fn();
    let controls: readonly PanelToolbarControl[] = [];
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} currentThread={currentThread}
      controller={{ ...props.controller, createResource: createTerminal }} onSelect={select} onResourceOpened={opened}
      renderToolbar={items => { controls = items; return null; }} />); });
    const createControl = controls.find(control => control.id === "create");
    if (createControl?.kind !== "action") throw new Error("缺少新建终端操作");
    expect(createControl.label).toBe("新建交互终端");
    expect(createControl.alternatives?.[0]?.label).toBe("新建交互终端（随当前线程释放）");
    await act(async () => { await createControl.run(); });
    expect(createTerminal).toHaveBeenLastCalledWith(null, "workspace");
    expect(opened).toHaveBeenLastCalledWith(second);
    await act(async () => { await createControl.alternatives![0]!.run(); });
    expect(createTerminal).toHaveBeenLastCalledWith(currentThread, "thread");
    const selector = controls.find(control => control.id === "terminal");
    if (selector?.kind !== "select") throw new Error("缺少终端选择器");
    act(() => selector.onChange("terminal_first"));
    expect(select).toHaveBeenLastCalledWith("terminal_first");
    act(() => renderer.update(<TerminalContent {...props} currentThread={null}
      controller={{ ...props.controller, createResource: createTerminal }} onSelect={select}
      renderToolbar={items => { controls = items; return null; }} />));
    const workspaceCreate = controls.find(control => control.id === "create");
    if (workspaceCreate?.kind !== "action") throw new Error("缺少工作区新建终端操作");
    expect(workspaceCreate.disabled).toBe(false);
    expect(workspaceCreate.alternatives).toBeUndefined();
    await act(async () => { await workspaceCreate.run(); });
    expect(createTerminal).toHaveBeenLastCalledWith(null, "workspace");
    act(() => renderer.unmount());
  });

  test("同名终端按明确 ID 连接第二项", () => {
    installWindow();
    const items = [entry("workspace_test", "terminal_first"), entry("workspace_test", "terminal_second")];
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...panelProps(items)} selectedId="terminal_second" />); });
    expect(renderedFrame(renderer).src).toContain("terminal_second");
    expect(renderedFrame(renderer).src).not.toContain("terminal_first");
    act(() => renderer.unmount());
  });

  test("工作区保留的单次命令已结束时直接回放输出，不打开交互终端", () => {
    installWindow();
    const renderer = renderPanel([{ ...entry("workspace_test", "term_completed"),
      status: "completed", metadata: { title: "单次命令", last_command: "pwd", exit_code: 0 } }]);
    expect(renderer.root.findAllByProps({ className: "terminal-panel-frame-slot" })).toHaveLength(0);
    expect(findFrameFallback(renderer)).toBeUndefined();
    expect(renderer.root.findByType(TerminalSnapshotView).props.resourceId).toBe("term_completed");
    const row = renderer.root.findByProps({ "data-resource-id": "term_completed" });
    const button = row.findAllByType("button")[0]!;
    expect(textOf(button.props.children)).toContain("命令已结束");
    expect(row.findAllByType(TooltipButton)[0]!.props.tooltip).toContain("由工作区管理");
    act(() => renderer.unmount());
  });

  test("同名旧终端明确显示退出状态和历史，不被运行中终端替代或当成连接故障", () => {
    installWindow();
    const items = [entry("workspace_test", "terminal_live"), {
      ...entry("workspace_test", "terminal_old"), status: "exited", reconciliation_status: "reconcile_required",
      error: "Node 运行时 身份或连接尚待核实", metadata: { title: "主终端", exit_code: 0 },
    }];
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...panelProps(items)} selectedId="terminal_old" />); });
    expect(renderer.root.findAllByProps({ className: "terminal-panel-frame-slot" })).toHaveLength(0);
    expect(findFrameFallback(renderer)).toBeUndefined();
    expect(renderer.root.findByType(TerminalSnapshotView).props.resourceId).toBe("terminal_old");
    expect(renderer.root.findAllByProps({ className: "terminal-panel-history-status" })).toHaveLength(0);
    const list = renderer.root.findByProps({ className: "terminal-panel-list" });
    const rows = list.findAll(node => node.type === "button" && String(node.props.className).split(" ").includes("terminal-panel-list-item"));
    expect(textOf(rows[0]!.props.children)).toContain("运行中");
    expect(textOf(rows[1]!.props.children)).toContain("已退出");
    expect(rows[1]!.parent!.props.tooltip).toContain("退出码 0");
    // 仍显示后端真实错误；历史展示不修改或伪造 owner 的核实结果。
    expect(renderer.root.findByProps({ className: "feedback-announcement" }).props.children).toContain("身份或连接尚待核实");
    expect(renderer.root.findByProps({ className: "feedback-announcement" }).props.children).toContain("终端已退出，当前显示历史输出；资源恢复状态待确认");
    act(() => renderer.update(<TerminalContent {...panelProps(items)} selectedId="terminal_live" />));
    expect(renderedFrame(renderer).src).toContain("terminal_live");
    expect(renderer.root.findAllByType("details")).toHaveLength(0);
    expect(renderer.root.findAllByType(TerminalSnapshotView)).toHaveLength(0);
    act(() => renderer.unmount());
  });

  test("身份未核实的终端拒绝连接，历史输出独立于连接告警", () => {
    installWindow();
    const renderer = renderPanel([{ ...entry("workspace_test", "terminal_unknown"), reconciliation_status: "unknown" }]);
    expect(renderer.root.findAllByProps({ className: "terminal-panel-frame-slot" })).toHaveLength(0);
    const alert = findFrameFallback(renderer)!;
    expect(textOf(alert.props.children)).toContain("终端运行状态尚待核实");
    expect(alert.findAllByType(TerminalSnapshotView)).toHaveLength(0);
    expect(renderer.root.findByType(TerminalSnapshotView).props.resourceId).toBe("terminal_unknown");
    act(() => renderer.unmount());
  });
  test("明确选择的终端消失后不连接清单中的其它终端", () => {
    installWindow();
    let renderer!: ReactTestRenderer;
    act(() => {
      renderer = create(<TerminalContent {...panelProps([entry("workspace_test", "terminal_other")])} selectedId="terminal_deleted" />);
    });
    expect(renderer.root.findAllByProps({ className: "terminal-panel-frame-slot" })).toHaveLength(0);
    expect(textOf(renderer.root.findByProps({ role: "alert" }).props.children)).toContain("terminal_deleted");
    act(() => renderer.unmount());
  });

  test("终端 iframe 长时间未就绪时给出超时说明与重试入口", () => {
    installWindow();
    jest.useFakeTimers();
    const renderer = renderPanel([entry("workspace_test", "terminal_ready")]);

    // 刚挂载时只显示 iframe，不应立刻报超时。
    expect(findFrameFallback(renderer)).toBeUndefined();

    // 模拟每两秒取得内容相同的新列表对象，不能因此无限延长 iframe 的期限。
    for (let elapsed = 0; elapsed < 16_000; elapsed += 2_000) {
      act(() => { jest.advanceTimersByTime(2_000); });
      act(() => renderer.update(<TerminalContent {...panelProps([entry("workspace_test", "terminal_ready")])} />));
    }

    const fallback = findFrameFallback(renderer);
    expect(fallback).toBeDefined();
    expect(textOf(fallback!.props.children)).toContain("15 秒仍未就绪");
    renderer.unmount();
  });

  test("HTML 加载完成但模块未初始化仍会超时，不能误报就绪", () => {
    installWindow();
    jest.useFakeTimers();
    const renderer = renderPanel([entry("workspace_test", "terminal_ready")]);
    act(() => renderedFrame(renderer).dispatchEvent(new Event("load")));
    act(() => { jest.advanceTimersByTime(16_000); });
    expect(findFrameFallback(renderer)).toBeDefined();
    act(() => renderer.unmount());
  });

  test("只有当前终端同源 iframe 的初始化确认才能结束就绪等待", () => {
    installWindow();
    jest.useFakeTimers();
    const renderer = renderPanel([entry("workspace_test", "terminal_ready")]);
    act(() => {
      publishFrameReady(renderer, { origin: "http://another-host" });
      publishFrameReady(renderer, { source: {} });
      publishFrameReady(renderer, { data: { type: "backyard.terminal.ready", resourceId: "terminal_other" } });
      jest.advanceTimersByTime(16_000);
    });
    expect(findFrameFallback(renderer)).toBeDefined();
    act(() => publishFrameReady(renderer));
    act(() => renderer.update(<TerminalContent {...panelProps([entry("workspace_test", "terminal_ready")])} />));
    act(() => {
      jest.advanceTimersByTime(60_000);
    });

    expect(findFrameFallback(renderer)).toBeUndefined();
    renderer.unmount();
  });

  test("缺少 workspace_id 时明确报错而不是静默空白", () => {
    installWindow();
    const renderer = renderPanel([entry("", "terminal_missing_workspace")]);

    const fallback = findFrameFallback(renderer);
    expect(fallback).toBeDefined();
    const text = textOf(fallback!.props.children);
    expect(text).toContain("终端暂不可连接");
    expect(text).toContain("workspace_id");
    renderer.unmount();
  });

  test("资源错误和操作错误归属左侧终端内容，不进入工具栏或右侧列表", () => {
    installWindow();
    const props = panelProps([{
      ...entry("workspace_test", "terminal_error"),
      error: "终端运行状态尚待核实",
    }]);
    const renderer = create(
      <TerminalContent
        {...props}
        controller={{ ...props.controller, error: "刷新终端失败" }}
      />,
    );

    const toolbar = renderer.root.findByType(PanelToolbar);
    const errorSlot = renderer.root.findByProps({ className: "panel-corner-feedback" });
    const alert = errorSlot.findByProps({ role: "alert" });
    expect(toolbar.findAll((node) => node.props.role === "alert")).toHaveLength(0);
    expect(errorSlot.parent?.props.className).toBe("terminal-panel-viewer");
    expect(textOf(alert.props.children)).toBe("终端运行状态尚待核实 · 刷新终端失败");
    expect(findFrameFallback(renderer)).toBeUndefined();
    renderer.unmount();
  });

  test("保留到工作区后重新取得查看授权，普通刷新不重挂", () => {
    installWindow();
    const terminal = { ...entry("workspace_test", "term_test"), retention_scope: "thread" as const };
    const props = panelProps([terminal]);
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(<TerminalContent {...props} />); });
    const original = renderedFrame(renderer);
    act(() => renderer.update(<TerminalContent {...panelProps([{ ...terminal }])} />));
    expect(renderedFrame(renderer)).toBe(original);
    act(() => renderer.update(<TerminalContent {...panelProps([{ ...terminal, owner_revision: 2, retention_scope: "workspace" }])} />));
    expect(renderedFrame(renderer)).not.toBe(original);
    act(() => renderer.unmount());
  });

  test("child 目标尚未解析时禁用新建与资源管理操作", () => {
    installWindow();
    const renderer = renderPanel([entry("workspace_test", "term_pending_target")], true);

    const createButton = renderer.root.findAllByType("button").find(
      (button) => textOf(button.props.children) === "新建交互终端",
    );
    expect(createButton?.props.disabled).toBe(true);
    expect(renderer.root.findAllByProps({ className: "terminal-panel-frame-slot" })).toHaveLength(0);
    renderer.unmount();
  });
});
