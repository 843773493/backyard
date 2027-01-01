import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import type { WorkspaceFileOperationReceipt } from "../../../types/backend";
import { WorkspaceFileIntentRejectedError } from "../../../state/workspaceFiles/dispatcher";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { topLevelFiles, useFileBatch } from "./useFileBatch";

const workspaceId = "00000000-0000-4000-8000-000000000001";
const workspace = gatewayWorkspaceKey({ gatewayId: "gateway_00000000000040008000000000000001", workspaceId });
const root = "backyard://workspace/" + workspaceId + "/resources/files/root";
const sources = ["a", "b", "c"].map(label => ({ label, uri: root + "/" + label, kind: "file" }));
const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalFetch = globalThis.fetch;
let renderer: ReactTestRenderer;
let batch: ReturnType<typeof useFileBatch>;

function mount(run: (label: string) => Promise<void>) {
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    location: { origin: "http://127.0.0.1:8011", port: "8011" }, setTimeout, clearTimeout,
  } });
  globalThis.fetch = (async (url, options) => {
    if (String(url).endsWith("/auth/local-credential")) return Response.json({ data: { token: "token" } });
    expect(String(url)).toEndWith("/files/placements/preview");
    const { items } = JSON.parse(String(options?.body)) as {items: {source_path: string}[]};
    return Response.json({ code: 0, message: "ok", request_id: "preview", data: {
      items: items.map(({ source_path }) => ({ source_path, source_version: "v1" })),
    } });
  }) as typeof fetch;
  function Host() {
    batch = useFileBatch(8011, workspace, async (_, command, __, accepted, saved) => {
      if (command.kind !== "copy") throw new Error("意外的文件操作");
      const id = "op-" + command.name;
      saved?.(id);
      accepted?.();
      await run(command.name);
      return { operation_id: id, client_sequence: 1, queue_seq: 1, kind: command.kind, state: "committed",
        receipt_revision: 3, effect: "complete", items: [], directories: [], snapshots: [] } satisfies WorkspaceFileOperationReceipt;
    }, message => { throw new Error(message); });
    return batch.feedback;
  }
  act(() => { renderer = create(<Host />); });
}
const button = (name: string) => renderer.root.findAllByType("button").find(row => row.children.includes(name));
const copy = () => batch.place(sources, "copy", root + "/target");
afterEach(() => {
  act(() => renderer.unmount());
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindow);
});

test("只重试明确失败项，父目录已选时不重复提交子项", async () => {
  const calls: string[] = [];
  mount(async label => {
    calls.push(label);
    if (calls.length === 2) throw new WorkspaceFileIntentRejectedError("未受理", "无记录");
  });
  expect(topLevelFiles([...sources, { ...sources[0], uri: root + "/a/child" }])).toEqual(sources);
  await act(copy);
  expect(calls).toEqual(["a", "b", "c"]);
  await act(async () => { button("仅重试失败项")!.props.onClick(); });
  expect(calls).toEqual(["a", "b", "c", "b"]);
  expect(JSON.stringify(renderer.toJSON())).toContain("3/3");
  expect(button("仅重试失败项")).toBeUndefined();
});

for (const state of ["未知", "停止", "卸载"]) test(state + "时已提交项不重做，后续项不提交", async () => {
  const calls: string[] = [];
  const release = Promise.withResolvers<void>();
  const started = Promise.withResolvers<void>();
  mount(async label => {
    calls.push(label);
    if (label === "b") {
      started.resolve();
      await release.promise;
      if (state === "未知") throw new Error("回执中断");
    }
  });
  let pending: Promise<void>;
  await act(async () => { pending = copy(); await started.promise; });
  expect(JSON.stringify(renderer.toJSON())).toContain("op-b");
  await act(async () => {
    if (state === "卸载") renderer.unmount();
    if (state === "停止") button("停止后续操作")!.props.onClick();
    release.resolve();
    await pending;
  });
  expect(calls).toEqual(["a", "b"]);
  if (state === "卸载") {
    await expect(copy()).rejects.toThrow("重新选择");
  } else {
    expect(button("仅重试失败项")).toBeUndefined();
    expect(JSON.stringify(renderer.toJSON())).toContain("未执行");
  }
});
