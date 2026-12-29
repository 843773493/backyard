import { isProcessSessionEmpty, readProcessStat, terminateProcessTree } from "@backyard/plugin-sdk/process-lifecycle";
import { IsolatedPtyProcess } from "./isolatedPtyProcess.js";
import { resolveTerminalCwd, recordTerminalFailure, terminalPtyEnvironment } from "./terminalEnvironment.js";
import { normalizeExitCode } from "../terminalExitCode.js";

const CONFIRMED_STOP_RESULTS = new Set(["terminated", "force_killed", "missing"]);

export function nowIso() {
  return new Date().toISOString();
}

/** PTY 启停协调；终端业务记录仍只由原 Session 持有。 */
export class TerminalPtyLifecycle {
  constructor(session) {
    this.session = session;
    this.ptyProcess = null;
    this.releasePromise = null;
  }

  async start(launch) {
    if (this.ptyProcess) {
      return;
    }

    const isolatedPty = new IsolatedPtyProcess();
    this.ptyProcess = isolatedPty;
    isolatedPty.onData((data, cols, rows) => this.session.handlePtyOutput(data, cols, rows));
    let resolvedCwd = null;
    try {
      const env = terminalPtyEnvironment();
      resolvedCwd = await resolveTerminalCwd(this.session.manager.workspaceRoot, this.session.cwdRelative);
      await isolatedPty.start({
        command: this.session.command,
        args: this.session.args,
        launch,
        options: {
          cwd: resolvedCwd,
          cols: this.session.cols,
          rows: this.session.rows,
          env,
        },
      });
    } catch (error) {
      const cause = recordTerminalFailure(error,
        `[terminal-session] 终端 PTY 启动失败: terminal_id=${this.session.id}`,
        { cwd: resolvedCwd ?? this.session.cwd, command: this.session.command },
        error,
      );
      throw Object.assign(new Error(`终端 PTY 启动失败: terminal_id=${this.session.id}`, { cause }), {
        creationSettled: resolvedCwd === null || error.creationSettled,
      });
    }
    this.session.status = "running";
    this.session.startedAt = this.session.startedAt || nowIso();
    if (launch) {
      this.session.lastCommandStartedAt = this.session.startedAt;
      this.session.lastCommandStatus = "running";
    }
    this.capturePtyIdentity(isolatedPty);
    this.session.markReconciliationStatus("verified");
    this.session.touch();
    await this.session.manager.persist();
    isolatedPty.onExit((event) => this.handlePtyExit(event));
  }

  async handlePtyExit({ exitCode, signal, cleanupResult, error }) {
    this.session.exitCode = normalizeExitCode(exitCode);
    this.session.signal = signal;
    if (this.releasePromise) return;
    this.ptyProcess = null;
    this.session.status = "exited";
    this.session.endedAt = nowIso();
    const released = CONFIRMED_STOP_RESULTS.has(cleanupResult);
    this.session.markReconciliationStatus(released ? "verified" : "unknown");
    if (error) this.session.releaseReason = "pty_exit_cleanup_failed";
    if (this.session.lastCommandStatus === "running") {
      // 仅受管命令在启动时设置 running；原生回执和所有输出均已收齐。
      if (released && !error && !signal && this.session.exitCode !== null) {
        this.session.status = "completed";
        this.session.finishManagedCommand(this.session.exitCode, this.session.endedAt);
      } else {
        this.session.lastCommandStatus = "exited";
        this.session.lastCommandCompletedAt = this.session.endedAt;
      }
    }
    this.session.touch();
    const failure = error && recordTerminalFailure(error, `[terminal-session] PTY 退出失败: terminal_id=${this.session.id}`, error);
    try {
      await this.session.manager.persist();
      this.session.broadcast({
        type: "exit",
        terminalId: this.session.id,
        exitCode: this.session.exitCode,
        signal,
        error: error ? this.session.releaseReason : undefined,
        timestamp: this.session.endedAt,
      });
    } catch (settlementError) {
      if (!failure) throw settlementError;
      throw new AggregateError([failure, settlementError],
        `终端退出结算失败: terminal_id=${this.session.id}`, { cause: error });
    }
    if (failure && failure !== error) throw failure;
  }

  async terminateForRelease({ status, commandStatus, reason }) {
    if (this.releasePromise) {
      return await this.releasePromise;
    }
    const hasPersistedIdentity = Number.isSafeInteger(this.session.osPid) && this.session.osPid > 0
      && this.session.processSessionId && this.session.processStartTime !== null;
    if (this.session.status === "created" && !hasPersistedIdentity && !this.ptyProcess?.pid) {
      throw new Error(`终端原生创建身份尚未核实: terminal_id=${this.session.id}`);
    }
    const retainedRelease = (this.ptyProcess || hasPersistedIdentity) && this.session.reconciliationStatus !== "verified"
      && new Set(["created", "completed", "exited", "terminated", "deleted"]).has(this.session.status);
    if (this.session.status !== "running" && !retainedRelease) {
      return false;
    }
    const releasePromise = this._terminateForRelease({
      status,
      commandStatus,
      reason,
    });
    this.releasePromise = releasePromise;
    try {
      return await releasePromise;
    } catch (error) {
      const failure = recordTerminalFailure(error,
        `[terminal-session] 终端停止失败: terminal_id=${this.session.id}`, error);
      this.capturePtyIdentity(this.ptyProcess);
      this.session.markReconciliationStatus("unknown");
      try {
        await this.session.manager.persist();
      } catch (persistError) {
        throw new AggregateError([failure, persistError],
          `终端停止失败且未知状态持久化失败: terminal_id=${this.session.id}`, { cause: error });
      }
      throw failure;
    } finally {
      if (this.releasePromise === releasePromise) {
        this.releasePromise = null;
      }
    }
  }

  async _terminateForRelease({ status, commandStatus, reason }) {
    const result = this.ptyProcess
      ? await this.ptyProcess.shutdown()
      : await this.stopPersistedProcess();
    if (!CONFIRMED_STOP_RESULTS.has(result)) {
      throw new Error(`终端进程停止未确认: terminal_id=${this.session.id}, result=${result}`);
    }
    this.session.markReconciliationStatus("verified");
    this.session.status = status;
    this.session.endedAt = nowIso();
    this.session.signal = result === "force_killed" ? "SIGKILL" : "SIGTERM";
    this.session.releaseReason = reason;
    if (this.session.lastCommandStatus === "running") {
      this.session.lastCommandStatus = commandStatus;
      this.session.lastCommandCompletedAt = this.session.endedAt;
    }
    await this.session.manager.persist();
    this.ptyProcess = null;
    this.session.closeTransports("terminal stopped");
    this.session.broadcast({
      type: status === "deleted" ? "deleted" : "exit",
      terminalId: this.session.id,
      exitCode: this.session.exitCode,
      signal: this.session.signal,
      timestamp: this.session.endedAt,
      snapshot: this.session.snapshot(),
    });
    return true;
  }

  async stopPersistedProcess() {
    const pid = this.session.osPid;
    const { processGroupId, processSessionId, processStartTime } = this.session;
    if (
      !Number.isInteger(pid)
      || !processSessionId
      || processStartTime === null
    ) {
      throw new Error(
        `终端持久进程身份不完整，拒绝停止或删除: terminal_id=${this.session.id}`,
      );
    }
    const stat = await readProcessStat(pid);
    // 缺少原根的身份只能核实原作用域已经为空，不能向同 SID 的进程发送信号。
    if (!stat && await isProcessSessionEmpty(processSessionId)) return "missing";
    if (
      !stat
      || stat.processSessionId !== processSessionId
      || stat.processStartTime !== processStartTime
      || stat.processGroupId !== processGroupId
    ) {
      throw new Error(
        `终端持久进程身份无法核实，拒绝停止或删除: terminal_id=${this.session.id}, pid=${pid}`,
      );
    }
    return await terminateProcessTree({ pid, processSessionId, processStartTime });
  }

  capturePtyIdentity(isolatedPty) {
    if (!isolatedPty) return false;
    const pid = isolatedPty.pid ?? this.session.osPid;
    const identity = isolatedPty.processIdentity;
    const group = identity?.processGroupId ?? this.session.processGroupId ?? pid;
    const session = identity?.processSessionId ?? this.session.processSessionId
      ?? (process.platform === "linux" ? (isolatedPty.tty ? isolatedPty.workerPid : pid) : null);
    const started = identity?.processStartTime ?? this.session.processStartTime;
    const changed = this.session.osPid !== pid || this.session.processGroupId !== group
      || this.session.processSessionId !== session || this.session.processStartTime !== started;
    this.session.osPid = pid;
    this.session.processGroupId = group;
    this.session.processSessionId = session;
    this.session.processStartTime = started;
    return changed;
  }

  async failStartup(error, { notCreated = false } = {}) {
    const pty = this.ptyProcess;
    const { status, endedAt } = this.session;
    this.capturePtyIdentity(pty);
    this.session.markReconciliationStatus("unknown");
    this.session.releaseReason = "terminal_startup_failed";
    try {
      if (pty?.pid) {
        const failures = [];
        try {
          await this.session.manager.persist();
        } catch (persistError) {
          failures.push(persistError);
        }
        try {
          await this.session.dispose();
        } catch (stopError) {
          failures.push(stopError);
        }
        if (failures.length > 0) {
          throw failures.length === 1 ? failures[0]
            : new AggregateError(failures, `终端启动失败后的落盘和停止均失败: terminal_id=${this.session.id}`);
        }
      } else if (!notCreated && !error.creationSettled) {
        await this.session.manager.persist();
        throw error;
      }
      this.ptyProcess = null;
      this.session.status = notCreated ? "deleted" : "terminated";
      this.session.endedAt = nowIso();
      this.session.markReconciliationStatus("verified");
      if (notCreated) this.session.releaseReason = "terminal_creation_not_dispatched";
      await this.session.manager.persist();
    } catch (cleanupError) {
      if (cleanupError === error) throw error;
      this.session.status = status;
      this.session.endedAt = endedAt;
      this.session.releaseReason = "terminal_startup_failed";
      this.session.markReconciliationStatus("unknown");
      const failure = new AggregateError([error, cleanupError], `终端启动失败且清理未完成: terminal_id=${this.session.id}`, { cause: error });
      throw recordTerminalFailure(failure, "[terminal-session] 启动失败清理未完成", cleanupError);
    }
    error.creationReceipt = {
      resource_id: this.session.id, workspace_id: this.session.workspaceId,
      owner_revision: this.session.transportOwnerRevision,
      ...(notCreated ? { outcome: "not_created" } : { outcome: "failed", resource: this.session.snapshot() }),
    };
    throw error;
  }
}
