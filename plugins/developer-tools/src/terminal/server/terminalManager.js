import { nowIso } from "./processes/terminalPtyLifecycle.js";
import { managedShellLaunch, resolveShell, resolveTerminalCwd, shellArgs } from "./processes/terminalEnvironment.js";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";

import path from "node:path";
import { randomBytes } from "node:crypto";
import { rm } from "node:fs/promises";
import { validateWorkspaceId } from "@backyard/plugin-sdk/workspace";
import { processExists, readProcessStat } from "@backyard/plugin-sdk/process-lifecycle";
import { openRealtimeObservation } from "@backyard/plugin-sdk/realtime";
import {
  TerminalSession,
  validateTerminalRecord,
} from "./terminalSession.js";
import { TerminalStateStore } from "./terminalStateStore.js";
import { INDEPENDENT_COMMAND_RECORD_VERSION, checkIndependentCommandSupport } from "./processes/independentCommand.js";

const logger = createRuntimeLogger("terminal", "terminal.terminalManager");

export const MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE = 64;
export const MAX_RETAINED_TERMINAL_HISTORY = 256;

export function matchesTerminalProcessIdentity(record, stat) {
  return Boolean(
    stat
    && Number(record.os_pid) === stat.pid
    && record.process_group_id !== null
    && record.process_group_id === stat.processGroupId
    && record.process_session_id !== null
    && record.process_session_id === stat.processSessionId
    && record.process_start_time !== null
    && record.process_start_time === stat.processStartTime,
  );
}

/**
 * Node持有的一次性终端传输授权；领域关联的合法性由工作区owner核实。
 * @typedef {object} TerminalTransportGrant
 * @property {string} terminalId 被授权连接的稳定终端ID，不是PTY进程ID。
 * @property {number} transportOwnerRevision 票据发放时冻结的版本；已连接资格仅由owner显式续准入新版本。
 * @property {string | null} association 领域owner传入的不透明关联，Node不据此决定资源生命周期。
 * @property {number} expiresAtUnixMs 授权过期的Unix毫秒时刻，不是存活时长。
 */

export class TerminalManager {
  constructor({
    workspaceRoot, stateDir,
    workspaceId,
  } = {}) {
    this.workspaceRoot = workspaceRoot;
    this.workspaceId = validateWorkspaceId(workspaceId);
    this.stateStore = new TerminalStateStore({
      stateDir,
      workspaceId: this.workspaceId,
    });
    this.stateDir = this.stateStore.stateDir;
    this.stateFile = this.stateStore.stateFile;
    /** 按 terminal_id 保存终端资源，含保留的非运行记录，与聊天 Session/Thread 分开。
     * @type {Map<string, TerminalSession>}
     */
    this.terminalsById = new Map();
    this.capacityLock = Promise.resolve();
    this.closingRequested = false;
    this.shutdownPromise = null;
    this.shutdownStage = null;
    this.shutdownTerminalIds = new Set();
    this.persistRequested = false;
    this.persistPromise = null;
    this.pendingPersist = null;
    this.stateObservers = new Set();
    this.observedState = new Map();
    /** @type {Map<string, TerminalTransportGrant>} */
    this.transportGrants = new Map();
  }

  async init() {
    const records = await this.stateStore.readRecords();
    if (records === null) {
      await this.persist();
      return;
    }

    for (const record of records) {
      validateTerminalRecord(record, this.workspaceId);
      if (record.completion_notification_dispatching) {
        // 原完成通知领取尚未结算，重启沿同一完成身份重新对账。
        record.completion_notification_dispatching = false;
      }
      const restored = record.independent ? record : await this.restoreRecord(record);
      const session = new TerminalSession({ record: restored, manager: this });
      this.terminalsById.set(session.id, session);
    }
    for (const session of this.terminalsById.values()) {
      if (session.independent) {
        await session.refreshIndependent().catch(error => {
          session.markReconciliationStatus("unknown");
          logger.error("[terminal-manager] 独立后台命令恢复失败", { terminal_id: session.id }, error);
        });
        session.observeIndependent();
      }
    }
    await this.pruneTerminalHistory();
    await this.persist();
  }

  async restoreRecord(record) {
    // TODO：0.1.1+backyard.0.0.50 支持退出后移除。旧正常退出回调在确认 Worker 退出后
    // 误写回关闭阶段的待核实状态；失败回调会改写 release_reason。这里只收敛已确认退出，
    // 额外核对原 PID 已消失，不向任何旧 PID 发送停止信号。
    if (process.platform === "win32"
      && record.status === "exited"
      && record.reconciliation_status === "reconcile_required"
      && record.release_reason === "terminal_plugin_control"
      && record.ended_at
      && Number.isInteger(record.exit_code) && record.exit_code >= 0 && record.signal === 0
      && Number.isInteger(record.os_pid) && record.os_pid > 0
      && !processExists(record.os_pid)) {
      return { ...record, reconciliation_status: "verified", updated_at: nowIso() };
    }
    if (record.status !== "running") {
      return record;
    }
    const pid = Number(record.os_pid);
    let stat = null;
    try {
      // Windows 冷启动已经没有原 Job 句柄。根 PID 消失只证明终端已退出，
      // 不证明后代回收或命令成功；保留 unknown、原输出和缺失的退出回执。
      if (process.platform === "win32" && Number.isSafeInteger(record.os_pid) && pid > 0
        && !processExists(pid)) {
        return {
          ...record, status: "exited", reconciliation_status: "unknown", updated_at: nowIso(),
          last_command_status: record.last_command_status === "running" ? "exited" : record.last_command_status,
        };
      }
      stat = await readProcessStat(pid);
    } catch (error) {
      logger.error(
        `[terminal-manager] 启动时核实进程身份失败: terminal_id=${record.terminal_id}, pid=${pid}`,
        error,
      );
    }
    const reconciliationStatus = matchesTerminalProcessIdentity(record, stat)
      ? "reconcile_required"
      : "unknown";
    if (record.reconciliation_status === reconciliationStatus) {
      return record;
    }
    return {
      ...record,
      reconciliation_status: reconciliationStatus,
      updated_at: nowIso(),
    };
  }

  persist() {
    this.persistRequested = true;
    const pending = this.pendingPersist ??= Promise.withResolvers();
    if (!this.persistPromise) {
      // 同轮请求共享确认；写入开始后新来的请求归下一轮，不延长此前调用的等待。
      this.persistPromise = pending.promise;
      queueMicrotask(() => { void this.drainPersistRequests(); });
    }
    return pending.promise;
  }

  async drainPersistRequests() {
    while (this.pendingPersist) {
      const pending = this.pendingPersist;
      this.pendingPersist = null;
      this.persistPromise = pending.promise;
      this.persistRequested = false;
      try {
        const records = [...this.terminalsById.values()].map((session) => session.toRecord());
        await this.stateStore.write({
          updated_at: nowIso(),
          terminals: records,
        });
        // 只观察资源/命令状态；输出字节及游标继续走原 WebSocket，不触发清单补读。
        const state = new Map(records.map((record) => [record.terminal_id, JSON.stringify([
          record.terminal_id, record.transport_owner_revision, record.status, record.reconciliation_status,
          record.title, record.cols, record.rows, record.last_command_status, record.last_command_started_at,
          record.last_command_completed_at, record.model_backgrounded,
          record.completion_observed_by_model, record.completion_notification_dispatching, record.completion_notification_dispatched,
          record.completion_event_id,
        ])]));
        const changed = [...new Set([...this.observedState.keys(), ...state.keys()])]
          .filter(id => this.observedState.get(id) !== state.get(id));
        this.observedState = state;
        if (changed.length) {
          for (const observer of this.stateObservers) observer(changed);
        }
      } catch (error) {
        // 原错误交给本轮与尚未开始的等待方；保留脏状态，只由后续显式调用重试。
        this.persistRequested = true;
        pending.reject(error);
        this.pendingPersist?.reject(error);
        this.pendingPersist = null;
        this.persistPromise = null;
        return;
      }
      pending.resolve();
    }
    this.persistPromise = null;
  }

  list(resourceIds) {
    const sessions = resourceIds === undefined ? [...this.terminalsById.values()]
      : [...new Set(resourceIds)].flatMap(id => this.terminalsById.has(id) ? [this.terminalsById.get(id)] : []);
    return sessions
      .map((session) => {
        const summary = session.summary();
        const committed = this.stateStore.getCommittedRecord(session.id);
        // 只从已提交的原始启动记录补发回执；内存中的 running 可能尚未完成写入。
        const completed = committed?.independent ? committed.independent.invocation_id
          : committed?.last_command_status === "completed" && Number.isInteger(committed.last_command_exit_code)
            && committed.completion_event_id && committed.completion_event_id === summary.completion_event_id;
        const releasedOnCreate = summary.status === "deleted" && committed?.release_reason === "completed_on_create"
          && committed.completion_observed_by_model && !committed.independent;
        const confirmedStatus = summary.status === "running" || ((summary.status === "completed" || releasedOnCreate) && completed);
        if (confirmedStatus && summary.reconciliation_status === "verified"
          && committed?.status === summary.status && committed.reconciliation_status === "verified"
          && committed.started_at && committed.transport_owner_revision === summary.transport_owner_revision) {
          return { ...summary, creation_receipt: true };
        }
        return summary;
      })
      .sort((left, right) => right.updated_at.localeCompare(left.updated_at));
  }

  observe(response) {
    const event = "terminals_changed";
    const notify = (resourceIds = null) =>
      stream.send(event, { resource_ids: resourceIds }, { event, data: { resource_ids: null } });
    const stream = openRealtimeObservation(response, () => this.stateObservers.delete(notify));
    this.stateObservers.add(notify);
    notify();
    return stream.close;
  }

  get(id) {
    const session = this.terminalsById.get(id);
    if (!session) {
      throw new Error(`终端不存在: ${id}`);
    }
    return session;
  }

  assertCreationAdmission({ workspaceId, terminalId, ownerRevision }) {
    if (workspaceId !== this.workspaceId) {
      throw new Error(
        `终端工作区身份不匹配: expected=${this.workspaceId}, actual=${workspaceId}`,
      );
    }
    if (typeof terminalId !== "string" || !/^term_[a-f0-9]{32}$/.test(terminalId)) {
      throw new Error("Terminal 必须由 Python owner 提供 resource_id");
    }
    if (!Number.isSafeInteger(ownerRevision) || ownerRevision < 1 || this.terminalsById.has(terminalId)) {
      throw new Error(`Terminal owner revision 或身份冲突: ${terminalId}`);
    }
    if (this.closingRequested) {
      const error = new Error(`Terminal Manager 正在关闭，不能接纳创建: workspace_id=${this.workspaceId}`);
      error.code = "terminal_manager_closing";
      error.statusCode = 503;
      error.creationReceipt = {
        resource_id: terminalId, workspace_id: workspaceId, owner_revision: ownerRevision,
        outcome: "not_created",
      };
      throw error;
    }
  }

  async create({
    workspaceId,
    terminalId,
    ownerRevision,
    agentId,
    title = "Persistent Terminal",
    cwd = this.workspaceRoot,
    cols = 100,
    rows = 30,
    command = resolveShell(),
    args = shellArgs(),
    independent,
    managed,
  }) {
    this.assertCreationAdmission({ workspaceId, terminalId, ownerRevision });
    const previousLock = this.capacityLock;
    let releaseLock;
    this.capacityLock = new Promise((resolve) => {
      releaseLock = resolve;
    });
    await previousLock;
    let session;
    try {
      session = await this.createWithCapacity({
        workspaceId,
        terminalId,
        ownerRevision,
        agentId,
        title,
        cwd,
        cols,
        rows,
        command,
        args,
        independent,
        managed,
      });
    } finally {
      releaseLock();
    }

    // 等待不占工作区创建名额锁。仅在原 owner 授权的创建请求内尝试一次，超时后不再自动回收。
    if (managed?.finish_within_ms !== undefined) {
      await session.lifecycle.ptyProcess?.waitForExit(managed.finish_within_ms);
      if (session.status === "completed" && session.reconciliationStatus === "verified"
        && session.transportOwnerRevision === ownerRevision && !session.modelBackgrounded
        && !session.transportGrantIssued && !session.transports.size) {
        const { output, omitted_before_sequence } = session.modelOutput(null);
        session.completionObservedByModel = true;
        session.markDeleted("completed_on_create");
        await this.persist();
        return { ...session.summary(), completed_output: output, omitted_before_sequence };
      }
    }
    return session.snapshot();
  }

  async createWithCapacity({
    workspaceId,
    terminalId,
    ownerRevision,
    agentId,
    title,
    cwd,
    cols,
    rows,
    command,
    args,
    independent,
    managed,
  }) {
    this.assertCreationAdmission({ workspaceId, terminalId, ownerRevision });
    let resolvedCwd, launch;
    try {
      await this.pruneTerminalHistory();
      await this.ensureExecutionCapacity();
      resolvedCwd = await resolveTerminalCwd(this.workspaceRoot, cwd);
      if (managed !== undefined) {
        if (independent !== undefined) throw new TypeError("不能同时提交受管命令和独立命令");
        launch = managedShellLaunch(managed);
        const wait = managed.finish_within_ms;
        if (wait !== undefined && (launch.tty || !Number.isInteger(wait) || wait < 1 || wait > 250)) {
          throw new TypeError("创建时回收只允许管道命令等待 1 至 250 毫秒");
        }
      }
      if (independent !== undefined) {
        if (typeof independent?.command !== "string" || !independent.command.trim()
          || independent.command.includes("\0") || typeof independent.login !== "boolean"
          || independent.shell !== null && (typeof independent.shell !== "string"
            || !independent.shell.trim() || independent.shell.includes("\0"))) {
          throw new TypeError("独立后台命令的 shell、命令或登录参数无效");
        }
        await checkIndependentCommandSupport();
      }
    } catch (error) {
      error.creationReceipt = {
        resource_id: terminalId, workspace_id: workspaceId, owner_revision: ownerRevision,
        outcome: "not_created",
      };
      throw error;
    }
    this.assertCreationAdmission({ workspaceId, terminalId, ownerRevision });
    // 按工作区根保存原生相对路径，允许 .. 保留外部 cwd；绝对路径只在调用栈内解析。
    const cwdRelative = path.relative(this.workspaceRoot, resolvedCwd);
    const id = terminalId;
    const session = new TerminalSession({
      manager: this,
      record: {
        terminal_id: id,
        workspace_id: this.workspaceId,
        transport_owner_revision: ownerRevision,
        reconciliation_status: "unknown",
        owner_agent_id: agentId || null,
        title,
        command: launch?.executable ?? command,
        args: launch ? [] : args,
        ...(launch && { last_command: managed.command, command_start_sequence: 0 }),
        cwd_relative: cwdRelative,
        cols,
        rows,
        status: "created",
        created_at: nowIso(),
        updated_at: nowIso(),
        ...(independent === undefined ? {} : {
          independent: { version: INDEPENDENT_COMMAND_RECORD_VERSION, ownership: randomBytes(16).toString("hex") },
          last_command: independent.command,
        }),
      },
    });
    this.terminalsById.set(id, session);
    let startDispatched = false;
    try {
      // 原生创建前先发布原恢复记录；硬退出后不能留下没有资源身份的PTY。
      await this.persist();
      if (session.independent) await session.independent.prepare();
      startDispatched = true;
      if (session.independent) {
        await session.independent.start({
          cwd: resolvedCwd, shell: independent.shell ?? command,
          login: independent.login, command: independent.command,
        });
        await session.refreshIndependent();
        if (session.reconciliationStatus !== "verified") throw new Error("无法核实独立后台命令已启动");
        session.observeIndependent();
      } else {
        await session.lifecycle.start(launch);
      }
    } catch (error) {
      if (session.independent && startDispatched) {
        // systemd 调用超时仍可能已经建立服务；保留原 intent，禁止重建或重放命令。
        session.markReconciliationStatus("unknown");
        await this.persist();
        throw error;
      }
      // 核实本次原生进程退出并落盘后才结清创建。
      await session.lifecycle.failStartup(error, { notCreated: !startDispatched });
    }
    await this.persist();
    return session;
  }

  async write(id, data, { source = "agent" } = {}) {
    const session = this.get(id);
    session.write(data, { source });
    await this.persist();
    return session.snapshot();
  }

  async cancelCreation(id, ownerRevision) {
    if (!/^term_[a-f0-9]{32}$/.test(id) || !Number.isSafeInteger(ownerRevision) || ownerRevision < 1) {
      throw new Error("Terminal取消创建缺少有效身份或版本");
    }
    let session = this.terminalsById.get(id);
    if (session && (session.releaseReason !== "creation_cancelled" || session.transportOwnerRevision !== ownerRevision)) {
      return { resource_id: id, workspace_id: this.workspaceId, owner_revision: ownerRevision,
        outcome: "present", resource: session.snapshot() };
    }
    if (!session) {
      const stamp = nowIso();
      session = new TerminalSession({ manager: this, record: {
        terminal_id: id, workspace_id: this.workspaceId, transport_owner_revision: ownerRevision,
        status: "deleted", reconciliation_status: "verified", release_reason: "creation_cancelled",
        cwd_relative: "", title: "已取消的创建", created_at: stamp, updated_at: stamp, ended_at: stamp,
      } });
      // 先阻止排队/解析中的创建；回执及verified快照须等同一writer真正发布。
      session.creationCancellationPending = true;
      this.terminalsById.set(id, session);
    }
    await this.persist();
    session.creationCancellationPending = false;
    return { resource_id: id, workspace_id: this.workspaceId, owner_revision: ownerRevision, outcome: "not_created" };
  }

  async syncOwnerRevision(id, transportOwnerRevision, retainedAssociations = []) {
    this.get(id).syncOwnerRevision(transportOwnerRevision, retainedAssociations);
    for (const [token, grant] of this.transportGrants) {
      if (grant.terminalId === id && grant.transportOwnerRevision !== transportOwnerRevision) {
        this.transportGrants.delete(token);
      }
    }
    await this.persist();
  }

  issueTransportGrant(id, { ownerRevision, association }) {
    const terminal = this.get(id);
    terminal.assertPtyConnected("transport-grant");
    if (terminal.status === "deleted" || terminal.transportOwnerRevision !== ownerRevision) {
      throw new Error(`Terminal transport revision 冲突: ${id}`);
    }
    // 只保存短期传输授权，Thread 关联的合法性已由 Python owner 核实。
    const token = randomBytes(32).toString("base64url");
    const expiresAtUnixMs = Date.now() + 30_000;
    for (const [existing, grant] of this.transportGrants) {
      if (grant.expiresAtUnixMs <= Date.now()) this.transportGrants.delete(existing);
    }
    terminal.transportGrantIssued = true;
    this.transportGrants.set(token, {
      terminalId: id, transportOwnerRevision: ownerRevision, association, expiresAtUnixMs,
    });
    return {
      resource_id: id, owner_revision: ownerRevision,
      grant_token: token, expires_at: new Date(expiresAtUnixMs).toISOString(),
    };
  }

  consumeTransportGrant(id, token) {
    const grant = this.transportGrants.get(token);
    this.transportGrants.delete(token);
    if (!grant || grant.terminalId !== id || grant.expiresAtUnixMs <= Date.now()
      || this.get(id).transportOwnerRevision !== grant.transportOwnerRevision) {
      throw new Error("Terminal 一次传输授权无效、过期或已消费");
    }
    return grant;
  }

  async read(id, request) {
    return await this.get(id).readModelOutput(request);
  }

  async markModelBackgrounded(id, sourceExecutionId) {
    const session = this.get(id);
    session.markModelBackgrounded(sourceExecutionId);
    await this.persist();
    return session.snapshot();
  }

  async claimCompletionNotification(id, identity) {
    const session = this.get(id);
    const claimed = session.claimCompletionNotification(identity);
    if (claimed) {
      await this.persist();
    }
    return { claimed, source_execution_id: session.backgroundSourceExecutionId, terminal: session.snapshot() };
  }

  async finishCompletionNotification(id, { completionEventId, commandStartSequence, dispatched }) {
    const session = this.get(id);
    session.finishCompletionNotification({ completionEventId, commandStartSequence, dispatched });
    await this.persist();
    return { terminal: session.snapshot() };
  }

  async ensureExecutionCapacity() {
    const active = [...this.terminalsById.values()]
      .filter(
        (session) => session.status === "running" || session.status === "created",
      );
    if (active.length < MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE) {
      return;
    }

    // PTY 进程上限只阻断创建；停止/删除由 Python owner 核对关联与 lease 后决定。
    throw Object.assign(new Error("当前工作区终端执行已满"), {
      code: "terminal_workspace_execution_limit_exceeded",
      statusCode: 409,
      limit: MAX_ACTIVE_EXECUTIONS_PER_WORKSPACE,
    });
  }

  async pruneTerminalHistory() {
    const historical = [...this.terminalsById.values()]
      .filter((session) => session.status === "deleted" && session.reconciliationStatus === "verified"
        && session.releaseReason !== "creation_cancelled")
      .sort((left, right) => right.updatedAt.localeCompare(left.updatedAt));
    const removed = historical.slice(MAX_RETAINED_TERMINAL_HISTORY);
    for (const session of removed) {
      await session.dispose();
      if (session.independent) await rm(session.independent.directory, { recursive: true, force: true });
      this.terminalsById.delete(session.id);
    }
    if (removed.length > 0) {
      await this.persist();
    }
  }

  async resize(id, cols, rows) {
    const session = this.get(id);
    const resized = session.resize(cols, rows);
    if (resized || this.persistRequested) {
      await this.persist();
    } else if (this.persistPromise) {
      await this.persistPromise;
    }
    return session.snapshot();
  }

  async kill(id, { reason = "terminal_cancel" } = {}) {
    const session = this.get(id);
    session.touchUsage();
    const killed = await session.kill({ reason });
    await this.persist();
    return { killed, terminal: session.snapshot() };
  }

  async delete(id) {
    const session = this.get(id);
    await session.delete();
    await this.persist();
    return { deleted: true, terminal_id: id, terminal: session.snapshot() };
  }

  beginShutdown(reason) {
    this.closingRequested = true;
    if (!this.shutdownPromise) {
      // 原容量队尾持有所有已接纳创建；观察超时不取消它或另起一批关闭。
      const execution = Promise.resolve().then(() => this.drainShutdown(reason)).catch((error) => {
        this.shutdownPromise = null;
        try {
          logger.withContext({ workspace_id: this.workspaceId }).error(
            "[terminal-manager] 原关闭任务失败，保留未完成资源供显式重试",
            { stage: this.shutdownStage, terminal_ids: [...this.terminalsById.keys()] }, error,
          );
        } catch (diagnosticError) {
          throw new AggregateError([error, diagnosticError], "Terminal关闭与诊断输出均失败", { cause: error });
        }
        throw error;
      });
      this.shutdownPromise = execution;
      // 观察者可能已到期；原执行失败仍由上面记录，不产生悬空rejection。
      void execution.catch(() => undefined);
    }
    return this.shutdownPromise;
  }

  async shutdown(reason = "terminal_manager_shutdown", { shutdownWaitTimeoutMs = 5000 } = {}) {
    const execution = this.beginShutdown(reason);
    let timer;
    try {
      await Promise.race([execution, new Promise((_, reject) => {
        timer = setTimeout(() => {
          const pendingTerminalIds = this.shutdownStage === "creations"
            ? [...this.terminalsById.values()].filter((session) => session.status === "created").map((session) => session.id)
            : [...this.shutdownTerminalIds];
          const error = new Error(`Terminal Manager 关闭尚未完成，保留原任务供核实: workspace_id=${this.workspaceId}, stage=${this.shutdownStage}, terminals=${pendingTerminalIds.join(",")}`);
          error.code = "terminal_manager_shutdown_timeout";
          error.stage = this.shutdownStage;
          error.pending_terminal_ids = pendingTerminalIds;
          reject(error);
        }, shutdownWaitTimeoutMs);
      })]);
    } finally {
      clearTimeout(timer);
    }
  }

  async drainShutdown(reason) {
    this.shutdownStage = "creations";
    await this.capacityLock;
    const unverified = [...this.terminalsById.values()].filter((session) => !session.independent
      && (session.status === "created"
        || (session.releaseReason === "terminal_startup_failed" && session.reconciliationStatus !== "verified")));
    if (unverified.length > 0) {
      const error = new Error(`Terminal 创建收尾尚未核实: ${unverified.map((session) => session.id).join(",")}`);
      error.code = "terminal_shutdown_unverified_creation";
      throw error;
    }
    // 收齐所有结果才释放原关闭任务，首个失败不能让重试越过仍在途的其它资源。
    this.shutdownStage = "resources";
    const sessions = [...this.terminalsById.values()];
    this.shutdownTerminalIds = new Set(sessions.map((session) => session.id));
    const results = await Promise.allSettled(sessions.map(async (session) => {
      try {
        if (session.status === "running" && !session.independent) {
          await session.lifecycle.terminateForRelease({ status: "exited", commandStatus: "exited", reason });
          await session.dispose();
        } else {
          await session.dispose();
        }
      } catch (error) {
        session.markReconciliationStatus("unknown");
        throw error;
      } finally {
        this.shutdownTerminalIds.delete(session.id);
      }
    }));
    const failures = results.filter((result) => result.status === "rejected").map((result) => result.reason);
    this.shutdownStage = "persist";
    try {
      await this.persist();
    } catch (error) {
      failures.push(error);
    }
    if (failures.length === 1) throw failures[0];
    if (failures.length > 1) throw new AggregateError(failures, "Terminal Manager 关闭失败", { cause: failures[0] });
    await this.stateStore.close();
    this.shutdownStage = "complete";
  }
}
