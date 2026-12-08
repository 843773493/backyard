import { expect, test } from "bun:test";
import { BrowserOperationQueue } from "../../../src/browser/server/operations/browserOperationQueue.js";

test.each([false, true])("排空等待期间启动的原执行仍由同一队列核实：reject=%s", async (reject) => {
  const queue = new BrowserOperationQueue({ browserSession: {} });
  let begin;
  let release;
  let child;
  const started = new Promise((resolve) => { begin = resolve; });
  const pending = new Promise((resolve) => { release = resolve; });
  const parent = queue.track((async () => {
    await started;
    // 外层请求先结束，内部原执行仍在等待；两者共享现有执行集合。
    child = queue.track(pending.then(() => { if (reject) throw new Error("原执行迟到失败"); }));
    child.catch(() => undefined);
  })());
  try {
    const draining = queue.drain(20);
    begin();
    await parent;
    expect(await draining).toBe(false);
    expect(queue.acceptedOperationExecutions.size).toBe(1);
    release();
    await Promise.allSettled([child]);
    expect(await queue.drain(0)).toBe(true);
  } finally {
    begin();
    release();
    await parent;
    await Promise.allSettled([child]);
  }
});

test("派发后的进程中断不会让重启后的活动复用已落盘身份", async () => {
  let stored;
  const changes = [];
  const createQueue = (record) => new BrowserOperationQueue({
    browserSession: {
      id: "browser-persistent",
      persistent: true,
      transportOwnerRevision: 1,
      record,
      prepareForOperation() {}, beginOperation() {}, endOperation() {},
      manager: {
        persist() { stored = structuredClone(record); },
        notifyWorkspaceChange() { changes.push(stored.recent_activity.at(-1).status); },
      },
    },
    operationRevision: record.operation_revision,
  });
  const options = { actor: "user:http", action: "read", visible: false, transportOwnerRevision: 1,
    activity: { action: "read", source: { kind: "user" } } };
  const admitted = Promise.withResolvers(), release = Promise.withResolvers();
  const original = createQueue({ recent_activity: [] }).enqueue(options, async () => {
    admitted.resolve();
    await release.promise;
  });
  try {
    await admitted.promise;
    expect(changes).toEqual(["running"]);
    const restored = stored;
    const old = restored.recent_activity[0];
    old.status = "unknown"; // BrowserSession 启动时对上一个进程的未完成记录结算。
    await createQueue(restored).enqueue(options, async () => ({}));
    expect(stored.recent_activity.map(row => row.status)).toEqual(["unknown", "completed"]);
    expect(new Set(stored.recent_activity.map(row => row.operation_id)).size).toBe(2);
  } finally {
    release.resolve();
    await original;
  }
});
