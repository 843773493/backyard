import { afterEach, describe, expect, jest, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as api from "../../api/workspaceResources";
import type { WorkspaceConnectionKind, WorkspaceResourceDTO } from "../../api/workspaceResources";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import { useWorkspaceResources } from "./useWorkspaceResources";
import type { DispatchWorkspaceResourceAction, WorkspaceResourceActionSource } from "./resourceActions";

const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
const renderers: ReactTestRenderer[] = [];
const restores: Array<() => void> = [];
const runResourceAction: DispatchWorkspaceResourceAction = (action, source, thread) => source.run(action, thread);

afterEach(() => {
  for (const renderer of renderers.splice(0)) act(() => renderer.unmount());
  for (const restore of restores.splice(0)) restore();
  jest.useRealTimers();
  restoreGlobalDescriptor("window", originalWindow);
});

function resource(revision = 1, id = "term_current"): WorkspaceResourceDTO {
  return {
    resource_id: id, workspace_id: "backend-uuid", kind: "terminal", retention_scope: "thread",
    source_thread: { session_id: "ses_owner", thread_id: "thr_actual" },
    thread_associations: [{ session_id: "ses_owner", thread_id: "thr_actual" }],
    owner_revision: revision, status: "running", reconciliation_status: "verified", available_actions: ["promote", "detach"],
    metadata: { title: `版本 ${revision}` }, created_at: "2026-10-05T00:00:00Z", updated_at: "2026-10-05T00:00:00Z",
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

async function mount(kind: WorkspaceConnectionKind = "terminal", dispatch: DispatchWorkspaceResourceAction = runResourceAction,
  initialRetention?: "workspace") {
  let current!: ReturnType<typeof useWorkspaceResources>;
  let onChange = (_ids: string[] | null) => {};
  let intervals = 0;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setInterval: () => { intervals += 1; return 1; }, clearInterval: () => {},
  } });
  const observe = spyOn(api, "observeWorkspaceResources").mockImplementation((_port, _workspace, changed, signal) => {
    onChange = changed;
    changed(null);
    return new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
  });
  restores.push(() => observe.mockRestore());
  function Probe({ workspaceId, retentionScope }: { workspaceId: string; retentionScope?: "workspace" }) {
    current = useWorkspaceResources(49_945, workspaceId, kind, true, dispatch, retentionScope);
    return null;
  }
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<Probe workspaceId="gateway-a" retentionScope={initialRetention} />); });
  renderers.push(renderer);
  return {
    current: () => current,
    notify: (ids: string[] | null = null) => onChange(ids),
    intervals: () => intervals,
    unmount: () => { act(() => renderer.unmount()); renderers.splice(renderers.indexOf(renderer), 1); },
    switchTo: async (workspaceId: string) => { await act(async () => renderer.update(<Probe workspaceId={workspaceId} />)); },
    showAll: async () => { await act(async () => renderer.update(<Probe workspaceId="gateway-a" />)); },
  };
}

function stubList() {
  const list = spyOn(api, "listWorkspaceResources").mockResolvedValue({ workspace_id: "backend-uuid", items: [resource()] });
  restores.push(() => list.mockRestore());
  return list;
}

describe("工作区连接 owner 镜像", () => {
  test("默认只请求工作区保留终端，显式切换后才请求全量", async () => {
    const temporary = resource();
    const kept = { ...resource(2, "term_kept"), retention_scope: "workspace" as const };
    const list = stubList().mockResolvedValueOnce({ workspace_id: "backend-uuid", items: [kept] })
      .mockResolvedValueOnce({ workspace_id: "backend-uuid", items: [kept, temporary] });
    const mounted = await mount("terminal", runResourceAction, "workspace");
    expect(list.mock.calls).toEqual([[49_945, "gateway-a", "terminal", expect.any(AbortSignal), "workspace"]]);
    expect(mounted.current().items).toEqual([kept]);
    await mounted.showAll();
    expect(list.mock.calls[1]).toEqual([49_945, "gateway-a", "terminal", expect.any(AbortSignal), undefined]);
    expect(mounted.current().items).toEqual([kept, temporary]);
  });
  test("快照失败保留错误并有界补读，不依赖下一次变化", async () => {
    jest.useFakeTimers();
    const list = stubList().mockRejectedValueOnce(new Error("短暂断连"));
    const mounted = await mount();
    expect(mounted.current().error).toContain("短暂断连");
    await act(async () => { jest.advanceTimersByTime(1000); });
    expect(list).toHaveBeenCalledTimes(2);
    expect(mounted.current().items).toEqual([resource()]);
    expect(mounted.current().error).toBeNull();
  });

  test("连续失败最多补读两次，卸载取消待执行的补读", async () => {
    jest.useFakeTimers();
    const list = stubList().mockRejectedValue(new Error("持续断连"));
    const mounted = await mount();
    await act(async () => { jest.advanceTimersByTime(1000); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    await act(async () => { jest.advanceTimersByTime(60_000); });
    expect(list).toHaveBeenCalledTimes(3);
    expect(mounted.current().error).toContain("持续断连");
    await act(async () => mounted.notify());
    expect(list).toHaveBeenCalledTimes(4);
    mounted.unmount();
    await act(async () => { jest.advanceTimersByTime(60_000); });
    expect(list).toHaveBeenCalledTimes(4);
  });

  test("终端静止时没有轮询定时器，资源变化才补读清单", async () => {
    const list = stubList();
    const mounted = await mount();
    expect(mounted.intervals()).toBe(0);
    expect(list).toHaveBeenCalledTimes(1);
    list.mockResolvedValue({ workspace_id: "backend-uuid", items: [resource(2)] });
    await act(async () => mounted.notify());
    expect(list).toHaveBeenCalledTimes(2);
    expect(mounted.current().items).toEqual([resource(2)]);
  });
  test("读取期间的变化合并为一次补读，旧快照先展示后由新快照确认", async () => {
    const first = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const later = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    stubList().mockReturnValueOnce(first.promise).mockReturnValue(later.promise);
    const mounted = await mount();
    act(() => mounted.notify());
    act(() => mounted.notify());
    await act(async () => { first.resolve({ workspace_id: "backend-uuid", items: [resource()] }); });
    expect(mounted.current().items).toEqual([resource()]);
    await act(async () => { later.resolve({ workspace_id: "backend-uuid", items: [resource(2)] }); });
    expect(mounted.current().items).toEqual([resource(2)]);
    expect(mounted.current().loading).toBe(false);
  });

  test("只补读变化的资源，删除时保留其他资源", async () => {
    const other = resource(3, "term_other");
    const list = stubList().mockResolvedValueOnce({ workspace_id: "backend-uuid", items: [resource(), other] });
    const mounted = await mount();
    const pending = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    list.mockReturnValue(pending.promise);
    const control = spyOn(api, "controlWorkspaceResource").mockResolvedValue(resource(2, "term_other"));
    restores.push(() => control.mockRestore());
    act(() => mounted.notify(["term_current"]));
    await act(async () => { await mounted.current().runResourceAction(other, "promote"); });
    await act(async () => { pending.resolve({ workspace_id: "backend-uuid", items: [] }); });
    expect(list).toHaveBeenLastCalledWith(49_945, "gateway-a", "terminal", expect.any(AbortSignal), undefined, new Set(["term_current"]));
    expect(mounted.current().items).toEqual([other]);
  });

  test("视图关闭后迟到的读取不继续补读变化", async () => {
    const pending = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const list = stubList().mockReturnValue(pending.promise);
    const mounted = await mount();
    act(() => mounted.notify());
    mounted.unmount();
    await act(async () => { pending.resolve({ workspace_id: "backend-uuid", items: [resource()] }); });
    expect(list).toHaveBeenCalledTimes(1);
  });

  test("原按钮通过统一命令的临时句柄执行，仅写一次并完整替换回执", async () => {
    stubList();
    const promoted = { ...resource(2), retention_scope: "workspace", thread_associations: [] };
    const control = spyOn(api, "controlWorkspaceResource").mockResolvedValue(promoted);
    restores.push(() => control.mockRestore());
    const seen: WorkspaceResourceActionSource[] = [];
    const dispatch: DispatchWorkspaceResourceAction = async (action, source, thread) => {
      seen.push(source); return source.run(action, thread);
    };
    const mounted = await mount("terminal", dispatch);
    await act(async () => { await mounted.current().runResourceAction(resource(), "promote"); });
    expect(seen).toHaveLength(1);
    expect(seen[0]!.workspaceKey).toBe("gateway-a");
    expect(control).toHaveBeenCalledTimes(1);
    expect(mounted.current().items).toEqual([promoted]);
  });

  test("命令取消不执行原句柄，不伪造成功或修改资源镜像", async () => {
    stubList();
    const control = spyOn(api, "controlWorkspaceResource");
    restores.push(() => control.mockRestore());
    const mounted = await mount("terminal", async () => undefined);
    await act(async () => { await expect(mounted.current().runResourceAction(resource(), "promote")).rejects.toThrow("已取消"); });
    expect(control).not.toHaveBeenCalled();
    expect(mounted.current().items).toEqual([resource()]);
    expect(mounted.current().isResourceBusy(resource())).toBe(false);
  });

  test("A→B→A后旧命令句柄不能写入后来恢复的A范围", async () => {
    const list = stubList();
    const control = spyOn(api, "controlWorkspaceResource");
    restores.push(() => control.mockRestore());
    let source!: WorkspaceResourceActionSource;
    const mounted = await mount("terminal", async (_, value) => { source = value; return undefined; });
    await act(async () => { await expect(mounted.current().runResourceAction(resource(), "promote")).rejects.toThrow("已取消"); });
    await mounted.switchTo("gateway-b"); await mounted.switchTo("gateway-a");
    await expect(source.run("promote")).rejects.toThrow("缺少当前工作区");
    expect(control).not.toHaveBeenCalled(); expect(list).toHaveBeenCalledTimes(3);
  });

  test("在途写入失败时若范围已切换，不向旧owner追加回读或污染新错误", async () => {
    const list = stubList();
    let reject!: (cause: Error) => void;
    const response = new Promise<WorkspaceResourceDTO>((_, fail) => { reject = fail; });
    const control = spyOn(api, "controlWorkspaceResource").mockImplementation(() => response);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    let operation!: Promise<WorkspaceResourceDTO | string>;
    act(() => { operation = mounted.current().runResourceAction(resource(), "promote").catch(String); });
    await mounted.switchTo("gateway-b");
    await act(async () => { reject(new Error("原A写入结果未知")); await operation; });
    expect(await operation).toContain("原A写入结果未知");
    expect(list).toHaveBeenCalledTimes(2); expect(mounted.current().error).toBeNull();
  });

  test("Browser 使用相同控制器按明确种类查询、创建并替换完整 owner", async () => {
    const browser: WorkspaceResourceDTO = { ...resource(3, "browser_current"), kind: "browser", retention_scope: "workspace", thread_associations: [] };
    const list = stubList().mockResolvedValue({ workspace_id: "backend-uuid", items: [browser] });
    const created: WorkspaceResourceDTO = { ...browser, resource_id: "browser_created", owner_revision: 1 };
    const createBrowser = spyOn(api, "createWorkspaceBrowser").mockResolvedValue(created);
    restores.push(() => createBrowser.mockRestore());
    const mounted = await mount("browser");
    expect(list).toHaveBeenCalledWith(49_945, "gateway-a", "browser", expect.any(AbortSignal), undefined, undefined);
    const thread = { session_id: "ses_owner", thread_id: "thr_actual" };
    await act(async () => { await mounted.current().createResource(thread, "workspace"); });
    expect(createBrowser).toHaveBeenCalledWith(49_945, "gateway-a", thread, "workspace");
    expect(mounted.current().items).toEqual([created, browser]);
  });
  test("管理成功的完整对象不会被开始前的迟到刷新覆盖", async () => {
    const oldList = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const list = stubList().mockImplementation(() => oldList.promise);
    const promoted = { ...resource(2), retention_scope: "workspace" };
    const control = spyOn(api, "controlWorkspaceResource").mockResolvedValue(promoted);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    await act(async () => { await mounted.current().runResourceAction(resource(), "promote"); });
    list.mockResolvedValue({ workspace_id: "backend-uuid", items: [promoted] });
    await act(async () => mounted.notify());
    await act(async () => { oldList.resolve({ workspace_id: "backend-uuid", items: [resource()] }); });
    expect(mounted.current().items).toEqual([promoted]);
    expect(mounted.current().loading).toBe(false);
  });

  test.each([true, false])("读取先完成为 %s 时，旧写入回执不能覆盖较新的 owner", async (readFirst) => {
    const snapshot = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const write = deferred<WorkspaceResourceDTO>();
    const authoritative = { ...resource(3), status: "terminated" };
    const list = stubList();
    const control = spyOn(api, "controlWorkspaceResource").mockReturnValue(write.promise);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    list.mockReturnValueOnce(snapshot.promise);
    let read!: Promise<void>;
    let operation!: Promise<WorkspaceResourceDTO>;
    act(() => {
      operation = mounted.current().runResourceAction(resource(), "promote");
      read = mounted.current().refresh(false);
    });
    const finishRead = () => act(async () => {
      snapshot.resolve({ workspace_id: "backend-uuid", items: [authoritative] });
      await read;
    });
    const finishWrite = () => act(async () => { write.resolve(resource(2)); await operation; });
    if (readFirst) {
      await finishRead();
      await finishWrite();
    } else {
      await finishWrite();
      await finishRead();
    }
    expect(mounted.current().items).toEqual([authoritative]);
  });

  test("同一传输版本下，迟到的改名回执不覆盖较新的终端外观", async () => {
    const list = stubList();
    const pending = deferred<WorkspaceResourceDTO>();
    const write = spyOn(api, "setTerminalAppearance").mockReturnValue(pending.promise);
    restores.push(() => write.mockRestore());
    const mounted = await mount();
    const earlier = { ...resource(), metadata: { title: "第一次改名" }, updated_at: "2026-10-05T00:00:01.000001+00:00" };
    const latest = { ...earlier, metadata: { title: "另一端改名" }, updated_at: "2026-10-05T00:00:01.000002+00:00" };
    let operation!: Promise<WorkspaceResourceDTO>;
    act(() => { operation = mounted.current().changeTerminalAppearance(resource(), { title: "第一次改名" }); });
    list.mockResolvedValue({ workspace_id: "backend-uuid", items: [latest] });
    await act(async () => mounted.notify());
    await act(async () => { pending.resolve(earlier); await operation; });
    expect(mounted.current().items).toEqual([latest]);
  });

  test("管理进行中仍补读其他资源，并拒绝同资源重叠写入", async () => {
    const list = stubList();
    const other = resource(1, "term_other");
    const response = deferred<WorkspaceResourceDTO>();
    const control = spyOn(api, "controlWorkspaceResource").mockImplementation(() => response.promise);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    let operation!: Promise<WorkspaceResourceDTO>;
    act(() => { operation = mounted.current().runResourceAction(resource(), "promote"); });
    expect(mounted.current().isResourceBusy(resource())).toBe(true);
    list.mockResolvedValue({ workspace_id: "backend-uuid", items: [resource(), other] });
    await act(async () => mounted.notify());
    expect(list).toHaveBeenCalledTimes(2);
    expect(mounted.current().items).toEqual([resource(), other]);
    await expect(mounted.current().runResourceAction(resource(), "stop")).rejects.toThrow("尚未完成");
    await act(async () => { response.resolve(resource(2)); await operation; });
    expect(mounted.current().isResourceBusy(resource())).toBe(false);
  });

  test("失败回读期间可删除另一终端，旧快照不能恢复已删资源", async () => {
    const other = resource(1, "term_other");
    const oldSnapshot = { workspace_id: "backend-uuid", items: [resource(), other] };
    const staleRead = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const list = stubList().mockResolvedValueOnce(oldSnapshot).mockReturnValueOnce(staleRead.promise);
    const deletion = deferred<WorkspaceResourceDTO>();
    const control = spyOn(api, "controlWorkspaceResource").mockRejectedValueOnce(new Error("停止失败"))
      .mockReturnValueOnce(deletion.promise);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    let failure!: Promise<string>;
    await act(async () => { failure = mounted.current().runResourceAction(resource(), "stop").then(() => "", String); });
    expect(list).toHaveBeenCalledTimes(2);
    expect(mounted.current().isResourceBusy(resource())).toBe(true);
    expect(mounted.current().isResourceBusy(other)).toBe(false);
    let deleteOther!: Promise<WorkspaceResourceDTO>;
    act(() => { deleteOther = mounted.current().runResourceAction(other, "delete"); });
    expect(mounted.current().isResourceBusy(other)).toBe(true);
    await act(async () => { deletion.resolve({ ...other, status: "deleted" }); await deleteOther; });
    expect(mounted.current().items).toEqual([resource()]);
    await act(async () => { staleRead.resolve(oldSnapshot); await failure; });
    expect(mounted.current().items).toEqual([resource()]);
    expect(mounted.current().error).toContain("停止失败");
    expect(list).toHaveBeenCalledTimes(2);
    expect(control).toHaveBeenCalledTimes(2);
  });

  test("切换终端显示范围保留在途删除，回执不丢失", async () => {
    const kept = { ...resource(1, "term_kept"), retention_scope: "workspace" as const };
    const list = stubList().mockResolvedValueOnce({ workspace_id: "backend-uuid", items: [kept] })
      .mockResolvedValueOnce({ workspace_id: "backend-uuid", items: [kept, resource()] });
    const deletion = deferred<WorkspaceResourceDTO>();
    const control = spyOn(api, "controlWorkspaceResource").mockReturnValue(deletion.promise);
    restores.push(() => control.mockRestore());
    const mounted = await mount("terminal", runResourceAction, "workspace");
    let operation!: Promise<WorkspaceResourceDTO>;
    act(() => { operation = mounted.current().runResourceAction(kept, "delete"); });
    await mounted.showAll();
    expect(mounted.current().items).toEqual([kept, resource()]);
    expect(mounted.current().isResourceBusy(kept)).toBe(true);
    await expect(mounted.current().runResourceAction(kept, "delete")).rejects.toThrow("尚未完成");
    await act(async () => { deletion.resolve({ ...kept, status: "deleted" }); await operation; });
    expect(mounted.current().items).toEqual([resource()]);
    expect(list.mock.calls[1]).toEqual([49_945, "gateway-a", "terminal", expect.any(AbortSignal), undefined]);
    expect(control).toHaveBeenCalledTimes(1);
  });

  test("失败后重取完整 owner 对象，自动更新保留操作错误", async () => {
    const list = stubList();
    const control = spyOn(api, "controlWorkspaceResource").mockRejectedValue(new Error("409 版本冲突"));
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    const authoritative = { ...resource(4), thread_associations: [] };
    list.mockResolvedValue({ workspace_id: "backend-uuid", items: [authoritative] });
    await act(async () => { await expect(mounted.current().runResourceAction(resource(), "detach")).rejects.toThrow("版本冲突"); });
    expect(mounted.current().items).toEqual([authoritative]);
    await act(async () => { await mounted.current().refresh(false); });
    expect(mounted.current().error).toContain("409 版本冲突");
    await act(async () => { await mounted.current().refresh(); });
    expect(mounted.current().error).toBeNull();
  });

  test("只在同一资源的同一操作成功时清除错误", async () => {
    stubList();
    const other = resource(1, "term_other");
    const stopped = { ...resource(2), status: "terminated" };
    const control = spyOn(api, "controlWorkspaceResource").mockRejectedValueOnce(new Error("终端暂被占用"))
      .mockResolvedValueOnce(other).mockResolvedValueOnce(resource(2)).mockResolvedValueOnce(stopped);
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    await act(async () => { await expect(mounted.current().runResourceAction(resource(), "stop")).rejects.toThrow("终端暂被占用"); });
    await act(async () => { await mounted.current().runResourceAction(other, "stop"); });
    expect(mounted.current().error).toContain("终端暂被占用");
    await act(async () => { await mounted.current().runResourceAction(resource(), "promote"); });
    expect(mounted.current().error).toContain("终端暂被占用");
    await act(async () => { await mounted.current().runResourceAction(resource(2), "stop"); });
    expect(mounted.current().items[0]).toEqual(stopped);
    expect(mounted.current().error).toBeNull();
  });

  test("工作区 A→B→A 后旧创建回执不能加入新视图", async () => {
    stubList();
    const response = deferred<WorkspaceResourceDTO>();
    const createTerminal = spyOn(api, "createWorkspaceTerminal").mockImplementation(() => response.promise);
    restores.push(() => createTerminal.mockRestore());
    const mounted = await mount();
    let operation!: Promise<WorkspaceResourceDTO | string>;
    act(() => { operation = mounted.current().createResource({ session_id: "ses_owner", thread_id: "thr_actual" }, "workspace").catch((cause: unknown) => String(cause)); });
    expect(mounted.current().isCreatePending).toBe(true);
    expect(mounted.current().isResourceBusy(resource())).toBe(false);
    expect(createTerminal).toHaveBeenCalledWith(49_945, "gateway-a", { session_id: "ses_owner", thread_id: "thr_actual" }, "workspace");
    await mounted.switchTo("gateway-b");
    await mounted.switchTo("gateway-a");
    await act(async () => { response.resolve(resource(1, "term_old_create")); await operation; });
    expect(mounted.current().items.map((item) => item.resource_id)).toEqual(["term_current"]);
    expect(mounted.current().isCreatePending).toBe(false);
    expect(mounted.current().error).toBeNull();
    expect(await operation).toContain("原工作区");
  });

  test("持久 Chromium 打开、停止和删除共用互斥，普通浏览器独立创建", async () => {
    const persistent = { ...resource(1, "browser_persistent"), kind: "browser", metadata: { persistent: true } } satisfies WorkspaceResourceDTO;
    const isolated = { ...persistent, resource_id: "browser_isolated", metadata: {} };
    stubList().mockResolvedValue({ workspace_id: "backend-uuid", items: [persistent] });
    const opened = deferred<WorkspaceResourceDTO>();
    const deleted = deferred<WorkspaceResourceDTO>();
    const open = spyOn(api, "openPersistentWorkspaceBrowser").mockReturnValue(opened.promise);
    const control = spyOn(api, "controlWorkspaceResource").mockReturnValue(deleted.promise);
    const createBrowser = spyOn(api, "createWorkspaceBrowser").mockResolvedValue(isolated);
    restores.push(() => open.mockRestore(), () => control.mockRestore(), () => createBrowser.mockRestore());
    const mounted = await mount("browser");
    let opening!: Promise<WorkspaceResourceDTO>;
    act(() => { opening = mounted.current().openPersistentBrowser(); });
    expect(mounted.current().isResourceBusy(persistent)).toBe(true);
    expect(mounted.current().isResourceBusy(isolated)).toBe(false);
    expect(mounted.current().isCreatePending).toBe(false);
    await expect(mounted.current().runResourceAction(persistent, "stop")).rejects.toThrow("尚未完成");
    await expect(mounted.current().runResourceAction(persistent, "delete")).rejects.toThrow("尚未完成");
    expect(control).not.toHaveBeenCalled();
    await act(async () => {
      await mounted.current().createResource(null, "workspace");
      opened.resolve(persistent);
      await opening;
    });
    let deleting!: Promise<WorkspaceResourceDTO>;
    act(() => { deleting = mounted.current().runResourceAction(persistent, "delete"); });
    expect(mounted.current().isPersistentBrowserPending).toBe(true);
    await expect(mounted.current().openPersistentBrowser()).rejects.toThrow("尚未完成");
    await act(async () => { deleted.resolve({ ...persistent, status: "deleted" }); await deleting; });
    expect(mounted.current().items).toEqual([isolated]);
    expect(open).toHaveBeenCalledTimes(1);
  });

  test("排队的手动刷新在另一写入尚未结束时清除旧错误", async () => {
    const list = stubList();
    const failedRead = deferred<Awaited<ReturnType<typeof api.listWorkspaceResources>>>();
    const write = deferred<WorkspaceResourceDTO>();
    const control = spyOn(api, "controlWorkspaceResource").mockReturnValueOnce(write.promise)
      .mockRejectedValueOnce(new Error("停止失败"));
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    list.mockReturnValueOnce(failedRead.promise);
    let writing!: Promise<WorkspaceResourceDTO>;
    let failure!: Promise<string>;
    await act(async () => {
      writing = mounted.current().runResourceAction(resource(), "promote");
      failure = mounted.current().runResourceAction(resource(1, "term_other"), "stop").then(() => "", String);
    });
    expect(mounted.current().error).toContain("停止失败");
    expect(list).toHaveBeenCalledTimes(2);
    await act(async () => {
      const manual = mounted.current().refresh();
      mounted.notify();
      failedRead.resolve({ workspace_id: "backend-uuid", items: [resource()] });
      await Promise.all([manual, failure]);
    });
    expect(list).toHaveBeenCalledTimes(3);
    expect(mounted.current().error).toBeNull();
    expect(mounted.current().isResourceBusy(resource())).toBe(true);
    await act(async () => { write.resolve(resource(2)); await writing; });
  });

  test("排队的手动刷新保留点击后发生的错误，失败行等到该批补读结清才解锁", async () => {
    const other = resource(1, "term_other");
    const snapshot = { workspace_id: "backend-uuid", items: [resource(), other] };
    const first = deferred<typeof snapshot>();
    const followup = deferred<typeof snapshot>();
    const list = stubList().mockResolvedValueOnce(snapshot).mockReturnValueOnce(first.promise).mockReturnValueOnce(followup.promise);
    const control = spyOn(api, "controlWorkspaceResource").mockRejectedValueOnce(new Error("停止受阻"))
      .mockResolvedValueOnce({ ...other, status: "deleted" });
    restores.push(() => control.mockRestore());
    const mounted = await mount();
    let manual!: Promise<void>;
    let failure!: Promise<string>;
    await act(async () => {
      mounted.notify();
      manual = mounted.current().refresh();
      failure = mounted.current().runResourceAction(resource(), "stop").then(() => "", String);
    });
    expect(mounted.current().error).toContain("停止受阻");
    await act(async () => { first.resolve(snapshot); });
    expect(list).toHaveBeenCalledTimes(3);
    expect(mounted.current().isResourceBusy(resource())).toBe(true);
    await expect(mounted.current().runResourceAction(resource(), "stop")).rejects.toThrow("尚未完成");
    await act(async () => { await mounted.current().runResourceAction(other, "delete"); });
    await act(async () => {
      followup.resolve(snapshot);
      expect(await failure).toContain("停止受阻");
      await manual;
    });
    expect(list).toHaveBeenCalledTimes(3);
    expect(mounted.current().items).toEqual([resource()]);
    expect(mounted.current().error).toContain("停止受阻");
    expect(mounted.current().isResourceBusy(resource())).toBe(false);
  });

  test.each([true, false])("切换终端显示范围会结清回读并释放原行（已排队：%s）", async (queued) => {
    const kept = { ...resource(), retention_scope: "workspace" as const };
    const snapshot = { workspace_id: "backend-uuid", items: [kept] };
    const first = deferred<typeof snapshot>();
    const list = stubList().mockResolvedValue(snapshot).mockResolvedValueOnce(snapshot).mockReturnValueOnce(first.promise);
    const control = spyOn(api, "controlWorkspaceResource").mockRejectedValueOnce(new Error("停止失败"));
    restores.push(() => control.mockRestore());
    const mounted = await mount("terminal", runResourceAction, "workspace");
    let failure!: Promise<string>;
    if (queued) act(() => mounted.notify());
    await act(async () => { failure = mounted.current().runResourceAction(kept, "stop").then(() => "", String); });
    expect(mounted.current().isResourceBusy(kept)).toBe(true);
    await mounted.showAll();
    expect(await failure).toContain("停止失败");
    expect(mounted.current().isResourceBusy(kept)).toBe(false);
    expect(list.mock.calls[1]?.[3]?.aborted).toBe(true);
    await act(async () => { first.resolve(snapshot); });
    expect(list).toHaveBeenCalledTimes(3);
  });
});
