import assert from "node:assert/strict";
import test from "node:test";
import { IsolatedPtyProcess } from "../../src/terminal/server/processes/isolatedPtyProcess.js";

test("重叠关闭只向原生句柄派发一次，确认回执可供业务写盘重试复用", async () => {
  const terminal = new IsolatedPtyProcess();
  const actualExit = Promise.withResolvers();
  const calls = [];
  terminal.process = { terminate: () => calls.push("stop"), kill: () => calls.push("kill") };
  terminal.exited = actualExit.promise;
  const first = terminal.shutdown();
  const second = terminal.shutdown();
  assert.deepEqual(calls, ["stop"]);
  actualExit.resolve({ cleanupResult: "terminated" });
  assert.deepEqual(await Promise.all([first, second, terminal.shutdown()]), Array(3).fill("terminated"));
  assert.deepEqual(calls, ["stop"]);
});

test("强杀后等待实际回执，失败保留原原因并允许原句柄重试", async (t) => {
  const terminal = new IsolatedPtyProcess();
  const actualExit = Promise.withResolvers();
  const calls = [];
  const failure = new Error("原生退出未确认");
  terminal.process = { terminate: () => calls.push("stop"), kill: () => calls.push("kill") };
  const waits = [null, actualExit.promise, { cleanupResult: "terminated" }];
  t.mock.method(terminal, "waitForExit", async () => await waits.shift());
  const stopping = assert.rejects(terminal.shutdown(), error => error === failure);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["stop", "kill"]);
  actualExit.resolve({ cleanupResult: "cleanup_failed", error: failure });
  await stopping;
  assert.equal(await terminal.shutdown(), "terminated");
  assert.deepEqual(calls, ["stop", "kill", "stop"]);
});
