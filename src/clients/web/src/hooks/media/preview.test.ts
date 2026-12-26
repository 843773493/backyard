import { expect, test } from "bun:test";
import { observeConnectionDirectory } from "../../api/gateway/connectionDirectory";
import { invalidateGatewayToken } from "../../api/http";
import { workspaceRequestKey } from "../../api/workspaceIdentity";
import { loadThumbnail, previewLifetime } from "./preview";

const workspace = (id: string) => workspaceRequestKey({ gateway_id: "target", workspace_id: "w", gateway_connection_id: id });
function directory(port: number) {
  const stop = new AbortController();
  const mirror = observeConnectionDirectory(port, () => {}, stop.signal);
  let sequence = 0;
  const publish = (status: string) => mirror.publish({ instance_id: "entry", sequence: ++sequence, revision: 1,
    local_gateway_id: "local", items: ["A", "B"].map(id => ({
      gateway_id: "target", gateway_connection_id: id, status: id === "A" ? status : "connected",
      name: id, connection_kind: "remote_gateway", generation: 1, attempt: 0, actions: [],
    })),
  });
  publish("connected");
  return { publish, interrupt: mirror.interrupt, close: () => stop.abort() };
}

test("同一页四个在途名额，待处理取消不发送，取消后的慢读取结清才放行", async () => {
  const port = 49308, owner = directory(port);
  const controllers = Array.from({ length: 11 }, () => new AbortController());
  let active = 0, peak = 0;
  const releases: (() => void)[] = [];
  const sent: number[] = [];
  const read = (file: number, index: number) => loadThumbnail(port, workspace("A"), "s", String(file),
    controllers[index].signal, async () => {
      sent.push(file);
      peak = Math.max(peak, ++active);
      await new Promise<void>(resolve => releases.push(resolve));
      active--;
      return new Blob(["ok"]);
    }).catch(error => error);
  try {
    const work = Array.from({ length: 9 }, (_, i) => read(i, i));
    work.push(read(0, 9));
    controllers[8].abort();
    controllers[0].abort();
    controllers[1].abort();
    work.push(read(1, 10));
    expect(sent).toEqual([0, 1, 2, 3]);
    while (releases.length) { releases.shift()!(); await Promise.resolve(); await Promise.resolve(); }
    const results = await Promise.all(work);
    expect(sent).toEqual([0, 1, 2, 3, 4, 5, 6, 7, 1]);
    expect(peak).toBe(4);
    expect(results[9]).toBeInstanceOf(Blob);
    expect(results[10]).toBeInstanceOf(Blob);
    expect(results[1]).toBeInstanceOf(DOMException);
  } finally { owner.close(); }
});

test("按字节和条数逐出，超大项只交付，正常刷新保留，断线不复用", async () => {
  const port = 49309, owner = directory(port);
  const view = previewLifetime(port, workspace("A"), () => {});
  let reads = 0;
  const read = (file: string, size = 1) => loadThumbnail(port, workspace("A"), "s", file, view.signal,
    async () => { reads++; return new Blob([new Uint8Array(size)]); });
  try {
    const first = await read("a");
    invalidateGatewayToken(port, "refresh");
    expect(await read("a")).toBe(first);
    for (let i = 0; i < 96; i++) await read(String(i));
    expect(await read("a")).not.toBe(first);
    const full = await read("full", 4 * 1024 * 1024);
    const large = await read("big", 4 * 1024 * 1024 + 1);
    expect(await read("big", 4 * 1024 * 1024 + 1)).not.toBe(large);
    expect(await read("full")).toBe(full);
    expect(reads).toBe(101);
    owner.interrupt();
    expect(await read("full")).not.toBe(full);
  } finally { view.close(); owner.close(); }
});

test("同端口撤销 A 只释放 A 的两个展示者，迟到正文不能再创建 URL", async () => {
  const port = 49310, owner = directory(port);
  const denied: string[] = [];
  const views = ["A", "A", "B"].map(id => previewLifetime(port, workspace(id), () => denied.push(id)));
  try {
    const blob = new Blob(["visible"]);
    const urls = views.map(view => view.display(blob));
    expect(new Set(urls).size).toBe(3);
    views[0].close();
    owner.publish("blocked");
    expect(denied).toEqual(["A"]);
    expect(() => views[1].display(blob)).toThrow();
    expect(views[2].signal.aborted).toBe(false);
    invalidateGatewayToken(port);
    expect(denied).toEqual(["A", "B"]);
  } finally { views.forEach(view => view.close()); owner.close(); }
});

test("同键预览最后退出才取消，迟到失败不清理重开结果", async () => {
  const port = 49311, owner = directory(port);
  const open = () => previewLifetime(port, workspace("A"), () => {});
  const first = open(), second = open();
  const blocked = Promise.withResolvers<Blob>();
  let oldSignal: AbortSignal | undefined;
  let requests = 0;
  const read = (view: ReturnType<typeof open>) => loadThumbnail(port, workspace("A"), "s", "photo",
    view.signal, signal => {
      if (++requests > 1) return Promise.resolve(new Blob(["new"]));
      oldSignal = signal;
      return blocked.promise;
    });
  const original = Promise.allSettled([read(first), read(second)]);
  const reopened = open();
  try {
    first.close();
    expect(oldSignal?.aborted).toBe(false);
    second.close();
    expect(oldSignal?.aborted).toBe(true);
    const current = await read(reopened);
    blocked.reject(new Error("旧缩略图读取失败"));
    expect((await original).map(item => item.status)).toEqual(["rejected", "rejected"]);
    expect(await read(reopened)).toBe(current);
    expect(requests).toBe(2);
  } finally { first.close(); second.close(); reopened.close(); owner.close(); }
});
