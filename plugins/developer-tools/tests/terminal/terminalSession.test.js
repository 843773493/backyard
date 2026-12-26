import { testWorkspace } from "../paths.mjs";
import { resolveTerminalCwd } from "../../src/terminal/server/processes/terminalEnvironment.js";
import { inspect } from "node:util";
import assert from "node:assert/strict";
import test, { after } from "node:test";
import path from "node:path";
import { cpSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { randomUUID } from "node:crypto";

import { TerminalSession, validateTerminalRecord } from "../../src/terminal/server/terminalSession.js";
import { IsolatedPtyProcess } from "../../src/terminal/server/processes/isolatedPtyProcess.js";
import { readProcessStat } from "@backyard/plugin-sdk/process-lifecycle";

const workspaceRunRoot = testWorkspace(import.meta.url);
// 文件级清理兜住准备失败；用例结束优先释放本次创建的独占工作区。
after(() => rmSync(workspaceRunRoot, { recursive: true, force: true }));

function createTerminalSessionTestWorkspace(t) {
  const workspaceRoot = path.join(workspaceRunRoot, randomUUID());
  t.after(() => rmSync(workspaceRoot, { recursive: true, force: true }));
  cpSync(path.join(import.meta.dirname, "../fixtures/terminal_cwd_workspace"), workspaceRoot, { recursive: true });
  return workspaceRoot;
}

function completedSession(t, overrides = {}) {
  const workspaceRoot = createTerminalSessionTestWorkspace(t);
  const manager = {
    workspaceId: "00000000-0000-4000-8000-000000000001",
    workspaceRoot,
    async persist() {},
  };
  return new TerminalSession({
    manager,
    record: {
      terminal_id: "term_completed",
      workspace_id: manager.workspaceId,
      transport_owner_revision: 1,
      reconciliation_status: "verified",
      cwd_relative: ".",
      status: "running",
      last_command: "sleep 1",
      last_command_status: "completed",
      last_command_exit_code: 0,
      completion_event_id: "terminal_completed:term_completed:1",
      command_start_sequence: 0,
      ...overrides,
    },
  });
}

test("PTY 启动失败只公开终端身份，保留底层 cause 和原生启动诊断", async (t) => {
  const session = completedSession(t, { status: "created" });
  const original = new Error(`spawn ${session.cwd}/private-shell EACCES`);
  const diagnostic = t.mock.method(process.stderr, "write", () => {});
  t.mock.method(IsolatedPtyProcess.prototype, "start", async () => { throw original; });
  try {
    await assert.rejects(session.lifecycle.start(), (error) => {
      assert.equal(error.message, `终端 PTY 启动失败: terminal_id=${session.id}`);
      assert.equal(error.cause, original);
      return true;
    });
    assert.equal(session.status, "created");
    const [message] = diagnostic.mock.calls[0].arguments;
    assert(message.includes(`[terminal-session] 终端 PTY 启动失败: terminal_id=${session.id}`));
    assert(message.includes(inspect({ cwd: session.cwd, command: session.command })));
    assert(message.includes(inspect(original)));
  } finally {
    await session.dispose();
  }
});

for (const cwdKind of ["relative-missing", "absolute-missing", "file", "nul"]) {
  test(`启动诊断次错不覆盖${cwdKind}工作目录拒绝`, async (t) => {
    const root = createTerminalSessionTestWorkspace(t);
    const file = path.join(root, "not-a-directory.txt");
    writeFileSync(file, "原件不变");
    const cwd = cwdKind === "relative-missing" ? "missing"
      : cwdKind === "absolute-missing" ? path.join(root, "absolute-missing")
        : cwdKind === "file" ? file : "bad\0directory";
    const message = cwdKind === "nul" ? "终端工作目录检查失败" : "终端工作目录不存在或不是目录";
    const diagnosticError = new Error(`日志写入失败: ${root}/private-log`);
    const diagnostic = t.mock.method(process.stderr, "write", () => { throw diagnosticError; });
    await assert.rejects(resolveTerminalCwd(root, cwd), (error) => {
      assert.equal(error.message, message);
      const aggregate = cwdKind === "file" ? error : error.cause;
      assert(aggregate instanceof AggregateError);
      const [original, secondary] = aggregate.errors;
      assert.equal(aggregate.errors.length, 2);
      assert.equal(aggregate.cause, original);
      assert.equal(secondary, diagnosticError);
      if (cwdKind === "file") {
        assert.equal(original.message, message);
        assert.equal(original.cause, undefined, "不得形成自引用cause");
      } else {
        assert.equal(original.code, cwdKind === "nul" ? "ERR_INVALID_ARG_VALUE" : "ENOENT");
        assert(diagnostic.mock.calls[0].arguments[0].includes(inspect(original)));
      }
      assert(diagnostic.mock.calls[0].arguments[0].includes(inspect({ cwd: path.resolve(root, cwd) })));
      return true;
    });
    assert.equal(diagnostic.mock.callCount(), 1);
    t.mock.restoreAll();
    assert.equal(await resolveTerminalCwd(root, "."), root);
  });
}

test("启动诊断次错保留原PTY异常和原生 PTY句柄", async (t) => {
  const session = completedSession(t, { status: "created" });
  const original = new Error(`spawn ${session.cwd}/private-shell EACCES`);
  const diagnosticError = new Error(`日志写入失败: ${session.cwd}/private-log`);
  const diagnostic = t.mock.method(process.stderr, "write", () => { throw diagnosticError; });
  t.mock.method(IsolatedPtyProcess.prototype, "start", async () => { throw original; });
  try {
    await assert.rejects(session.lifecycle.start(), (error) => {
      assert.equal(error.message, `终端 PTY 启动失败: terminal_id=${session.id}`);
      assert(error.cause instanceof AggregateError);
      assert.deepEqual(error.cause.errors, [original, diagnosticError]);
      assert.equal(error.cause.cause, original);
      return true;
    });
    assert(session.lifecycle.ptyProcess instanceof IsolatedPtyProcess);
    assert.equal(session.status, "created");
    assert.equal(session.osPid, null);
    assert.equal(diagnostic.mock.callCount(), 1);
    assert(diagnostic.mock.calls[0].arguments[0].includes(inspect(original)));
  } finally {
    await session.dispose();
  }
});

test("启动诊断次错逐层保留cwd及PTY阶段原因", async (t) => {
  const session = completedSession(t, { status: "created", cwd_relative: "missing" });
  const diagnosticError = new Error(`日志写入失败: ${session.cwd}/private-log`);
  const diagnostic = t.mock.method(process.stderr, "write", () => { throw diagnosticError; });
  const start = t.mock.method(IsolatedPtyProcess.prototype, "start", async () => assert.fail("cwd拒绝不能启动PTY"));
  try {
    await assert.rejects(session.lifecycle.start(), (error) => {
      assert.equal(error.message, `终端 PTY 启动失败: terminal_id=${session.id}`);
      const [cwdError, ptyDiagnostic] = error.cause.errors;
      assert.equal(error.cause.cause, cwdError);
      assert.equal(ptyDiagnostic, diagnosticError);
      assert.equal(cwdError.message, "终端工作目录不存在或不是目录");
      const [original, cwdDiagnostic] = cwdError.cause.errors;
      assert.equal(cwdError.cause.cause, original);
      assert.equal(original.code, "ENOENT");
      assert.equal(cwdDiagnostic, diagnosticError);
      return true;
    });
    assert.equal(start.mock.callCount(), 0);
    assert.equal(diagnostic.mock.callCount(), 2);
    assert.equal(session.status, "created");
  } finally {
    await session.dispose();
  }
});

test("启动诊断次错保留启动清理三错、未知身份和显式重试", async (t) => {
  const session = completedSession(t, { status: "created" });
  const original = new Error("原启动失败");
  const cleanupError = new Error("原生 PTY未确认退出");
  const diagnosticError = new Error(`日志写入失败: ${session.cwd}/private-log`);
  const diagnostic = t.mock.method(process.stderr, "write", () => { throw diagnosticError; });
  const worker = { pid: 42002, async shutdown() { throw cleanupError; } };
  session.lifecycle.ptyProcess = worker;
  const states = [];
  session.manager.persist = async () => { states.push(session.toRecord()); };
  await assert.rejects(session.lifecycle.failStartup(original), (error) => {
    assert.equal(error.message, `终端启动失败且清理未完成: terminal_id=${session.id}`);
    assert(error instanceof AggregateError);
    const [failure, secondary] = error.errors;
    assert.equal(error.cause, failure);
    assert.equal(secondary, diagnosticError);
    assert.deepEqual(failure.errors, [original, cleanupError]);
    assert.equal(failure.cause, original);
    return true;
  });
  assert.equal(session.lifecycle.ptyProcess, worker);
  assert.equal(session.status, "created");
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(session.osPid, 42002);
  assert.equal(states.length, 1);
  assert.equal(original.creationReceipt, undefined);
  assert.equal(diagnostic.mock.callCount(), 1);
  assert(diagnostic.mock.calls[0].arguments[0].includes(inspect(cleanupError)));
  worker.shutdown = async () => {};
  await assert.rejects(session.lifecycle.failStartup(original), (error) => error === original);
  assert.equal(states.length, 3);
  assert.equal(session.lifecycle.ptyProcess, null);
  assert.equal(session.status, "terminated");
  assert.equal(session.reconciliationStatus, "verified");
  assert.deepEqual(original.creationReceipt, {
    resource_id: session.id, workspace_id: session.workspaceId, owner_revision: 1,
    outcome: "failed", resource: session.snapshot(),
  });
});

test("原生退出回执缺失不进入持久状态，仍保留 unknown 与原始诊断", async (t) => {
  const session = completedSession(t);
  const original = new Error(`EIO: ${session.cwd}/private-worker`);
  const diagnostic = t.mock.method(process.stderr, "write", () => {});
  await session.lifecycle.handlePtyExit({ exitCode: null, signal: 0, cleanupResult: "cleanup_failed", error: original });
  assert.equal(session.snapshot().release_reason, "pty_exit_cleanup_failed");
  assert.equal(session.snapshot().status, "exited");
  assert.equal(session.snapshot().reconciliation_status, "unknown");
  assert.equal(JSON.stringify(session.toRecord()).includes(session.cwd), false);
  assert(diagnostic.mock.calls[0].arguments[0].includes(inspect(original)));
});

test("原生 32 位退出码按无符号原值记录并广播", async (t) => {
  const session = completedSession(t);
  const events = [];
  t.mock.method(session, "broadcast", (event) => events.push(event));

  await session.lifecycle.handlePtyExit({
    exitCode: -1073741510, signal: 0, cleanupResult: "terminated",
  });

  assert.equal(session.snapshot().exit_code, 0xC000013A);
  assert.equal(events.at(-1).exitCode, 0xC000013A);
});

test("恢复记录时旧 -1 退出码归一为 null，int32 负数还原为无符号原值", (t) => {
  assert.equal(completedSession(t, { exit_code: -1 }).snapshot().exit_code, null);
  assert.equal(completedSession(t, { exit_code: -1073741510 }).snapshot().exit_code, 0xC000013A);
  assert.equal(completedSession(t, { exit_code: 0xC000013A }).snapshot().exit_code, 0xC000013A);
});

test("启动失败等待真实退出回执、冻结身份及最终落盘", async (t) => {
  const session = completedSession(t, { status: "created" });
  const original = new Error("受控启动失败");
  const shutdown = Promise.withResolvers();
  const pid = 42002;
  session.lifecycle.ptyProcess = { pid, shutdown: () => shutdown.promise };
  const states = [];
  session.manager.persist = async () => { states.push(session.toRecord()); };
  const pending = assert.rejects(session.lifecycle.failStartup(original), error => error === original);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(original.creationReceipt, undefined);
  assert.equal(states.length, 1);
  assert.equal(states[0].reconciliation_status, "unknown");
  assert.equal(states[0].os_pid, pid);
  shutdown.resolve("terminated");
  await pending;
  assert.equal(states.length, 2);
  assert.equal(session.lifecycle.ptyProcess, null);
  assert.equal(session.reconciliationStatus, "verified");
  assert.deepEqual(original.creationReceipt, {
    resource_id: session.id, workspace_id: session.workspaceId, owner_revision: 1,
    outcome: "failed", resource: session.snapshot(),
  });
});

test("未取得原生PID的创建不能经管理停止伪造已终止", async t => {
  const session = completedSession(t, { status: "created", reconciliation_status: "unknown" });
  let shutdowns = 0;
  const worker = { pid: null, async shutdown() { shutdowns += 1; } };
  session.lifecycle.ptyProcess = worker;
  await assert.rejects(session.kill(), /原生创建身份尚未核实/);
  assert.equal(session.lifecycle.ptyProcess, worker);
  assert.equal(session.status, "created");
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(shutdowns, 0);
});

test("正常启动持久化原生 PTY身份，不重新采样进程启动标记", async t => {
  const session = completedSession(t, { status: "created" });
  const identity = { pid: 42002, processGroupId: 42002, processSessionId: 42002, processStartTime: 9123 };
  t.mock.method(IsolatedPtyProcess.prototype, "start", async function () {
    this.process = { pid: identity.pid };
    this.processIdentity = identity;
    return { pid: this.pid };
  });
  t.mock.method(IsolatedPtyProcess.prototype, "shutdown", async () => {});
  await session.lifecycle.start();
  assert.equal(session.status, "running");
  assert.equal(session.osPid, identity.pid);
  assert.equal(session.processGroupId, identity.processGroupId);
  assert.equal(session.processSessionId, identity.processSessionId);
  assert.equal(session.processStartTime, identity.processStartTime);
  await session.dispose();
});

test("停止失败落盘包含收尾期间到达的原生身份，保留原异常", async t => {
  const session = completedSession(t, { status: "created", reconciliation_status: "unknown" });
  const identity = { pid: 42002, processGroupId: 42002, processSessionId: 42002, processStartTime: 9123 };
  const worker = { pid: 42002, processIdentity: undefined };
  session.lifecycle.ptyProcess = worker;
  const original = new Error("原停止失败");
  t.mock.method(session.lifecycle, "_terminateForRelease", async () => {
    worker.processIdentity = identity;
    throw original;
  });
  const saved = [];
  session.manager.persist = async () => { saved.push(session.toRecord()); };
  await assert.rejects(session.kill(), error => error === original);
  assert.equal(saved.length, 1);
  assert.equal(saved[0].os_pid, identity.pid);
  assert.equal(saved[0].process_group_id, identity.processGroupId);
  assert.equal(saved[0].process_session_id, identity.processSessionId);
  assert.equal(saved[0].process_start_time, identity.processStartTime);
  assert.equal(saved[0].status, "created");
  assert.equal(saved[0].reconciliation_status, "unknown");
  assert.equal(session.lifecycle.ptyProcess, worker);
  assert.equal(session.lifecycle.releasePromise, null);
});

test("未实际执行停止时不能把原未知记录签为创建失败回执", async t => {
  const session = completedSession(t, { status: "exited", reconciliation_status: "unknown", os_pid: 42002 });
  const original = new Error("原生 PTY已丢失");
  await assert.rejects(session.lifecycle.failStartup(original), error => error === original);
  assert.equal(session.lifecycle.ptyProcess, null);
  assert.equal(session.status, "exited");
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(original.creationReceipt, undefined);
});

for (const status of ["created", "completed", "exited", "terminated", "deleted"]) {
  test(`无Worker的${status}未知记录仍核验持久身份后尝试管理停止`, async (t) => {
    const session = completedSession(t, {
      status, reconciliation_status: "unknown", os_pid: 42002,
      process_session_id: 42002, process_start_time: 123,
    });
    const original = new Error("原持久身份拒绝，禁止发送任何信号");
    const verify = t.mock.method(session.lifecycle, "stopPersistedProcess", async () => { throw original; });
    const signals = t.mock.method(process, "kill", () => assert.fail("核验失败不得发送信号"));
    const saved = [];
    session.manager.persist = async () => { saved.push(session.toRecord()); };
    await assert.rejects(session.kill(), (error) => error === original);
    assert.equal(verify.mock.callCount(), 1);
    assert.deepEqual(verify.mock.calls[0].arguments, []);
    assert.equal(signals.mock.callCount(), 0);
    assert.equal(session.lifecycle.ptyProcess, null);
    assert.equal(session.status, status);
    assert.equal(session.reconciliationStatus, "unknown");
    assert.equal(session.osPid, 42002);
    assert.equal(session.processSessionId, 42002);
    assert.equal(session.processStartTime, 123);
    assert.equal(session.lifecycle.releasePromise, null);
    assert.equal(saved.length, 1);
    assert.equal(saved[0].reconciliation_status, "unknown");
  });
}

test("无Worker的未知记录拒绝真实PID的过期启动身份，不发送信号", { skip: process.platform !== "linux" }, async (t) => {
  const identity = await readProcessStat(process.pid);
  assert(identity);
  const session = completedSession(t, {
    status: "exited", reconciliation_status: "unknown", os_pid: process.pid,
    process_group_id: identity.processGroupId,
    process_session_id: identity.processSessionId, process_start_time: identity.processStartTime + 1,
  });
  const signals = t.mock.method(process, "kill", () => assert.fail("过期身份不得发送信号"));
  await assert.rejects(session.delete(), /终端持久进程身份无法核实/);
  assert.equal(signals.mock.callCount(), 0);
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(session.status, "exited");
});

for (const field of ["os_pid", "process_session_id", "process_start_time"]) {
  test(`无Worker的未知记录缺少${field}时不能伪报管理停止`, async (t) => {
    const session = completedSession(t, {
      status: "exited", reconciliation_status: "unknown", os_pid: 42002,
      process_session_id: 42002, process_start_time: 123, [field]: null,
    });
    const signals = t.mock.method(process, "kill", () => assert.fail("身份不完整不得发送信号"));
    assert.equal(await session.kill(), false);
    assert.equal(session.status, "exited");
    assert.equal(session.reconciliationStatus, "unknown");
    assert.equal(signals.mock.callCount(), 0);
  });
}

test("启动收尾失败保留原生 PTY句柄、未知记录及两份异常", async (t) => {
  const session = completedSession(t, { status: "created" });
  const original = new Error("原启动失败");
  const cleanup = new Error("Worker未确认退出");
  t.mock.method(process.stderr, "write", () => {});
  const worker = { pid: 42002, async shutdown() { throw cleanup; } };
  session.lifecycle.ptyProcess = worker;
  const states = [];
  session.manager.persist = async () => { states.push(session.toRecord()); };
  await assert.rejects(session.lifecycle.failStartup(original), error => {
    assert(error instanceof AggregateError);
    assert.deepEqual(error.errors, [original, cleanup]);
    assert.equal(error.cause, original);
    return true;
  });
  assert.equal(session.lifecycle.ptyProcess, worker);
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(states.length, 1);
  assert.equal(original.creationReceipt, undefined);
});

for (const failedSave of [1, 2]) {
  test(`启动收尾第${failedSave}次落盘失败不能签回执`, async (t) => {
    const session = completedSession(t, { status: "created" });
    const original = new Error("原启动失败");
    const disk = new Error("结果落盘失败");
    const shutdown = t.mock.fn(async () => "terminated");
    session.lifecycle.ptyProcess = { pid: 42002, shutdown };
    let saves = 0;
    session.manager.persist = async () => { if (++saves === failedSave) throw disk; };
    await assert.rejects(session.lifecycle.failStartup(original), error => {
      assert.deepEqual(error.errors, [original, disk]);
      return true;
    });
    assert.equal(saves, failedSave);
    assert.equal(original.creationReceipt, undefined);
    assert.equal(shutdown.mock.callCount(), 1);
    assert.equal(session.lifecycle.ptyProcess, null);
  });
}

test("退出回执和日志同时失败，发布后再报告两份原因", async (t) => {
  const session = completedSession(t, { last_command_status: "running" });
  const original = new Error(`原退出回执失败: ${session.cwd}/private-pty`);
  const diagnostic = new Error("原诊断写入失败");
  t.mock.method(process.stderr, "write", () => { throw diagnostic; });
  const events = [];
  t.mock.method(session, "broadcast", (event) => events.push(event));
  const entered = Promise.withResolvers(), release = Promise.withResolvers();
  session.manager.persist = async () => { entered.resolve(); await release.promise; };
  const result = assert.rejects(session.lifecycle.handlePtyExit({
    exitCode: null, signal: 0, cleanupResult: "cleanup_failed", error: original,
  }), error => {
    assert.deepEqual(error.errors, [original, diagnostic]);
    assert.equal(error.cause, original);
    return true;
  });
  try {
    await entered.promise;
    assert.equal(session.status, "exited");
    assert.equal(session.reconciliationStatus, "unknown");
    assert.equal(session.lastCommandStatus, "exited");
    assert.equal(events.length, 0);
  } finally {
    release.resolve();
  }
  await result;
  assert.equal(events[0].error, "pty_exit_cleanup_failed");
  assert.equal(JSON.stringify(events).includes(session.cwd), false);
});

test("退出与其结算双错保留原诊断及失败顺序", async (t) => {
  const session = completedSession(t);
  const original = new Error("原退出失败");
  const diagnostic = new Error("原诊断写入失败");
  const persist = new Error("原存储失败");
  t.mock.method(process.stderr, "write", () => { throw diagnostic; });
  session.manager.persist = async () => { throw persist; };
  await assert.rejects(session.lifecycle.handlePtyExit({
    exitCode: null, signal: 0, cleanupResult: "cleanup_failed", error: original,
  }), error => {
    const [primary, secondary] = error.errors;
    assert.deepEqual(primary.errors, [original, diagnostic]);
    assert.equal(secondary, persist);
    assert.equal(error.cause, original);
    return true;
  });
});

test("只有返回给模型的后台 execution 可以 claim completion notification", (t) => {
  const session = completedSession(t);
  const identity = { completionEventId: session.completionEventId, commandStartSequence: session.commandOutputBaselineSequence };

  assert.equal(session.claimCompletionNotification(identity), false);
  session.markModelBackgrounded();
  session.markReconciliationStatus("unknown");
  assert.equal(session.claimCompletionNotification(identity), false);
  assert.equal(session.snapshot().completion_notification_dispatching, false);
  session.markReconciliationStatus("verified");
  assert.equal(session.claimCompletionNotification(identity), true);
  assert.equal(session.claimCompletionNotification(identity), true);
  session.finishCompletionNotification({ ...identity, dispatched: true });
  session.finishCompletionNotification({ ...identity, dispatched: true });
  assert.equal(session.claimCompletionNotification(identity), false);
  assert.equal(session.snapshot().completion_notification_dispatched, true);
});

test("迟到 claim 和 finish 不得修改另一命令 generation", (t) => {
  const session = completedSession(t, { completion_notification_dispatching: true });
  const current = { completionEventId: session.completionEventId, commandStartSequence: session.commandOutputBaselineSequence };
  const before = session.toRecord();

  for (const stale of [
    { ...current, completionEventId: "terminal_completed:term_completed:old" },
    { ...current, commandStartSequence: 2 },
  ]) {
    const conflict = {
        message: /event\/generation 不匹配/,
        statusCode: 409,
        code: "terminal_completion_generation_conflict",
    };
    assert.throws(() => session.claimCompletionNotification(stale), conflict);
    assert.throws(() => session.finishCompletionNotification({ ...stale, dispatched: true }), conflict);
  }
  assert.deepEqual(session.toRecord(), before);
});

test("恢复持久 claim 保留原 completion event 和 generation", (t) => {
  const original = completedSession(t);
  original.markModelBackgrounded("exec-original");
  const session = completedSession(t, {
    ...original.toRecord(),
    completion_notification_dispatching: true,
  });
  const identity = { completionEventId: session.completionEventId, commandStartSequence: session.commandOutputBaselineSequence };
  assert.equal(session.backgroundSourceExecutionId, "exec-original");
  assert.equal(session.snapshot().background_source_execution_id, undefined);
  assert.throws(() => session.markModelBackgrounded("exec-later"), /来源执行与已提交的来源不一致/);
  session.markReconciliationStatus("unknown");
  assert.equal(session.claimCompletionNotification(identity), false);
  assert.equal(session.snapshot().completion_notification_dispatching, true);
  session.markReconciliationStatus("verified");
  assert.equal(session.claimCompletionNotification(identity), true);
  session.finishCompletionNotification({ ...identity, dispatched: true });
  assert.equal(session.snapshot().completion_notification_dispatched, true);
});

test("模型读取完成输出后抑制 terminal completion notification", async (t) => {
  const session = completedSession(t);
  session.markModelBackgrounded();

  const peer = await session.readModelOutput({ observeCompletion: false });
  assert.equal(peer.terminal.completion_observed_by_model, false);
  const identity = { completionEventId: session.completionEventId, commandStartSequence: session.commandOutputBaselineSequence };
  assert.equal(session.claimCompletionNotification(identity), true);
  session.finishCompletionNotification({ ...identity, dispatched: false });
  await session.readModelOutput({ observeCompletion: true });

  assert.equal(session.snapshot().completion_observed_by_model, true);
  assert.equal(session.claimCompletionNotification({ completionEventId: session.completionEventId, commandStartSequence: session.commandOutputBaselineSequence }), false);
});

test("模型跨读取过滤半截 VT 序列；原始快照和重放仍保留输入字节", async (t) => {
  const session = completedSession(t, { last_command_status: "running", completion_event_id: null });
  const chunks = [
    ["开始😀\r\n\x1b", "开始😀\r\n"],
    ["[8;", ""],
    ["1H\x1b]0;隐藏", ""],
    ["标题\x1b", ""],
    ["\\\x1b[32m结束\x1b[0m\t\x07", "结束\t"],
  ];
  let cursor;
  async function next() {
    const result = await session.readModelOutput({ cursor });
    cursor = { sequence: result.sequence, decoderState: result.decoder_state };
    return result;
  }
  for (const [index, [chunk, text]] of chunks.entries()) {
    session.handlePtyOutput(chunk);
    const { output, sequence } = await next();
    assert.equal(output, text);
    assert.equal(sequence, index + 1);
    assert.equal((await next()).output, "");
    assert.equal((await session.readModelOutput({})).output, chunks.slice(0, index + 1).map(pair => pair[1]).join(""));
  }
  const raw = chunks.map(([original]) => original).join("");
  assert.equal(session.toRecord().buffer, raw);
  assert.equal(session.snapshot().buffer, raw);
  assert.equal(session.outputMultiplexer.readAfter(0).output, raw);

  session.handlePtyOutput("\x1b]0;未结束的标题");
  assert.equal((await next()).output, "");
  // 旧读取点已被淘汰：新快照不能沿用旧读取点的 OSC 状态。
  session.handlePtyOutput("x".repeat(512 * 1024) + "新正文");
  const replay = await next();
  assert.equal(replay.replay_mode, "snapshot");
  assert.ok(replay.output.endsWith("新正文"));
  assert.equal(replay.output, session.snapshot().buffer);
});

test("持久记录只承载工作区内相对路径，绝不落盘任何真实绝对路径", (t) => {
  const session = completedSession(t);
  const record = session.toRecord();

  assert.equal(record.cwd_relative, ".");
  assert.equal("cwd" in record, false);
  // 负向断言（6.3）：持久记录序列化结果不得出现工作区绝对路径。
  assert.equal(JSON.stringify(record).includes(process.cwd()), false);
});

test("restore 用工作区根 + 相对路径在调用栈内重推导 PTY cwd", async (t) => {
  const workspaceRoot = createTerminalSessionTestWorkspace(t);
  mkdirSync(path.join(workspaceRoot, "src"));
  const manager = {
    workspaceId: "00000000-0000-4000-8000-000000000001",
    workspaceRoot,
    async persist() {},
  };
  const session = new TerminalSession({
    manager,
    record: {
      terminal_id: "term_relative",
      workspace_id: manager.workspaceId,
      transport_owner_revision: 1,
      reconciliation_status: "verified",
      cwd_relative: "src",
      status: "exited",
    },
  });

  assert.equal(session.cwdRelative, "src");
  assert.equal(session.cwd, path.join(workspaceRoot, "src"));
  assert.equal(session.toRecord().cwd_relative, "src");
  let workerCwd;
  t.mock.method(IsolatedPtyProcess.prototype, "start", async ({ options }) => {
    workerCwd = options.cwd;
    return { pid: null };
  });
  t.mock.method(IsolatedPtyProcess.prototype, "shutdown", async () => {});
  try {
    await session.lifecycle.start();
    assert.equal(workerCwd, path.join(workspaceRoot, "src"));
  } finally {
    await session.dispose();
  }
});

test("持久记录缺少工作目录相对路径时显式失败而不是静默回退", (t) => {
  const workspaceRoot = createTerminalSessionTestWorkspace(t);
  const manager = {
    workspaceId: "00000000-0000-4000-8000-000000000001",
    workspaceRoot,
    async persist() {},
  };

  assert.throws(
    () => new TerminalSession({
      manager,
      record: {
        terminal_id: "term_missing_cwd",
        workspace_id: manager.workspaceId,
        transport_owner_revision: 1,
        reconciliation_status: "verified",
        status: "exited",
      },
    }),
    /必须包含相对 cwd_relative/,
  );
});

test("持久记录必须由当前工作区 owner 创建", (t) => {
  const workspaceRoot = createTerminalSessionTestWorkspace(t);
  const manager = {
    workspaceId: "00000000-0000-4000-8000-000000000001",
    workspaceRoot,
    async persist() {},
  };

  assert.throws(
    () => new TerminalSession({
      manager,
      record: {
        terminal_id: "term_wrong_owner",
        workspace_id: "another_workspace",
        cwd_relative: ".",
        status: "exited",
      },
    }),
    /终端记录工作区身份不匹配.*term_wrong_owner/,
  );
});

test("Node 只保存传输版本并拒绝领域 owner 字段", (t) => {
  const record = completedSession(t).toRecord();
  assert.equal(record.transport_owner_revision, 1);
  assert.equal(record.reconciliation_status, "verified");
  assert.equal("attach_url" in record, false);
  for (const field of ["session_id", "source_thread_id", "retention_scope", "thread_associations", "unattached_since", "owner_revision"]) {
    assert.equal(field in record, false);
    assert.throws(() => validateTerminalRecord({ ...record, [field]: null }, record.workspace_id), /不得持有领域 owner 字段/);
  }
});

test("提升传输版本立即撤销旧连接而不终止 PTY", (t) => {
  const session = completedSession(t);
  const closed = [];
  const client = { close: (code, reason) => closed.push({ code, reason }) };
  session.transports.set(client, { transportOwnerRevision: 1 });
  session.assertTransport(client);
  session.syncOwnerRevision(2);
  assert.deepEqual(closed, [{ code: 4009, reason: "terminal owner changed" }]);
  assert.throws(() => session.assertTransport(client), /连接授权已过期/);
  assert.equal(session.snapshot().status, "running");
  assert.throws(() => session.syncOwnerRevision(1), /过期或无效/);
});

test("关联变更只撤权失效连接，不修改原票据；恢复同版本仍撤销全部连接", t => {
  const session = completedSession(t);
  const closed = [];
  const clients = ["thread-a", "thread-b", null].map(association => ({
    close: code => closed.push({ association, code }),
  }));
  const original = { transportOwnerRevision: 1, association: "thread-b" };
  session.transports.set(clients[0], { transportOwnerRevision: 1, association: "thread-a" });
  session.transports.set(clients[1], original);
  session.transports.set(clients[2], { transportOwnerRevision: 1, association: null });
  session.syncOwnerRevision(2, ["thread-b", null]);
  assert.deepEqual(closed, [{ association: "thread-a", code: 4009 }]);
  assert.throws(() => session.assertTransport(clients[0]), /授权已过期/);
  session.assertTransport(clients[1]);
  session.assertTransport(clients[2]);
  assert.equal(original.transportOwnerRevision, 1);
  session.syncOwnerRevision(2);
  assert.equal(session.transports.size, 0);
  assert.equal(closed.length, 3);
  assert.equal(session.snapshot().status, "running");
});

test("握手正在持久化时，仍合法的关联沿新资格完成握手", async t => {
  const session = completedSession(t);
  const entered = Promise.withResolvers();
  const resume = Promise.withResolvers();
  session.manager.persist = async () => { entered.resolve(); await resume.promise; };
  const sent = [];
  const client = { sendJson(message) { sent.push(message); return true; },
    close() { assert.fail("合法连接不应被关闭"); } };
  const pending = session.attach(client, { grant: { transportOwnerRevision: 1, association: "thread-a" } });
  await entered.promise;
  session.syncOwnerRevision(2, ["thread-a"]);
  resume.resolve();
  await pending;
  session.assertTransport(client);
  assert.equal(sent.some(message => message.type === "attached"), true);
});


test("owner 待核实时拒绝 resize 且保留原尺寸", (t) => {
  const session = completedSession(t);
  session.markReconciliationStatus("unknown");

  assert.throws(() => session.resize(120, 40), /尚待 owner 核实/);
  assert.equal(session.snapshot().cols, 100);
  assert.equal(session.snapshot().rows, 30);
});

test("attach 持久失败不留下传输授权或客户端句柄", async (t) => {
  const session = completedSession(t);
  let calls = 0;
  session.manager.persist = async () => {
    if (calls++ === 0) throw new Error("attach 写盘失败");
  };
  const sent = [];
  const client = { sendJson: (message) => { sent.push(message); return true; }, close() {} };
  await assert.rejects(session.attach(client, { grant: { transportOwnerRevision: 1 } }), /写盘失败/);
  assert.equal(session.transports.size, 0);
  assert.equal(session.outputMultiplexer.clientCount, 0);
  assert.equal(sent.some((message) => message.type === "attached"), false);
  assert.throws(() => session.assertTransport(client), /授权已过期/);
});

test("attach await 写盘期间版本撤销先于 attached 回执，失败后全部回收", { timeout: 5000 }, async (t) => {
  const session = completedSession(t);
  const entered = Promise.withResolvers();
  const resume = Promise.withResolvers();
  session.manager.persist = async () => { entered.resolve(); await resume.promise; };
  const sent = [];
  const closed = [];
  const client = {
    sendJson: (message) => { sent.push(message); return true; },
    close: (code, reason) => closed.push({ code, reason }),
  };
  const attaching = session.attach(client, { grant: { transportOwnerRevision: 1 } });
  const rejection = assert.rejects(attaching, /授权已过期/);
  try {
    await entered.promise;
    session.syncOwnerRevision(2);
  } finally {
    resume.resolve();
    await rejection;
  }
  assert.deepEqual(closed, [{ code: 4009, reason: "terminal owner changed" }]);
  assert.equal(session.transports.size, 0);
  assert.equal(session.outputMultiplexer.clientCount, 0);
  assert.equal(sent.some((message) => message.type === "attached"), false);
  assert.equal(session.status, "running");
});

test("多行粘贴仅以最后有效行更新输入标签，PTY仍收到完整原文", async (t) => {
  const writes = [];
  t.mock.method(IsolatedPtyProcess.prototype, "start", async () => ({ pid: null }));
  t.mock.method(IsolatedPtyProcess.prototype, "write", (data) => writes.push(data));
  t.mock.method(IsolatedPtyProcess.prototype, "shutdown", async () => {});
  const session = completedSession(t, { last_command: null, last_command_status: null });
  await session.lifecycle.start();
  try {
    const paste = `${"  旧行中🙂  \r\n".repeat(50000)}  echo 新正文🙂  \r\n\t\u00a0`;
    session.write(paste, { source: "user" });
    const first = session.toRecord();
    assert.equal(first.last_input, "echo 新正文🙂");
    assert.equal(first.last_input_source, "user");
    assert(Number.isFinite(Date.parse(first.last_input_at)));

    const whitespace = " \t\v\r\n\u00a0\u2028\ufeff";
    session.write(whitespace, { source: "agent" });
    const second = session.toRecord();
    assert.equal(second.last_input, first.last_input);
    assert.equal(second.last_input_source, first.last_input_source);
    assert.equal(second.last_input_at, first.last_input_at);
    assert.deepEqual(writes, [paste, whitespace]);
    assert.equal(second.last_command, null);
    assert.equal(second.last_command_status, null);
  } finally {
    await session.dispose();
  }
});

test("没有运行中的模型命令时，PTY输出保留正文与序号但不扫描历史标记", async (t) => {
  t.mock.method(IsolatedPtyProcess.prototype, "start", async () => ({ pid: null }));
  t.mock.method(IsolatedPtyProcess.prototype, "shutdown", async () => {});
  const exec = RegExp.prototype.exec;
  let scans = 0;
  t.mock.method(RegExp.prototype, "exec", function (input) {
    if (this.source.includes("__BACKYARD_CMD_DONE_") && this.global && this.lastIndex === 0) scans += 1;
    return exec.call(this, input);
  });
  for (const commandStatus of [null, "completed", "exited", "terminated"]) {
    const session = completedSession(t, { last_command: null, last_command_status: commandStatus });
    await session.lifecycle.start();
    try {
      const output = "\x1b[31m交互正文 中😀\x1b[0m\n__BACKYARD_CMD_DONE_deadbeef__:9\n";
      session.lifecycle.ptyProcess.outputHandler(output);
      assert.equal(session.buffer, output);
      assert.equal(session.outputMultiplexer.readAfter(0).output, output);
      assert.equal(session.outputSequence, 1);
      assert.equal(session.lastCommandStatus, commandStatus);
      assert.equal(session.status, "running");
      assert.equal(scans, 0);
    } finally {
      await session.dispose();
    }
  }
});

test("模型命令仍解析跨块和ANSI标记，完成后停止扫描且只释放一次", async (t) => {
  t.mock.method(IsolatedPtyProcess.prototype, "start", async () => ({ pid: null }));
  t.mock.method(IsolatedPtyProcess.prototype, "write", () => {});
  t.mock.method(IsolatedPtyProcess.prototype, "shutdown", async () => {});
  const session = completedSession(t, { last_command: null, last_command_status: null, completion_event_id: null });
  await session.lifecycle.start();
  const released = [];
  t.mock.method(session.lifecycle, "terminateForRelease", async (options) => { released.push(options); return true; });
  const exec = RegExp.prototype.exec;
  let scans = 0;
  t.mock.method(RegExp.prototype, "exec", function (input) {
    if (this.source.includes("__BACKYARD_CMD_DONE_") && this.global && this.lastIndex === 0) scans += 1;
    return exec.call(this, input);
  });
  try {
    session.write("__BACKYARD_CMD_START_cafe__\n__BACKYARD_CMD_DONE_cafe__", { source: "agent", command: "exit 7" });
    const outputs = ["旧标记 __BACKYARD_CMD_DONE_deadbeef__:9\n\x1b]0;旧标题\x1b\\", "\x1b[31m__BACKYARD_CMD_DONE_ca", "fe__\x1b[0m:7\r\n\x1b]0;新标题\x1b\\", "尾部正文 __BACKYARD_CMD_DONE_cafe__:8\n"];
    for (const [index, output] of outputs.entries()) {
      session.lifecycle.ptyProcess.outputHandler(output);
      if (index < 2) assert.equal(session.lastCommandStatus, "running");
    }
    assert.equal(scans, 3);
    assert.equal(session.lastCommandStatus, "completed");
    assert.equal(session.lastCommandExitCode, 7);
    assert.equal(session.outputSequence, 4);
    assert.equal(session.commandOutputBaselineSequence, 0);
    assert.equal(session.completionEventId, `terminal_completed:${session.id}:3`);
    assert.deepEqual(released, [{ status: "completed", commandStatus: "completed", reason: "command_completed" }]);
    assert.equal(session.outputMultiplexer.readAfter(0).output, outputs.join(""));
  } finally {
    await session.dispose();
  }
});

for (const action of ["kill", "delete"]) {
  test(`${action} 未确认 Worker 退出时保留原句柄并允许同一执行重试`, async (t) => {
    const session = completedSession(t);
    const failure = new Error("受控 Worker 退出未确认");
    let shutdowns = 0;
    // 这里只验证句柄和回执顺序；不向宿主进程发信号。
    const worker = { pid: null, async shutdown() { if (++shutdowns === 1) throw failure; return "terminated"; } };
    session.lifecycle.ptyProcess = worker;
    const saved = [];
    session.manager.persist = async () => { saved.push(session.toRecord()); };
    const events = [];
    t.mock.method(session, "broadcast", (event) => events.push(event));
    await assert.rejects(session[action](), error => error === failure);
    assert.equal(session.lifecycle.ptyProcess, worker);
    assert.equal(session.reconciliationStatus, "unknown");
    assert.equal(saved.at(-1).reconciliation_status, "unknown");
    assert.equal(session.status, "running");
    assert.equal(session.lifecycle.releasePromise, null);
    assert.equal(events.length, 0);
    await session[action]();
    assert.equal(shutdowns, 2);
    assert.equal(session.lifecycle.ptyProcess, null);
    assert.equal(session.reconciliationStatus, "verified");
    assert.equal(session.status, action === "kill" ? "terminated" : "deleted");
  });
}

test("停止必须等待同一次 Worker 确认与最终写盘，不能提前发布完成事件", async (t) => {
  const session = completedSession(t);
  const workerExit = Promise.withResolvers();
  const saved = Promise.withResolvers();
  const saveStarted = Promise.withResolvers();
  let shutdowns = 0;
  session.lifecycle.ptyProcess = { pid: null, async shutdown() { shutdowns += 1; await workerExit.promise; return "terminated"; } };
  session.manager.persist = async () => { saveStarted.resolve(); await saved.promise; };
  const events = [];
  t.mock.method(session, "broadcast", (event) => events.push(event));
  let finished = false;
  const stopping = session.kill().then(() => { finished = true; });
  const duplicate = session.kill();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(shutdowns, 1);
  assert.equal(finished, false);
  workerExit.resolve();
  await saveStarted.promise;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(finished, false);
  assert.equal(events.length, 0);
  saved.resolve();
  await Promise.all([stopping, duplicate]);
  assert.equal(shutdowns, 1);
  assert.equal(events.length, 1);
  assert.equal(events[0].snapshot.reconciliation_status, "verified");
});

for (const action of ["kill", "delete"]) {
  test(`${action} 终态写盘失败保留原执行并可重试，不发布停止事件`, async (t) => {
    const session = completedSession(t);
    const disk = new Error("受控终态写盘失败");
    let shutdowns = 0;
    const worker = { pid: null, async shutdown() { shutdowns += 1; return "terminated"; } };
    session.lifecycle.ptyProcess = worker;
    let writes = 0;
    session.manager.persist = async () => { if (++writes === 1) throw disk; };
    const events = [];
    t.mock.method(session, "broadcast", (event) => events.push(event));
    await assert.rejects(session[action](), error => error === disk);
    assert.equal(session.lifecycle.ptyProcess, worker);
    assert.equal(session.reconciliationStatus, "unknown");
    assert.equal(events.length, 0);
    assert.equal(writes, 2, "原失败后必须尝试持久化 unknown");
    await session[action]();
    assert.equal(shutdowns, 2);
    assert.equal(session.reconciliationStatus, "verified");
    assert.equal(session.lifecycle.ptyProcess, null);
    assert.equal(events.length, 1);
  });
}

test("停止与未知状态落盘都失败时保留原句柄与两份错误", async (t) => {
  const session = completedSession(t);
  const cleanup = new Error("原停止失败");
  const disk = new Error("未知状态落盘失败");
  const worker = { pid: null, async shutdown() { throw cleanup; } };
  session.lifecycle.ptyProcess = worker;
  session.manager.persist = async () => { throw disk; };
  await assert.rejects(session.kill(), error => {
    assert(error instanceof AggregateError);
    assert.deepEqual(error.errors, [cleanup, disk]);
    assert.equal(error.cause, cleanup);
    return true;
  });
  assert.equal(session.lifecycle.ptyProcess, worker);
  assert.equal(session.reconciliationStatus, "unknown");
  assert.equal(session.status, "running");
});
