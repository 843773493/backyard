import { finished } from "node:stream/promises";
import { setTimeout as delay } from "node:timers/promises";
import { readProcessStat } from "@backyard/plugin-sdk/process-lifecycle";
import { loadPluginProcessRuntime } from "../../../processRuntime.js";

export class IsolatedPtyProcess {
  process = null;
  tty = true;
  processIdentity = null;
  shutdownPromise = null;
  outputHandler = null;
  exited = null;

  get pid() {
    return this.process?.pid ?? null;
  }

  get workerPid() {
    return this.process?.supervisorPid ?? null;
  }

  onData(handler) {
    this.outputHandler = handler;
  }

  onExit(handler) {
    if (this.exited) void this.exited.then(handler);
  }

  async start({ command, args, options, launch }) {
    const spawnOwned = await loadPluginProcessRuntime().catch(error => {
      throw Object.assign(error, { creationSettled: true });
    });
    const { cols, rows, cwd, env } = options;
    this.tty = launch?.tty ?? true;
    const child = await spawnOwned(launch?.argv ?? [command, ...args], {
      cwd, env: launch?.env ? { ...env, ...launch.env } : env,
      windowsVerbatimArguments: launch?.windowsVerbatimArguments,
      ...(this.tty ? { pty: { cols, rows }, stderr: "ignore" }
        : { requireProcessTree: process.platform === "linux" }),
    });
    this.process = child;
    this.cols = cols;
    this.rows = rows;
    // 两条管道独立解码，等待最后一个 UTF-8 片段交付后才发布退出状态。
    const streams = child.stderr ? [child.stdout, child.stderr] : [child.stdout];
    const drains = streams.map(stream => {
      stream.setEncoding("utf8");
      stream.on("data", data => this.outputHandler?.(data, this.cols, this.rows));
      return finished(stream, { writable: false, cleanup: true }).catch(error => {
        child.closeOwner();
        return error;
      });
    });
    let inputError;
    child.stdin.on("error", error => {
      if (error.code !== "EPIPE" && error.code !== "ECONNRESET") {
        inputError = error;
        child.closeOwner();
      }
    });
    this.exited = Promise.all([child.exited, ...drains]).then(([exit, ...errors]) => {
      child.closeOwner();
      child.stdin.destroy();
      return {
        exitCode: exit.code ?? null,
        signal: exit.signal ?? 0,
        cleanupResult: exit.error ? "cleanup_failed" : "terminated",
        error: exit.error ?? errors.find(Boolean) ?? inputError,
      };
    });
    const identity = await readProcessStat(child.pid);
    if (identity?.ppid === child.supervisorPid) this.processIdentity = identity;
  }

  write(data) {
    this.process.stdin.write(data);
  }

  resize(cols, rows) {
    if (this.tty) this.process.resize(cols, rows);
    this.cols = cols;
    this.rows = rows;
  }

  async shutdown() {
    if (!this.process) return;
    this.shutdownPromise ??= this.stop().catch(error => {
      this.shutdownPromise = null;
      throw error;
    });
    return await this.shutdownPromise;
  }

  async stop() {
    const child = this.process;
    try {
      child.terminate();
    } catch (cause) {
      throw new Error(`终端原生停止请求失败: pid=${child.pid}, code=${cause.code ?? "unknown"}`, { cause });
    }
    let outcome = await this.waitForExit(1000);
    let forced = false;
    if (!outcome) {
      forced = true;
      child.kill();
      outcome = await this.waitForExit(5000);
    }
    if (outcome?.cleanupResult !== "terminated") {
      throw outcome?.error ?? new Error(`PTY 实际退出未确认: pid=${child.pid}`);
    }
    return forced ? "force_killed" : "terminated";
  }

  async waitForExit(timeout) {
    const timer = new AbortController();
    try {
      return await Promise.race([this.exited, delay(timeout, null, { signal: timer.signal })]);
    } finally {
      timer.abort();
    }
  }
}
