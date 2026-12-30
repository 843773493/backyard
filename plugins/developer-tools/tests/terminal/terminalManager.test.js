import { testWorkspace } from "../paths.mjs";
import { resolveTerminalCwd } from "../../src/terminal/server/processes/terminalEnvironment.js";
import { TerminalPtyLifecycle } from "../../src/terminal/server/processes/terminalPtyLifecycle.js";
import { inspect } from "node:util";
import assert from "node:assert/strict";
import path from "node:path";
import { cpSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { EventEmitter } from "node:events";
import test, { after } from "node:test";

import {
  MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE,
  MAX_RETAINED_TERMINAL_HISTORY,
  TerminalManager,
  matchesTerminalProcessIdentity,
} from "../../src/terminal/server/terminalManager.js";
import { validateWorkspaceId, verifyWorkspacePaths } from "@backyard/plugin-sdk/workspace";
import { TerminalSession, validateTerminalRecord } from "../../src/terminal/server/terminalSession.js";

const workspaceRunRoot = testWorkspace(import.meta.url);
// 在文件级结束钩子清理本次运行，其他测试进程和历史正式产物保持独立。
const managers = new Set();
after(async () => {
  for (const manager of managers) await manager.stateStore.close();
  rmSync(workspaceRunRoot, { recursive: true, force: true });
});
function createManager(options) {
  const manager = new TerminalManager({ ...options, stateDir: path.join(options.workspaceRoot, ".bkyd", "terminal-manager") });
  managers.add(manager);
  return manager;
}

function createTerminalTestWorkspace() {
  const root = path.join(workspaceRunRoot, randomUUID());
  cpSync(path.join(import.meta.dirname, "../fixtures/terminal_cwd_workspace"), root, { recursive: true });
  mkdirSync(path.join(root, ".bkyd"), { recursive: true });
  writeFileSync(path.join(root, ".bkyd", "workspace-identity.json"), JSON.stringify({
    workspace_id: "00000000-0000-4000-8000-000000000001",
  }));
  return root;
}

test("取消创建沿原writer发布，排队的同身份创建及冷重启均不能越过取消", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const release = Promise.withResolvers();
  manager.capacityLock = release.promise;
  const creating = manager.create({ workspaceId: manager.workspaceId, terminalId, ownerRevision: 7 });
  const rejected = assert.rejects(creating, /身份冲突/);
  try {
    const receipt = await manager.cancelCreation(terminalId, 7);
    assert.deepEqual(receipt, { resource_id: terminalId, workspace_id: manager.workspaceId, owner_revision: 7, outcome: "not_created" });
    assert.equal(manager.get(terminalId).snapshot().os_pid, null);
    assert.equal(manager.get(terminalId).snapshot().started_at, null);
  } finally {
    release.resolve();
    await rejected;
  }
  const cold = createManager({ workspaceRoot: manager.workspaceRoot, workspaceId: manager.workspaceId });
  await cold.init();
  assert.equal(cold.get(terminalId).snapshot().reconciliation_status, "verified");
  assert.equal((await cold.cancelCreation(terminalId, 7)).outcome, "not_created");
  await assert.rejects(cold.create({ workspaceId: cold.workspaceId, terminalId, ownerRevision: 8 }), /身份冲突/);
  assert.equal((await cold.cancelCreation(terminalId, 8)).outcome, "present");
});

test("取消候选发布失败或仍等待writer时不能由普通快照核实", async (t) => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  await manager.init();
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const before = await manager.stateStore.readRecords();
  const original = new Error("取消意图发布失败");
  const entered = Promise.withResolvers(), release = Promise.withResolvers();
  const write = t.mock.method(manager.stateStore, "write", async () => {
    entered.resolve(); await release.promise; throw original;
  });
  const cancelling = manager.cancelCreation(terminalId, 1);
  const rejected = assert.rejects(cancelling, error => error === original);
  try {
    await entered.promise;
    assert.equal(manager.get(terminalId).snapshot().reconciliation_status, "unknown");
    assert.deepEqual(await manager.stateStore.readRecords(), before);
  } finally { release.resolve(); await rejected; }
  assert.equal(manager.get(terminalId).snapshot().reconciliation_status, "unknown");
  write.mock.restore();
  assert.equal((await manager.cancelCreation(terminalId, 1)).outcome, "not_created");
  assert.equal(manager.get(terminalId).snapshot().reconciliation_status, "verified");
});

test("取消证明不被终端历史配额回收，已有created意图不能取得未创建证明", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const id = `term_${randomUUID().replaceAll("-", "")}`;
  await manager.cancelCreation(id, 1);
  manager.get(id).updatedAt = "2000-01-01T00:00:00Z";
  for (let index = 0; index <= MAX_RETAINED_TERMINAL_HISTORY; index++) {
    const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
    manager.terminalsById.set(terminalId, new TerminalSession({ manager, record: {
      terminal_id: terminalId, workspace_id: manager.workspaceId, transport_owner_revision: 1,
      cwd_relative: "", status: "deleted", reconciliation_status: "verified",
    } }));
  }
  await manager.pruneTerminalHistory();
  assert.equal(manager.terminalsById.size, MAX_RETAINED_TERMINAL_HISTORY + 1);
  assert.equal(manager.get(id).releaseReason, "creation_cancelled");
  const present = manager.get(id);
  present.releaseReason = null; present.status = "created"; present.reconciliationStatus = "unknown";
  const receipt = await manager.cancelCreation(id, 1);
  assert.equal(receipt.outcome, "present");
  assert.equal(receipt.resource.status, "created");
  assert.equal(manager.get(id), present);
});

test("短命令等待退出时放开创建锁，已发传输票据不能直接回收", async (t) => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const waiting = Promise.withResolvers();
  const exit = Promise.withResolvers();
  t.mock.method(TerminalPtyLifecycle.prototype, "start", async function (launch) {
    this.session.status = "running";
    this.session.markReconciliationStatus("verified");
    if (!launch) return;
    this.session.lastCommandStatus = "running";
    this.ptyProcess = { waitForExit: async () => {
      waiting.resolve();
      await exit.promise;
      await this.handlePtyExit({ exitCode: 0, cleanupResult: "terminated" });
    } };
  });
  const options = { workspaceId: manager.workspaceId, ownerRevision: 1 };
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const creating = manager.create({ ...options, terminalId,
    managed: { command: "pwd", login: false, shell: null, tty: false, finish_within_ms: 200 } });
  await waiting.promise;
  try {
    const second = await manager.create({ ...options, terminalId: `term_${randomUUID().replaceAll("-", "")}` });
    assert.equal(second.status, "running");
    const grant = manager.issueTransportGrant(terminalId, { ownerRevision: 1, association: null });
    manager.consumeTransportGrant(terminalId, grant.grant_token);
  } finally {
    exit.resolve();
  }
  const result = await creating;
  assert.equal(result.status, "completed");
  assert.equal(result.completion_observed_by_model, false);
  assert.equal(result.completed_output, undefined);
});

test("原生创建之前必须等待同一unknown意图发布", async (t) => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const published = Promise.withResolvers();
  const release = Promise.withResolvers();
  const write = manager.stateStore.write.bind(manager.stateStore);
  let starts = 0;
  let writes = 0;
  t.mock.method(manager.stateStore, "write", async snapshot => {
    await write(snapshot);
    if (++writes === 1) {
      published.resolve();
      await release.promise;
    }
  });
  t.mock.method(TerminalPtyLifecycle.prototype, "start", async function () {
    starts += 1;
    this.session.status = "running";
    this.session.markReconciliationStatus("verified");
  });
  const creating = manager.create({ workspaceId: manager.workspaceId, terminalId, ownerRevision: 7 });
  try {
    await published.promise;
    assert.equal(starts, 0);
    const record = (await manager.stateStore.readRecords())[0];
    assert.equal(record.terminal_id, terminalId);
    assert.equal(record.transport_owner_revision, 7);
    assert.equal(record.status, "created");
    assert.equal(record.reconciliation_status, "unknown");
    assert.equal(record.os_pid, null);
  } finally {
    release.resolve();
    await creating;
  }
  assert.equal(starts, 1);
  assert.equal(manager.get(terminalId).snapshot().reconciliation_status, "verified");
});

for (const afterPublish of [false, true]) {
  test(`未派发的意图写入${afterPublish ? "发布后" : "发布前"}失败不启动PTY并关闭原身份`, async (t) => {
    const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
    const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
    const original = new Error("原意图写入失败");
    const write = manager.stateStore.write.bind(manager.stateStore);
    let writes = 0;
    const start = t.mock.method(TerminalPtyLifecycle.prototype, "start", async () => {});
    t.mock.method(manager.stateStore, "write", async snapshot => {
      if (++writes === 1) {
        if (afterPublish) await write(snapshot);
        throw original;
      }
      await write(snapshot);
    });
    await assert.rejects(manager.create({ workspaceId: manager.workspaceId, terminalId, ownerRevision: 7 }), error => error === original);
    assert.equal(start.mock.callCount(), 0);
    assert.deepEqual(original.creationReceipt, {
      resource_id: terminalId, workspace_id: manager.workspaceId, owner_revision: 7, outcome: "not_created",
    });
    const cold = createManager({ workspaceRoot: manager.workspaceRoot, workspaceId: manager.workspaceId });
    await cold.init();
    const record = cold.get(terminalId).snapshot();
    assert.equal(record.status, "deleted");
    assert.equal(record.reconciliation_status, "verified");
    assert.equal(record.os_pid, null);
    assert.equal(record.release_reason, "terminal_creation_not_dispatched");
  });
}

test("未派发意图的关闭写入再失败保留两份原错且不签回执", async (t) => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const failures = [new Error("意图写入失败"), new Error("未派发收尾写入失败")];
  let writes = 0;
  const start = t.mock.method(TerminalPtyLifecycle.prototype, "start", async () => {});
  t.mock.method(manager.stateStore, "write", async () => { throw failures[writes++]; });
  await assert.rejects(manager.create({ workspaceId: manager.workspaceId, terminalId, ownerRevision: 7 }), error => {
    assert(error instanceof AggregateError);
    assert.deepEqual(error.errors, failures);
    assert.equal(error.cause, failures[0]);
    assert.equal(error.creationReceipt, undefined);
    return true;
  });
  assert.equal(start.mock.callCount(), 0);
  assert.equal(writes, 2);
  assert.equal(failures[0].creationReceipt, undefined);
  assert.equal(manager.get(terminalId).snapshot().status, "created");
  assert.equal(manager.get(terminalId).snapshot().reconciliation_status, "unknown");
});

test("终端的持久相对路径覆盖相对子目录、越界绝对路径、工作区移动与符号链接四类场景", async () => {
  const root = createTerminalTestWorkspace();
  mkdirSync(path.join(root, "sub", "deep"), { recursive: true });
  // Windows用目录junction避免依赖符号链接特权；两者都验证保留链接段而非realpath。
  symlinkSync(path.join(root, "sub"), path.join(root, "link"), process.platform === "win32" ? "junction" : "dir");

  // 用户传入相对子目录：落盘相对路径，restore 还原到同一绝对目录。
  const relativeCwd = await resolveTerminalCwd(root, "sub/deep");
  assert.equal(relativeCwd, path.join(root, "sub", "deep"));
  assert.equal(await resolveTerminalCwd(root, path.relative(root, relativeCwd)), relativeCwd);

  // 用户传入越界绝对路径：保留原语义（不施加 workspace 边界），且落盘为相对表达。
  const externalCwd = path.join(workspaceRunRoot, randomUUID(), "external-cwd");
  mkdirSync(externalCwd, { recursive: true });
  const outside = await resolveTerminalCwd(root, externalCwd);
  assert.equal(outside, externalCwd);
  assert.equal(await resolveTerminalCwd(root, path.relative(root, outside)), externalCwd);

  // 工作区被移动：相对路径按新根重新推导，不依赖旧绝对路径。
  const movedRoot = createTerminalTestWorkspace();
  mkdirSync(path.join(movedRoot, "sub", "deep"), { recursive: true });
  assert.equal(
    await resolveTerminalCwd(movedRoot, path.relative(root, relativeCwd)),
    path.join(movedRoot, "sub", "deep"),
  );

  // 符号链接：与改造前一致，path.resolve 只做规范化、不 realpath，链接段原样保留。
  assert.equal(await resolveTerminalCwd(root, "link/deep"), path.join(root, "link", "deep"));

  // 不存在的目录显式失败，绝不静默回退进程 cwd。
  await assert.rejects(
    () => resolveTerminalCwd(root, "sub/missing"),
    /终端工作目录不存在或不是目录/,
  );
});

test("无效工作目录公开拒绝不含原生路径，原始原因留在诊断和 cause", async (t) => {
  const root = createTerminalTestWorkspace();
  const file = path.join(root, "not-a-directory.txt");
  writeFileSync(file, "原件不变");
  const diagnostic = t.mock.method(process.stderr, "write", () => {});
  for (const cwd of ["missing", path.join(root, "absolute-missing"), file, "bad\0directory"]) {
    await assert.rejects(() => resolveTerminalCwd(root, cwd), (error) => {
      assert.equal(error.message, cwd.includes("\0")
        ? "终端工作目录检查失败" : "终端工作目录不存在或不是目录");
      assert.equal(error.message.includes(root), false);
      assert.equal(error.message.includes(cwd), false);
      const last = diagnostic.mock.calls.at(-1).arguments;
      assert(last[0].includes(inspect({ cwd: path.resolve(root, cwd) })));
      if (cwd !== file) {
        assert(last[0].includes(inspect(error.cause)));
        assert.equal(error.cause.code, cwd.includes("\0") ? "ERR_INVALID_ARG_VALUE" : "ENOENT");
      }
      return true;
    });
  }
  assert.equal(diagnostic.mock.callCount(), 4);
});

test("Terminal owner 拒绝旧记录格式且不迁移或覆盖原始数据", async () => {
  const root = createTerminalTestWorkspace();
  const workspaceId = "00000000-0000-4000-8000-000000000001";
  const stateFile = path.join(root, ".bkyd", "terminal-manager", "terminals.json");
  mkdirSync(path.dirname(stateFile), { recursive: true });
  const original = `${JSON.stringify({
    workspace_id: workspaceId,
    terminals: [{ terminal_id: "term_legacy", cwd: "/old/workspace" }],
  })}\n`;
  await writeFile(stateFile, original, "utf8");

  const manager = createManager({ workspaceRoot: root, workspaceId });
  await assert.rejects(manager.init(), (error) => {
    assert(error.message.includes("stage=记录核验"));
    assert.match(error.cause.message, /显式导入/);
    return true;
  });
  assert.equal(await readFile(stateFile, "utf8"), original);
});

test("终端落盘只保存一份原始输出，重启重建完整展示快照", async () => {
  const root = createTerminalTestWorkspace();
  const workspaceId = "00000000-0000-4000-8000-000000000001";
  const manager = createManager({ workspaceRoot: root, workspaceId });
  const rawOutput = "__BACKYARD_CMD_START_ab12__\r\n中文输出\r\n__BACKYARD_CMD_DONE_ab12__:0\r\n";
  const session = new TerminalSession({
    manager,
    record: {
      terminal_id: "term_durable_output",
      workspace_id: workspaceId,
      transport_owner_revision: 2,
      reconciliation_status: "verified",
      cwd_relative: ".",
      status: "exited",
      buffer: rawOutput,
      sequence: 9,
      model_output_sequence: 7,
      last_command: "printf 中文输出",
      last_command_status: "completed",
      last_command_exit_code: 0,
      last_command_start_marker: "__BACKYARD_CMD_START_ab12__",
      last_command_done_marker: "__BACKYARD_CMD_DONE_ab12__",
      completion_event_id: "terminal_completed:term_durable_output:9",
    },
  });
  manager.terminalsById.set(session.id, session);
  const expectedSnapshot = session.snapshot();
  assert.equal(expectedSnapshot.buffer, rawOutput);
  assert.equal(expectedSnapshot.display_buffer, "中文输出\r\n");
  const [summary] = manager.list();
  assert.equal(Object.hasOwn(summary, "buffer"), false);
  assert.equal(Object.hasOwn(summary, "display_buffer"), false);
  assert.equal(summary.last_command, expectedSnapshot.last_command);
  assert.equal(summary.sequence, expectedSnapshot.sequence);
  // 定点读取不触碰其它终端的摘要或输出，缺失仍沿原清单缺失语义交给领域 owner。
  manager.terminalsById.set("term_other", { summary() { throw new Error("不应读取其它资源"); } });
  try {
    assert.deepEqual(manager.list([session.id, session.id, "term_missing"]), [summary]);
    assert.deepEqual(manager.list([]), []);
  } finally { manager.terminalsById.delete("term_other"); }

  await manager.persist();
  const [record] = await manager.stateStore.readRecords();
  assert.equal(record.buffer, rawOutput);
  for (const field of ["display_buffer", "client_count", "pty_worker_pid"]) {
    assert.equal(Object.hasOwn(record, field), false, `持久记录不保存派生或连接字段 ${field}`);
  }

  const restarted = createManager({ workspaceRoot: root, workspaceId });
  await restarted.init();
  assert.deepEqual(restarted.get(session.id).snapshot(), expectedSnapshot);
  assert.deepEqual(restarted.get(session.id).outputMultiplexer.readAfter(7), {
    output: rawOutput, sequence: 9, replayMode: "snapshot", omittedBeforeSequence: 10,
  });
});

test("重启只接受完全匹配的 PID、进程组、会话和启动时间", () => {
  const record = {
    os_pid: 123,
    process_group_id: 456,
    process_session_id: 789,
    process_start_time: 1000,
  };
  const stat = {
    pid: 123,
    processGroupId: 456,
    processSessionId: 789,
    processStartTime: 1000,
  };

  assert.equal(matchesTerminalProcessIdentity(record, stat), true);
  assert.equal(matchesTerminalProcessIdentity(record, { ...stat, processStartTime: 1001 }), false);
  assert.equal(matchesTerminalProcessIdentity(record, null), false);
});

test("工作区达到 64 个 PTY 时拒绝创建且不隐式终止任何资源", async () => {
  const manager = createManager({
    workspaceRoot: createTerminalTestWorkspace(),
    workspaceId: "00000000-0000-4000-8000-000000000001",
  });
  for (let index = 0; index < MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE; index += 1) {
    const id = `term_${String(index).padStart(2, "0")}`;
    manager.terminalsById.set(id, {
      id,
      status: "running",
      lastCommandStatus: "running",
      lastUsedAt: new Date(index * 1_000).toISOString(),
      toRecord() {
        return { terminal_id: id, status: this.status };
      },
    });
  }

  await assert.rejects(manager.ensureExecutionCapacity(), {
    code: "terminal_workspace_execution_limit_exceeded",
    limit: MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE,
  });
  assert.ok([...manager.terminalsById.values()].every(terminal => terminal.status === "running"));
  assert.equal(manager.terminalsById.size, MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE);
});

test("已完成命令的存活 shell 仍占用 PTY 上限", async () => {
  const manager = createManager({
    workspaceRoot: createTerminalTestWorkspace(),
    workspaceId: "00000000-0000-4000-8000-000000000001",
  });
  for (let index = 0; index < MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE; index += 1) {
    manager.terminalsById.set(`term_${index}`, {
      status: "running",
      lastCommandStatus: "completed",
      lastUsedAt: new Date(index * 1_000).toISOString(),
    });
  }

  await assert.rejects(manager.ensureExecutionCapacity(), {
    code: "terminal_workspace_execution_limit_exceeded",
    limit: MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE,
  });
});

test("状态待核实或 PTY 正在释放时拒绝输入，不写入也不更新最后输入", () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const terminal = new TerminalSession({ manager, record: {
    terminal_id: `term_${randomUUID().replaceAll("-", "")}`, workspace_id: manager.workspaceId,
    transport_owner_revision: 1, cwd_relative: ".", status: "running", reconciliation_status: "unknown",
  } });
  terminal.lifecycle.ptyProcess = { write: () => assert.fail("未接纳的输入不能到达 PTY") };
  const refusal = { code: "terminal_input_not_accepted", statusCode: 409 };
  assert.throws(() => terminal.write("test\r"), refusal);
  terminal.reconciliationStatus = "verified";
  terminal.lifecycle.releasePromise = Promise.resolve();
  assert.throws(() => terminal.write("test\r"), refusal);
  assert.equal(terminal.lastInput, null);
});

test("终端管理器只保留有界的近期终态历史", async () => {
  const manager = createManager({
    workspaceRoot: createTerminalTestWorkspace(),
    workspaceId: "00000000-0000-4000-8000-000000000001",
  });
  const disposed = [];
  for (let index = 0; index < MAX_RETAINED_TERMINAL_HISTORY + 2; index += 1) {
    const id = `term_${index}`;
    manager.terminalsById.set(id, {
      id,
      status: "deleted",
      reconciliationStatus: "verified",
      updatedAt: new Date(index * 1_000).toISOString(),
      async dispose() {
        disposed.push(id);
      },
      toRecord() {
        return { terminal_id: id, status: this.status };
      },
    });
  }

  await manager.pruneTerminalHistory();

  assert.equal(manager.terminalsById.size, MAX_RETAINED_TERMINAL_HISTORY);
  assert.deepEqual(disposed, ["term_1", "term_0"]);
});

test("Windows 冷启动时根进程已消失的终端只保留历史，不补造停止回执或再发信号", async (t) => {
  const options = { workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" };
  const manager = createManager(options);
  const record = {
    terminal_id: `term_${randomUUID().replaceAll("-", "")}`, workspace_id: manager.workspaceId,
    transport_owner_revision: 3, cwd_relative: ".", status: "running", reconciliation_status: "unknown",
    os_pid: 70212, last_command_status: "running", buffer: "历史输出\r\n",
  };
  const session = new TerminalSession({ manager, record });
  manager.terminalsById.set(session.id, session);
  await manager.persist();
  await manager.stateStore.close();
  const cold = createManager(options);
  const platform = process.platform;
  Object.defineProperty(process, "platform", { value: "win32" });
  const probe = t.mock.method(process, "kill", (pid, signal) => {
    assert.equal(signal, 0);
    if (pid === record.os_pid) throw Object.assign(new Error("进程不存在"), { code: "ESRCH" });
    return true;
  });
  try {
    await cold.init();
    const restored = cold.get(session.id).toRecord();
    assert.equal(restored.status, "exited");
    assert.equal(restored.last_command_status, "exited");
    assert.equal(restored.reconciliation_status, "unknown");
    assert.equal(restored.exit_code, null);
    assert.equal(restored.ended_at, null);
    assert.equal(restored.buffer, record.buffer);
    for (const os_pid of [null, 70213]) {
      const live = await cold.restoreRecord({ ...record, os_pid, reconciliation_status: "verified" });
      assert.equal(live.status, "running");
      assert.equal(live.reconciliation_status, "unknown");
    }
    await cold.shutdown("terminal_plugin_control");
    assert.deepEqual(probe.mock.calls.map(call => call.arguments), [[70212, 0], [70213, 0]]);
  } finally {
    probe.mock.restore();
    Object.defineProperty(process, "platform", { value: platform });
  }
});

test("Windows 冷启动结清插件升级期间正常退出的终端，但不处置仍占用的 PID 或未知记录", async (t) => {
  const options = { workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" };
  const manager = createManager(options);
  const records = [46504, 46505, 46506].map((pid, index) => {
    return new TerminalSession({ manager, record: {
      terminal_id: `term_${randomUUID().replaceAll("-", "")}`,
      workspace_id: manager.workspaceId, transport_owner_revision: 7, cwd_relative: ".",
      status: "exited", reconciliation_status: index === 2 ? "unknown" : "reconcile_required",
      release_reason: "terminal_plugin_control", os_pid: pid,
      ended_at: "2026-12-06T15:39:48.797Z", exit_code: 0, signal: 0,
    } });
  });
  for (const session of records) manager.terminalsById.set(session.id, session);
  await manager.persist();
  await manager.stateStore.close();

  const cold = createManager(options);
  const platform = process.platform;
  Object.defineProperty(process, "platform", { value: "win32" });
  const probe = t.mock.method(process, "kill", (pid, signal) => {
    assert.equal(signal, 0, "恢复只核实存在性，不发送终止信号");
    if (pid === 46504) throw Object.assign(new Error("进程不存在"), { code: "ESRCH" });
    assert.equal(pid, 46505);
    return true;
  });
  try {
    await cold.init();
    const [exited, occupied, unknown] = records;
    assert.equal((await cold.stateStore.readRecords()).find(record => record.terminal_id === exited.id).reconciliation_status, "verified");
    assert.equal((await cold.delete(exited.id)).terminal.status, "deleted");
    await assert.rejects(cold.delete(occupied.id), /owner 状态尚待核实/);
    await assert.rejects(cold.delete(unknown.id), /owner 状态尚待核实/);
    assert.deepEqual(probe.mock.calls.map(call => call.arguments), [[46504, 0], [46505, 0]]);
  } finally {
    probe.mock.restore();
    Object.defineProperty(process, "platform", { value: platform });
  }
});

for (const reconciliationStatus of ["unknown", "reconcile_required"]) {
  test(`删除仍待核实的记录不参与历史配额且冷启动继续保留: ${reconciliationStatus}`, async () => {
    const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
    const heldId = `term_${randomUUID().replaceAll("-", "")}`;
    const held = new TerminalSession({ manager, record: {
      terminal_id: heldId, workspace_id: manager.workspaceId, transport_owner_revision: 7,
      status: "deleted", reconciliation_status: reconciliationStatus, cwd_relative: ".",
      created_at: new Date(0).toISOString(), updated_at: new Date(0).toISOString(),
    } });
    manager.terminalsById.set(heldId, held);
    const original = held.toRecord();
    const verifiedIds = [];
    for (let index = 1; index <= MAX_RETAINED_TERMINAL_HISTORY + 1; index += 1) {
      const id = `term_${randomUUID().replaceAll("-", "")}`;
      verifiedIds.push(id);
      manager.terminalsById.set(id, new TerminalSession({ manager, record: {
        terminal_id: id, workspace_id: manager.workspaceId, transport_owner_revision: 1,
        status: "deleted", reconciliation_status: "verified", cwd_relative: ".",
        created_at: new Date(index * 1_000).toISOString(), updated_at: new Date(index * 1_000).toISOString(),
      } }));
    }
    await manager.persist();
    // 冷启动本身会调用原裁剪入口，不能先由测试筛掉历史或补回未知记录。
    const cold = createManager({ workspaceRoot: manager.workspaceRoot, workspaceId: manager.workspaceId });
    await cold.init();
    assert.deepEqual(cold.get(heldId).toRecord(), original);
    assert.equal(cold.terminalsById.size, MAX_RETAINED_TERMINAL_HISTORY + 1);
    assert.throws(() => cold.get(verifiedIds[0]), /终端不存在/);
    for (const id of verifiedIds.slice(1)) assert.equal(cold.get(id).reconciliationStatus, "verified");
    await assert.rejects(cold.create({ workspaceId: manager.workspaceId, terminalId: heldId, ownerRevision: 8 }), error => {
      assert.match(error.message, /身份冲突/);
      assert.equal(error.creationReceipt, undefined);
      return true;
    });
    await cold.pruneTerminalHistory();
    const records = (await cold.stateStore.readRecords());
    assert.deepEqual(records.find(record => record.terminal_id === heldId), original);
    assert.equal(records.length, MAX_RETAINED_TERMINAL_HISTORY + 1);
  });
}

test("完成通知 返回统一的终端信封", async () => {
  const manager = createManager({
    workspaceRoot: createTerminalTestWorkspace(),
    workspaceId: "00000000-0000-4000-8000-000000000001",
  });
  const snapshot = {
    terminal_id: "term_steering",
    transport_owner_revision: 1,
    status: "completed",
  };
  const session = {
    finishCompletionNotification(options) {
      assert.deepEqual(options, { completionEventId: "terminal_completed:term_steering:4", commandStartSequence: 1, dispatched: true });
    },
    snapshot() {
      return snapshot;
    },
    toRecord() {
      return snapshot;
    },
  };
  manager.terminalsById.set("term_steering", session);

  const result = await manager.finishCompletionNotification("term_steering", {
    completionEventId: "terminal_completed:term_steering:4",
    commandStartSequence: 1,
    dispatched: true,
  });

  assert.deepEqual(result, { terminal: snapshot });
});


test("Terminal 显式 UUID 必填且与权威身份文件保持一致", async () => {
  for (const workspaceId of [undefined, "", "gw_legacy", "not-a-uuid"]) {
    assert.throws(() => validateWorkspaceId(workspaceId), /标准 UUID/);
  }
  const root = createTerminalTestWorkspace();
  const verify = workspaceId => verifyWorkspacePaths({ workspaceRoot: root, workspaceId,
    stateDir: path.join(root, ".bkyd", "terminal-manager"), identityFile: path.join(root, ".bkyd", "workspace-identity.json") });
  await verify("00000000-0000-4000-8000-000000000001");
  await assert.rejects(verify("00000000-0000-4000-8000-000000000002"), /权威身份文件不一致/);
  const manager = createManager({ workspaceRoot: root, workspaceId: "00000000-0000-4000-8000-000000000001" });
  await assert.rejects(manager.create({ workspaceId: "00000000-0000-4000-8000-000000000002" }), /身份不匹配/);
});

test("Terminal 持久记录拒绝另一工作区 owner 与绝对 cwd_relative", () => {
  const workspaceId = "00000000-0000-4000-8000-000000000001";
  assert.throws(() => validateTerminalRecord({ terminal_id: "term_wrong", workspace_id: "00000000-0000-4000-8000-000000000002" }, workspaceId), /工作区身份/);
  for (const cwd of ["/old/workspace", "C:\\old\\workspace"]) {
    assert.throws(() => validateTerminalRecord({ terminal_id: "term_absolute", workspace_id: workspaceId, cwd_relative: cwd }, workspaceId), /cwd_relative/);
  }
});

test("停止但未删除的 owner 资源不会被历史裁剪", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  for (let index = 0; index < MAX_RETAINED_TERMINAL_HISTORY + 10; index += 1) {
    const id = `term_stopped_${index}`;
    manager.terminalsById.set(id, { id, status: "terminated", toRecord: () => ({ terminal_id: id }) });
  }
  await manager.pruneTerminalHistory();
  await manager.ensureExecutionCapacity();
  assert.equal(manager.terminalsById.size, MAX_RETAINED_TERMINAL_HISTORY + 10);
});

test("grant 一次消费，过期或 owner 版本变化立即失效", async () => {
  const workspaceId = "00000000-0000-4000-8000-000000000001";
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId });
  const id = "term_00000000000070008000000000000001";
  const terminal = new TerminalSession({ manager, record: {
    terminal_id: id, workspace_id: workspaceId, transport_owner_revision: 1,
    reconciliation_status: "verified", cwd_relative: ".", status: "running",
  } });
  manager.terminalsById.set(id, terminal);
  const first = manager.issueTransportGrant(id, { ownerRevision: 1, association: "opaque-owner-ref" });
  assert.equal(manager.consumeTransportGrant(id, first.grant_token).association, "opaque-owner-ref");
  assert.throws(() => manager.consumeTransportGrant(id, first.grant_token), /已消费/);
  const wrongIdentity = manager.issueTransportGrant(id, { ownerRevision: 1, association: null });
  assert.throws(() => manager.consumeTransportGrant("other", wrongIdentity.grant_token), /无效/);
  assert.throws(() => manager.consumeTransportGrant(id, wrongIdentity.grant_token), /已消费/);
  const expired = manager.issueTransportGrant(id, { ownerRevision: 1, association: null });
  manager.transportGrants.get(expired.grant_token).expiresAtUnixMs = Date.now() - 1;
  assert.throws(() => manager.consumeTransportGrant(id, expired.grant_token), /过期/);
  const old = manager.issueTransportGrant(id, { ownerRevision: 1, association: null });
  await manager.syncOwnerRevision(id, 2, [null]);
  assert.throws(() => manager.consumeTransportGrant(id, old.grant_token), /无效/);
  assert.throws(() => manager.issueTransportGrant(id, { ownerRevision: 1, association: null }), /revision 冲突/);
});

test("同轮保存只写最终状态，全部等待方在写入完成后返回", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  let version = 0;
  const saved = [];
  manager.terminalsById.set("term_save", { toRecord: () => ({ version }) });
  manager.stateStore.write = async (payload) => { saved.push(structuredClone(payload.terminals)); };

  const requests = Array.from({ length: 100 }, (_, index) => {
    version = index + 1;
    return manager.persist();
  });
  await Promise.all(requests);

  assert.deepEqual(saved, [[{ version: 100 }]]);
});

for (const fails of [false, true]) {
  test(`保存按批次确认，后续写入${fails ? "失败不追溯已确认调用" : "不延长已确认调用"}`, async () => {
    const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
    const entered = [Promise.withResolvers(), Promise.withResolvers()];
    const release = [Promise.withResolvers(), Promise.withResolvers()];
    let version = 1;
    let active = 0;
    let maximumActive = 0;
    let completed = 0;
    const saved = [];
    const requests = [];
    const failure = new Error("后续批次保存失败");
    manager.terminalsById.set("term_save", { toRecord: () => ({ version }) });
    manager.stateStore.write = async (payload) => {
      const index = saved.length;
      saved.push(structuredClone(payload.terminals));
      active += 1;
      maximumActive = Math.max(maximumActive, active);
      entered[index].resolve();
      await release[index].promise;
      active -= 1;
      if (fails && index === 1) throw failure;
    };
    const save = () => requests.push(manager.persist().then(() => { completed += 1; }));
    try {
      save();
      await entered[0].promise;
      for (let index = 2; index <= 101; index += 1) {
        version = index;
        save();
      }
      assert.equal(completed, 0);
      release[0].resolve();
      await entered[1].promise;
      await new Promise(setImmediate);
      assert.equal(completed, 1);
      if (fails) {
        version = 102;
        save();
      }
      const results = Promise.allSettled(requests);
      release[1].resolve();
      const settled = await results;

      assert.deepEqual(saved, [[{ version: 1 }], [{ version: 101 }]]);
      assert.equal(maximumActive, 1);
      assert.equal(settled[0].status, "fulfilled");
      assert.equal(settled.slice(1).every((result) => fails
        ? result.status === "rejected" && result.reason === failure
        : result.status === "fulfilled"), true);
      assert.equal(completed, fails ? 1 : 101);
    } finally {
      for (const gate of release) gate.resolve();
      await Promise.allSettled(requests);
    }
  });
}

for (const failureStage of ["snapshot", "sync_writer", "async_writer"]) {
  test(`${failureStage}失败传给全部等待方，修复后可再次保存`, async () => {
    const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
    const failure = new Error(`保存失败: ${failureStage}`);
    let shouldFail = true;
    let saved = null;
    manager.terminalsById.set("term_failure", { toRecord: () => {
      if (shouldFail && failureStage === "snapshot") throw failure;
      return { version: 2 };
    } });
    manager.stateStore.write = (payload) => {
      if (shouldFail && failureStage === "sync_writer") throw failure;
      if (shouldFail && failureStage === "async_writer") return Promise.reject(failure);
      saved = structuredClone(payload.terminals);
      return Promise.resolve();
    };

    const results = await Promise.allSettled([manager.persist(), manager.persist(), manager.persist()]);

    assert.equal(results.every((result) => result.status === "rejected" && result.reason === failure), true);
    assert.equal(manager.persistRequested, true);
    assert.equal(manager.persistPromise, null);
    shouldFail = false;
    await manager.persist();
    assert.deepEqual(saved, [{ version: 2 }]);
    assert.equal(manager.persistRequested, false);
  });
}

test("尺寸保存失败后的同值重试重新落盘，干净的同值请求不重复写入", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  const session = new TerminalSession({ manager, record: {
    terminal_id: "term_resize_retry", workspace_id: manager.workspaceId,
    transport_owner_revision: 1, reconciliation_status: "verified", cwd_relative: ".",
  } });
  manager.terminalsById.set(session.id, session);
  const failure = new Error("保存尺寸失败");
  let attempts = 0;
  const saved = [];
  manager.stateStore.write = async (payload) => {
    attempts += 1;
    if (attempts === 1) throw failure;
    saved.push(structuredClone(payload.terminals));
  };

  await assert.rejects(manager.resize(session.id, 120, 40), (error) => error === failure);
  assert.equal(session.cols, 120);
  assert.equal(session.rows, 40);
  assert.equal(attempts, 1);
  const retried = await manager.resize(session.id, 120, 40);
  assert.equal(retried.cols, 120);
  assert.equal(saved[0][0].cols, 120);
  assert.equal(saved[0][0].rows, 40);
  await manager.resize(session.id, 120, 40);
  assert.equal(attempts, 2);
});

for (const fails of [false, true]) {
  test(`同尺寸请求等待在途保存${fails ? "失败" : "成功"}，不提前返回`, async () => {
    const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
    const session = new TerminalSession({ manager, record: {
      terminal_id: "term_resize_pending", workspace_id: manager.workspaceId,
      transport_owner_revision: 1, reconciliation_status: "verified", cwd_relative: ".",
    } });
    manager.terminalsById.set(session.id, session);
    const entered = Promise.withResolvers();
    const release = Promise.withResolvers();
    const failure = new Error("在途保存失败");
    let writes = 0;
    let completed = 0;
    manager.stateStore.write = async () => {
      writes += 1;
      entered.resolve();
      await release.promise;
      if (fails) throw failure;
    };
    const requests = [manager.resize(session.id, 120, 40)];
    try {
      await entered.promise;
      requests.push(manager.resize(session.id, 120, 40));
      const results = Promise.allSettled(requests.map((request) => request.finally(() => { completed += 1; })));
      await Promise.resolve();
      assert.equal(completed, 0);
      release.resolve();
      const settled = await results;
      assert.equal(settled.every((result) => fails
        ? result.status === "rejected" && result.reason === failure
        : result.status === "fulfilled" && result.value.cols === 120), true);
      assert.equal(writes, 1);
    } finally {
      release.resolve();
      await Promise.allSettled(requests);
    }
  });
}


test("创建前目录拒绝回执绑定唯一 intent，重复身份不伪报未创建", async () => {
  const root = createTerminalTestWorkspace();
  const workspaceId = "00000000-0000-4000-8000-000000000001";
  const manager = createManager({ workspaceRoot: root, workspaceId });
  const terminalId = `term_${randomUUID().replaceAll("-", "")}`;
  const options = { workspaceId, terminalId, ownerRevision: 1, cwd: path.join(root, "missing") };
  await assert.rejects(manager.create(options), (error) => {
    assert.deepEqual(error.creationReceipt, {
      resource_id: terminalId, workspace_id: workspaceId, owner_revision: 1, outcome: "not_created",
    });
    return true;
  });
  assert.equal(manager.terminalsById.has(terminalId), false);
  manager.terminalsById.set(terminalId, {});
  await assert.rejects(manager.create(options), (error) => {
    assert.equal(error.creationReceipt, undefined);
    return true;
  });
});


test("状态订阅只在已提交的资源/命令状态变化时通知，输出不触发补读", async () => {
  const manager = createManager({ workspaceRoot: createTerminalTestWorkspace(), workspaceId: "00000000-0000-4000-8000-000000000001" });
  await manager.init();
  const id = `term_${randomUUID().replaceAll("-", "")}`;
  await manager.cancelCreation(id, 1);
  const terminal = manager.get(id);
  const frames = [];
  const response = Object.assign(new EventEmitter(), {
    writableLength: 0,
    writeHead(status, headers) { assert.equal(status, 200); assert.equal(headers["content-type"], "application/x-ndjson"); },
    write(frame) { frames.push(frame); return true; },
    end() { this.emit("close"); },
  });
  const stop = manager.observe(response);
  try {
    assert.equal(frames.length, 1);
    assert.deepEqual(JSON.parse(frames[0]).data, { resource_ids: null });
    terminal.buffer += "output";
    terminal.outputSequence += 1;
    terminal.touch();
    await manager.persist();
    assert.equal(frames.length, 1);
    terminal.markModelBackgrounded();
    await manager.persist();
    assert.equal(frames.length, 2);
    assert.deepEqual(JSON.parse(frames[1]).data, { resource_ids: [id] });
    await manager.persist();
    assert.equal(frames.length, 2);
    stop();
    assert.equal(manager.stateObservers.size, 0);
    manager.observe(response)();
    assert.equal(frames.length, 3);
    const slow = Object.assign(new EventEmitter(), response, {
      writableLength: 128 * 1024,
      write() { assert.fail("慢端缓冲超限时不能再追加帧"); },
      destroy() { this.destroyed = true; this.emit("close"); },
    });
    manager.observe(slow);
    assert.equal(manager.stateObservers.size, 0);
  } finally {
    stop();
    await manager.shutdown();
  }
});
