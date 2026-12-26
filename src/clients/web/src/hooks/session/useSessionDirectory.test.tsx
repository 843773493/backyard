import { afterEach, expect, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as sessions from "../../api/session/sessions";
import * as teams from "../../api/session/teams";
import { useSessionTeams } from "./useSessionTeams";
import { HttpRequestError, invalidateGatewayToken } from "../../api/http";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type { ChildThreadList, ChildThreadSummary } from "../../types/backend";
import { createDeferredResult } from "../../tests/fixtures/session/asyncControl";
import { useChildThreadLoader } from "./useChildThreadLoader";

const source = { port: 48510, sessionId: "session", workspaceId: gatewayWorkspaceKey({ gatewayId: "gateway", workspaceId: "workspace" }) };
function row(thread_id: string, micros = "000001"): ChildThreadSummary {
  return { thread_id, activity: { thread_id, status: "idle", paused: false }, archive_operation: undefined,
    created_at: "2026-01-01T00:00:00Z", sort_at: `2026-01-01T00:00:00.${micros}Z` };
}
function list(revision: number, items: ChildThreadSummary[], generation = "a"): ChildThreadList {
  return { revision, items, total: items.length, generation, parent_session_id: source.sessionId, removed_thread_ids: [] };
}

let view: ReactTestRenderer;
const snapshots = new Map<string, ReturnType<typeof useChildThreadLoader>>();
function Panel({ id, report, sessionId = source.sessionId }: { id: string; report?: string; sessionId?: string }) {
  snapshots.set(id, useChildThreadLoader({ ...source, sessionId }, true, report));
  return null;
}

function setup() {
  let emit!: (value: sessions.DirectoryChange) => void;
  let disconnect!: (error: unknown) => void;
  const observe = spyOn(sessions, "observeSessionControl").mockImplementation((_, __, ___, signal, callback, ____, offline) => {
    emit = callback;
    disconnect = offline;
    return new Promise<void>(resolve => signal.addEventListener("abort", () => resolve(), { once: true }));
  });
  const read = spyOn(sessions, "listChildThreads");
  cleanup = () => { observe.mockRestore(); read.mockRestore(); };
  return { observe, read, disconnect: () => disconnect(new Error("断线")),
    change: (revision: number, resource_ids: string[] | null = null, generation = "a", previous_revision = resource_ids ? revision - 1 : null) =>
      emit({ generation, revision, previous_revision, resource_ids }) };
}

let cleanup: () => void;
afterEach(() => {
  act(() => view.unmount());
  invalidateGatewayToken(source.port);
  snapshots.clear();
  cleanup();
});

test("双视图先订阅再取一次快照，读取中提交、重复事件、微秒排序、移除和离线换代收敛", async () => {
  const { observe, read, change, disconnect } = setup();
  const first = createDeferredResult<ChildThreadList>();
  read.mockReturnValueOnce(first.promise).mockResolvedValueOnce(list(2, [row("a", "000002")]));
  act(() => { view = create(<><Panel id="left" /><Panel id="right" /></>); });
  expect(observe).toHaveBeenCalledTimes(1);
  expect(read).not.toHaveBeenCalled();
  act(() => { change(1); change(2, ["a"]); change(2, ["a"]); });
  expect(read).toHaveBeenCalledTimes(1);
  await act(async () => first.release(list(1, [row("z"), row("a")])));
  expect(read.mock.calls.map(call => call[5])).toEqual([undefined, ["a"]]);
  const current = () => snapshots.get("left")!;
  expect(current().threads.map(item => item.thread_id)).toEqual(["a", "z"]);
  expect(current().threads).toBe(snapshots.get("right")!.threads);
  act(() => view.update(<><Panel id="left" /></>));
  expect(observe.mock.calls[0][3].aborted).toBe(false);
  read.mockResolvedValueOnce({ ...list(3, []), removed_thread_ids: ["a"] });
  await act(async () => change(3, ["a"]));
  expect(current().threads.map(item => item.thread_id)).toEqual(["z"]);
  act(disconnect);
  expect(current().loading).toBe(true);
  expect(current().threads).toHaveLength(1);
  await act(async () => change(3));
  expect(current().loading).toBe(false);
  expect(read).toHaveBeenCalledTimes(3);
  read.mockResolvedValueOnce(list(4, [row("b")]));
  await act(async () => change(4, Array.from({ length: 129 }, (_, i) => String(i))));
  expect(read.mock.calls[3][5]).toBeUndefined();
  read.mockResolvedValueOnce(list(1, [row("c")], "b"));
  await act(async () => change(1, null, "b"));
  expect(current().threads.map(item => item.thread_id)).toEqual(["c"]);
  act(() => view.update(<></>));
  expect(observe.mock.calls[0][3].aborted).toBe(true);
  act(() => view.update(<Panel id="left" />));
  expect(current().threads.map(item => item.thread_id)).toEqual(["c"]);
  expect(current().loading).toBe(true);
  await act(async () => change(1, null, "b"));
  expect(current().loading).toBe(false);
  expect(read).toHaveBeenCalledTimes(5);
});

test("精确补行按 UTC 整秒、微秒和同刻 Thread ID 双降序排列", async () => {
  const { read, change } = setup();
  read.mockResolvedValueOnce(list(1, [
    row("c", "987000"), { ...row("z"), sort_at: "2026-01-01T00:00:00Z" },
  ])).mockResolvedValueOnce(list(2, [
    row("a", "987001"), { ...row("d"), sort_at: "2026-01-01T00:00:00.987+00:00" },
    row("x", "000001"), { ...row("w"), sort_at: "2026-01-01T00:00:01Z" },
  ]));
  act(() => { view = create(<Panel id="one" />); });
  await act(async () => change(1));
  await act(async () => change(2, ["a", "d", "x", "w"]));
  expect(snapshots.get("one")?.threads.map(item => item.thread_id)).toEqual(["w", "a", "d", "c", "x", "z"]);
});

test("分屏共用可操作首屏，续读期间首屏更新按最早水位补读，热刷新保留原选择所在页", async () => {
  const { read, change } = setup();
  const tail = createDeferredResult<ChildThreadList>();
  const first = { ...list(1, [row("z")]), total: 2, next_cursor: "next" };
  read.mockResolvedValueOnce(first).mockReturnValueOnce(tail.promise)
    .mockResolvedValueOnce(list(2, [{ ...row("z"), title: "改名" }]));
  act(() => { view = create(<><Panel id="left" /><Panel id="right" /></>); });
  await act(async () => change(1));
  const current = () => snapshots.get("left")!;
  expect(current().threads).toBe(snapshots.get("right")!.threads);
  expect(current().threads).toEqual(first.items);
  expect(current().loaded).toBe(false);
  expect(current().loading).toBe(true);
  act(() => change(2, ["z"]));
  const last = { ...list(2, [row("a")]), total: 2 };
  await act(async () => tail.release(last));
  expect(read.mock.calls.map(call => [call[5], call[6]])).toEqual([
    [undefined, undefined], [undefined, "next"], [["z"], undefined],
  ]);
  expect(current().threads.map(row => row.title ?? row.thread_id)).toEqual(["改名", "a"]);
  expect(current().loaded).toBe(true);
  const refresh = createDeferredResult<ChildThreadList>();
  read.mockResolvedValueOnce({ ...first, revision: 2 }).mockReturnValueOnce(refresh.promise);
  await act(async () => current().refresh());
  expect(current().threads[1]?.thread_id).toBe("a");
  await act(async () => refresh.release(last));
  expect(current().loading).toBe(false);
});

test("续点过期重新核实各页，取消的部分目录不能用于同版跳过", async () => {
  const { read, change } = setup();
  const first = { ...list(1, [row("z")]), total: 2, next_cursor: "old" };
  const late = createDeferredResult<ChildThreadList>();
  read.mockResolvedValueOnce(first).mockReturnValueOnce(late.promise)
    .mockResolvedValueOnce(first)
    .mockRejectedValueOnce(new HttpRequestError(409, "Conflict", "stale_thread_directory_cursor: changed", "/child-threads", null))
    .mockResolvedValueOnce({ ...list(2, [row("new")]), total: 2, next_cursor: "new" })
    .mockResolvedValueOnce({ ...list(2, [row("a")]), total: 2 });
  act(() => { view = create(<Panel id="one" />); });
  await act(async () => change(1));
  act(() => view.update(<></>));
  expect(read.mock.calls[1][4]?.aborted).toBe(true);
  act(() => view.update(<Panel id="one" />));
  await act(async () => change(1));
  await act(async () => late.release({ ...list(1, [row("late")]), total: 2 }));
  expect(read.mock.calls.map(call => call[6])).toEqual([undefined, "old", undefined, "old", undefined, "new"]);
  expect(snapshots.get("one")?.threads.map(row => row.thread_id)).toEqual(["new", "a"]);
});

test("报告 404 只清理报告，撤权清理所有范围且禁止旧在途响应复活", async () => {
  const { read, observe, change } = setup();
  const late = createDeferredResult<ChildThreadList>();
  read.mockResolvedValueOnce(list(1, [row("a")]))
    .mockRejectedValueOnce(new HttpRequestError(404, "Not Found", "报告已删除", "/child-threads", null))
    .mockReturnValueOnce(late.promise)
    .mockRejectedValueOnce(new HttpRequestError(403, "Forbidden", "会话撤权", "/child-threads", null));
  act(() => { view = create(<><Panel id="all" /><Panel id="report" report="a" /></>); });
  await act(async () => change(1));
  expect(observe).toHaveBeenCalledTimes(1);
  expect(snapshots.get("report")?.error).toContain("报告已删除");
  expect(snapshots.get("all")?.threads).toHaveLength(1);
  await act(async () => change(2, ["a"]));
  expect(read.mock.calls[2][4]?.aborted).toBe(true);
  await act(async () => late.release(list(2, [row("late")])));
  for (const state of snapshots.values()) {
    expect(state.threads).toHaveLength(0);
    expect(state.error).toContain("会话撤权");
  }
});

test("闲置目录按最近访问保留 32 份及至多 2048 行，超大快照关闭即释放", async () => {
  const { read, change, observe } = setup();
  const page = async (id: number, n: number) => {
    read.mockResolvedValueOnce(list(1, Array.from({ length: n }, (_, i) => row(String(i)))));
    act(() => view.update(<Panel id="one" sessionId={String(id)} />));
    await act(async () => change(1));
    expect(snapshots.get("one")?.threads).toHaveLength(n);
    act(() => view.update(<></>));
  };
  const cached = (id: number) => {
    act(() => view.update(<Panel id="one" sessionId={String(id)} />));
    const size = snapshots.get("one")?.threads.length;
    act(() => view.update(<></>));
    return size;
  };
  act(() => { view = create(<></>); });
  for (let id = 0; id < 33; id++) await page(id, 1);
  expect(cached(0)).toBe(0);
  expect(cached(1)).toBe(1);
  await page(34, 2048);
  expect(cached(1)).toBe(0);
  expect(cached(34)).toBe(2048);
  await page(35, 2049);
  expect(cached(35)).toBe(0);
  expect(cached(34)).toBe(2048);
  expect(observe.mock.calls.every(call => call[3].aborted)).toBe(true);
  expect(read).toHaveBeenCalledTimes(35);
});

test("团队成员跨页读取只确认共同水位，成员集合换代丢弃迟到结果", async () => {
  const { read, change, observe } = setup();
  const members = Array.from({ length: 129 }, (_, i) => String(i));
  const first = createDeferredResult<ChildThreadList>();
  const stale = createDeferredResult<ChildThreadList>();
  read.mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(list(2, [row("128")]))
    .mockResolvedValueOnce(list(2, [{ ...row("0"), title: "第 1 页的新名称" }]))
    .mockReturnValueOnce(stale.promise)
    .mockResolvedValueOnce(list(3, [row("new")]));
  function Team({ ids }: { ids: string[] }) {
    snapshots.set("team", useChildThreadLoader(source, true, undefined, ids));
    return null;
  }
  act(() => { view = create(<Team ids={members} />); });
  act(() => { change(1); change(2, ["0"]); });
  await act(async () => first.release(list(1, members.slice(0, 128).map(id => row(id)))));
  expect(read.mock.calls.map(call => call[5]?.length)).toEqual([128, 1, 1]);
  expect(snapshots.get("team")?.threads.find(item => item.thread_id === "0")?.title).toBe("第 1 页的新名称");
  act(() => change(3, ["1"]));
  act(() => view.update(<Team ids={["new"]} />));
  expect(read.mock.calls[3][4]?.aborted).toBe(true);
  await act(async () => { change(3); stale.release(list(3, [row("1")])); });
  expect(snapshots.get("team")?.threads.map(item => item.thread_id)).toEqual(["new"]);
  expect(observe).toHaveBeenCalledTimes(2);
});

test("团队与普通目录共享相同行补读，离开团队不取消普通目录也不把成员资格写入普通目录", async () => {
  const { read, observe, change } = setup();
  const patch = createDeferredResult<ChildThreadList>();
  read.mockResolvedValueOnce(list(1, [row("a"), row("b")]))
    .mockResolvedValueOnce(list(1, [row("a")]))
    .mockReturnValueOnce(patch.promise);
  function Members() {
    snapshots.set("members", useChildThreadLoader(source, true, undefined, ["a"]));
    return null;
  }
  act(() => { view = create(<><Panel id="all" /><Members /></>); });
  await act(async () => change(1));
  expect(snapshots.get("all")?.threads).toHaveLength(2);
  expect(snapshots.get("members")?.threads).toHaveLength(1);
  expect(observe).toHaveBeenCalledTimes(1);
  act(() => change(2, ["a"]));
  expect(read).toHaveBeenCalledTimes(3);
  expect(read.mock.calls[2][5]).toEqual(["a"]);
  act(() => view.update(<><Panel id="all" /></>));
  expect(read.mock.calls[2][4]?.aborted).toBe(false);
  const updated = { ...row("a"), activity: { thread_id: "a", status: "running", paused: true, job_id: "B" },
    report_turn_id: "turn-A", report_status: "completed" } as const;
  await act(async () => patch.release(list(2, [updated])));
  expect(snapshots.get("all")?.threads.find(item => item.thread_id === "a")).toEqual(updated);
  expect(observe.mock.calls[0][3].aborted).toBe(false);
});

test("团队停用时撤销成员关联，已打开的普通目录继续观察", async () => {
  const { read, observe } = setup();
  const team = spyOn(teams, "listSessionTeams").mockResolvedValueOnce({
    generation: "t", revision: 1, session_id: source.sessionId, threads: [], items: [{
      session_id: source.sessionId, team_id: "team", name: "team", coordinator_thread_id: "a", version: 1,
      members: [{ thread_id: "a", role: "coordinator", work_mode: "write" }], tasks: [],
      running_count: 0, paused_count: 0, queued_count: 0,
    }],
  }).mockRejectedValueOnce(new HttpRequestError(404, "Not Found", "团队已停用", "/teams", null));
  read.mockResolvedValueOnce(list(1, [row("a")])).mockResolvedValueOnce(list(1, [row("a")]))
    .mockResolvedValueOnce(list(2, [{ ...row("a"), title: "新名称" }]));
  let board!: ReturnType<typeof useSessionTeams>;
  function Board() {
    board = useSessionTeams(source, true, true);
    return null;
  }
  try {
    act(() => { view = create(<><Panel id="all" /><Board /></>); });
    const emit = (topic: "teams" | "child_threads", revision: number) =>
      observe.mock.calls.find(call => call[5] === topic)![4]({ generation: topic === "teams" ? "t" : "a",
        revision, previous_revision: revision === 1 ? null : 1, resource_ids: revision === 1 ? null : ["a"] });
    await act(async () => { emit("child_threads", 1); emit("teams", 1); });
    expect(board.activities.get("a")?.status).toBe("idle");
    expect(observe).toHaveBeenCalledTimes(2);
    await act(async () => emit("teams", 2));
    expect(board.data).toBeUndefined();
    expect(board.error).toContain("团队已停用");
    expect(board.activities.size).toBe(0);
    await act(async () => emit("child_threads", 2));
    expect(snapshots.get("all")?.threads[0]?.title).toBe("新名称");
    expect(read).toHaveBeenCalledTimes(3);
  } finally { team.mockRestore(); }
});
