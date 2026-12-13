import { fork } from "node:child_process";

const WORKER_START_TIMEOUT_MS = 10_000;
// TODO（5.4）：实测大 /proc 扫描会耗尽此宽限并丢失停止证明；统一总截止时间与未知接管后再收口。
const WORKER_SHUTDOWN_GRACE_MS = 3_000;
const WORKER_EXIT_CONFIRMATION_TIMEOUT_MS = 3_000;

function workerPath() {
  return new URL("./ptyWorker.js", import.meta.url);
}

export class IsolatedPtyProcess {
  constructor() {
    /** @type {import("node:child_process").ChildProcess|null} 持有PTY的隔离Node进程，不是PTY执行根。 */
    this.workerProcess = null;
    /** @type {number|null} worker原生创建消息中的PTY执行根PID；就绪前也保留原身份。 */
    this.pid = null;
    /** @type {import("@boxteam/plugin-sdk/process-lifecycle").ProcessStat|null|undefined} 原Worker读取的创建身份；undefined表示尚未交付，null表示平台没有该元数据。 */
    this.processIdentity = undefined;
    /** @type {string|null} 只记录本次就绪前 PTY 退出的正式进程树清理结果。 */
    this.startupCleanupResult = null;
    /** @type {Promise<void>|null} 唯一在途宿主关闭任务，失败结算后允许原入口重试。 */
    this.shutdownPromise = null;
    this.ptyOutputHandlers = new Set();
    this.exitObservationHandlers = new Set();
    /** @type {"created"|"starting"|"running"|"stopping"|"exited"} worker生命周期，不是终端业务状态。 */
    this.workerState = "created";
    // 仅表示宿主主动安排worker退出，启动失败也可置为true。
    this.workerShutdownExpected = false;
    // PTY退出消息与worker退出事件共用一次交付；不表示OS进程树已核实回收。
    this.exitObservationEmitted = false;
  }

  /** 隔离Node进程的PID，与pid中的PTY执行根分开。 */
  get workerPid() {
    return this.workerProcess?.pid ?? null;
  }

  onData(handler) {
    this.ptyOutputHandlers.add(handler);
    return { dispose: () => this.ptyOutputHandlers.delete(handler) };
  }

  onExit(handler) {
    this.exitObservationHandlers.add(handler);
    return { dispose: () => this.exitObservationHandlers.delete(handler) };
  }

  async start({ command, args, options }) {
    if (this.workerState !== "created") {
      throw new Error(`隔离 PTY Worker 状态不允许启动: state=${this.workerState}`);
    }
    this.workerState = "starting";
    const workerProcess = fork(workerPath(), [], {
      windowsHide: true,
      stdio: ["ignore", "ignore", "ignore", "ipc"],
    });
    this.workerProcess = workerProcess;
    const ptyReadyPromise = new Promise((resolve, reject) => {
      let readySettled = false;
      let readyReceived = false;
      const timeout = setTimeout(() => {
        failStart(new Error(`隔离 PTY Worker 启动超时: worker_pid=${workerProcess.pid}`));
      }, WORKER_START_TIMEOUT_MS);

      const completeStart = (value) => {
        if (readySettled) {
          return;
        }
        readySettled = true;
        readyReceived = true;
        clearTimeout(timeout);
        this.workerState = "running";
        resolve(value);
      };
      const failStart = (error) => {
        if (readySettled) {
          return;
        }
        readySettled = true;
        clearTimeout(timeout);
        this.workerShutdownExpected = true;
        if (this.workerState !== "exited") {
          this.workerState = "stopping";
          try {
            workerProcess.kill("SIGTERM");
          } catch (cleanupError) {
            reject(new AggregateError(
              [error, cleanupError],
              `隔离 PTY Worker 启动失败且停止请求失败: worker_pid=${workerProcess.pid}`,
            ));
            return;
          }
        }
        reject(error);
      };

      workerProcess.on("message", (message) => {
        if (!message || typeof message !== "object") {
          return;
        }
        if (message.type === "spawned") {
          // 启动已失败也保留同一Worker首次迟到的身份，不能因此恢复就绪。
          if (readySettled && (readyReceived || this.workerState === "exited" || this.pid !== null)) return;
          if (!Number.isSafeInteger(message.pid) || message.pid <= 0 || this.pid !== null) {
            failStart(new Error("隔离 PTY Worker 原生创建身份非法或重复"));
            return;
          }
          this.pid = message.pid;
          return;
        }
        if (message.type === "ready") {
          if (readySettled) return;
          if (this.pid === null || message.pid !== this.pid) {
            failStart(new Error("隔离 PTY Worker 就绪身份与原生创建不一致"));
            return;
          }
          if (this.processIdentity === undefined) {
            failStart(new Error("隔离 PTY Worker 尚未交付原生进程身份"));
            return;
          }
          completeStart({ pid: this.pid });
          return;
        }
        if (message.type === "processIdentity") {
          if (this.workerState === "exited" || this.processIdentity !== undefined) return;
          if (this.pid === null || message.pid !== this.pid || (
            message.identity !== null && message.identity?.pid !== this.pid
          )) {
            failStart(new Error("隔离 PTY Worker 原生进程身份与创建PID不一致"));
            return;
          }
          this.processIdentity = message.identity;
          return;
        }
        if (message.type === "output") {
          try {
            for (const handler of this.ptyOutputHandlers) {
              handler(message.data, message.cols, message.rows);
            }
          } finally {
            if (workerProcess.connected) {
              // 单个IPC输出包已结束宿主分发，仅释放worker读取背压，不表示UI已显示或模型已消费。
              workerProcess.send({ type: "ack", messageId: message.messageId });
            }
          }
          return;
        }
        if (message.type === "exit") {
          this._emitExit({
            exitCode: message.exitCode,
            signal: message.signal,
            workerExit: false,
            cleanupResult: message.cleanupResult,
            error: message.error ? new Error(message.error) : undefined,
          });
          return;
        }
        if (message.type === "startupError" || message.type === "stopped") {
          if (!readyReceived && this.pid !== null && message.pid === this.pid) {
            this.startupCleanupResult = message.cleanupResult ?? null;
          }
          if (readySettled || message.type === "stopped") return;
          failStart(new Error(`隔离 PTY Worker 错误: ${message.message}`));
          return;
        }
        if (message.type === "error") {
          const error = new Error(`隔离 PTY Worker 错误: ${message.message}`);
          if (!readyReceived) {
            failStart(error);
          } else {
            this._emitExit({ exitCode: null, signal: 0, workerExit: true, error });
            this.workerState = "stopping";
            workerProcess.kill("SIGKILL");
          }
        }
      });

      workerProcess.once("error", (error) => {
        if (!readyReceived) {
          failStart(error);
        } else {
          this._emitExit({ exitCode: null, signal: 0, workerExit: true, error });
          this.workerState = "stopping";
          workerProcess.kill("SIGKILL");
        }
      });
      workerProcess.once("exit", (code, signal) => {
        this.workerState = "exited";
        if (!readyReceived) {
          failStart(
            new Error(
              `隔离 PTY Worker 在终端就绪前退出: code=${code}, signal=${signal}`,
            ),
          );
          return;
        }
        this._emitExit({
          exitCode: code ?? null,
          signal: signal ?? 0,
          workerExit: !this.workerShutdownExpected,
        });
      });

      // 首条IPC发送也属于启动；同步失败必须结束同一就绪Promise并清除计时器。
      try {
        workerProcess.send({ type: "start", command, args, options });
      } catch (error) {
        failStart(error);
      }
    });

    return await ptyReadyPromise;
  }

  write(data) {
    this._send({ type: "input", data });
  }

  resize(cols, rows) {
    this._send({ type: "resize", cols, rows });
  }

  async shutdown({ terminatePty = true } = {}) {
    if (this.shutdownPromise) return await this.shutdownPromise;
    const workerProcess = this.workerProcess;
    if (!workerProcess || this.workerState === "exited") {
      return;
    }
    this.workerShutdownExpected = true;
    this.workerState = "stopping";
    const shutdown = new Promise((resolve, reject) => {
      let exitConfirmationTimeout;
      const cleanup = () => {
        clearTimeout(forceKillTimeout);
        clearTimeout(exitConfirmationTimeout);
        workerProcess.removeListener("exit", onExit);
      };
      const onExit = () => {
        cleanup();
        resolve();
      };
      const fail = (error) => {
        cleanup();
        reject(error);
      };
      const forceKillTimeout = setTimeout(() => {
        // 信号已发送不代表进程已退出；强杀后仍须有界等待exit确认。
        exitConfirmationTimeout = setTimeout(() => {
          fail(new Error(`隔离 PTY Worker 退出未确认: worker_pid=${workerProcess.pid}`));
        }, WORKER_EXIT_CONFIRMATION_TIMEOUT_MS);
        try {
          workerProcess.kill("SIGKILL");
        } catch (error) {
          fail(error);
        }
      }, WORKER_SHUTDOWN_GRACE_MS);
      workerProcess.once("exit", onExit);
      try {
        workerProcess.send({ type: "shutdown", terminatePty });
      } catch (error) {
        fail(error);
      }
    });
    this.shutdownPromise = shutdown;
    try {
      await shutdown;
    } finally {
      if (this.shutdownPromise === shutdown) this.shutdownPromise = null;
    }
  }

  _send(message) {
    if (!this.workerProcess || this.workerState !== "running") {
      throw new Error(`隔离 PTY Worker 未运行: state=${this.workerState}`);
    }
    this.workerProcess.send(message);
  }

  /**
   * 首次退出观察可来自PTY消息或worker事件；异常worker退出时，退出码与信号属于worker。
   * @param {{exitCode: number|null, signal: number|string, workerExit: boolean, cleanupResult?: string, error?: Error}} event
   */
  _emitExit(event) {
    if (this.exitObservationEmitted) {
      return;
    }
    this.exitObservationEmitted = true;
    for (const handler of this.exitObservationHandlers) {
      handler(event);
    }
  }
}
