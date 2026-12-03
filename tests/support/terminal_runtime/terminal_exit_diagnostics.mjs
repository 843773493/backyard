import { appendFileSync, existsSync, writeFileSync } from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { pathToFileURL } from "node:url";

// 故障仅在原生退出、信号、真实Worker错误事件及诊断writer；不替换停止算法或状态。
const control = process.env.BOXTEAM_TEST_TERMINAL_EXIT_CONTROL;
if (path.basename(process.argv[1] || "") === "ptyWorker.js") {
  const exit = process.exit.bind(process);
  process.exit = code => {
    if (existsSync(path.join(control, "retain-worker"))) {
      appendFileSync(path.join(control, "worker-exit-attempts.jsonl"), JSON.stringify({ pid: process.pid, code }) + "\n");
      return;
    }
    exit(code);
  };
}
if (path.basename(process.argv[1] || "") === "backend.js") {
  process.on("unhandledRejection", reason => {
    // 只观察原致命处理器开始前的产品文件，不处理或改变拒绝。
    const db = new DatabaseSync(path.join(process.env.WORKSPACE_ROOT,
      ".boxteam/terminal-manager/terminals.sqlite"), { readOnly: true });
    const state = { terminals: db.prepare("SELECT payload FROM terminal_records ORDER BY position").all().map(row => JSON.parse(row.payload)) };
    db.close();
    writeFileSync(path.join(control, "before-fatal.json"), JSON.stringify({ message: reason.message, state }));
  });
  const write = process.stderr.write.bind(process.stderr);
  process.stderr.write = (chunk, ...args) => {
    if (typeof chunk === "string" && chunk.includes("[terminal-session]")) {
      appendFileSync(path.join(control, "attempts.jsonl"), JSON.stringify({ chunk }) + "\n");
      if (existsSync(path.join(control, "fail-sink"))) {
        appendFileSync(path.join(control, "log-parent/diagnostic.log"), chunk);
      }
    }
    return write(chunk, ...args);
  };
  const { IsolatedPtyProcess } = await import(new URL("./processes/isolatedPtyProcess.js", pathToFileURL(process.argv[1])));
  const start = IsolatedPtyProcess.prototype.start;
  IsolatedPtyProcess.prototype.start = async function (options) {
    const ready = await start.call(this, options);
    const worker = this.workerProcess;
    const killWorker = worker.kill.bind(worker);
    worker.kill = signal => {
      if (existsSync(path.join(control, "retain-worker"))) {
        appendFileSync(path.join(control, "worker-signal-attempts.jsonl"), JSON.stringify({ pid: worker.pid, signal }) + "\n");
        return false;
      }
      return killWorker(signal);
    };
    appendFileSync(path.join(control, "starts.jsonl"), JSON.stringify({ pid: ready.pid, worker_pid: worker.pid }) + "\n");
    const kill = process.kill.bind(process);
    let rejectedStop = false;
    process.kill = (pid, signal) => {
      if (!rejectedStop && pid === ready.pid && signal === "SIGTERM" && existsSync(path.join(control, "fail-stop"))) {
        rejectedStop = true;
        throw Object.assign(new Error(`受控首次停止失败: ${control}/private-stop`), { code: "EPERM" });
      }
      return kill(pid, signal);
    };
    const interval = setInterval(() => {
      if (!existsSync(path.join(control, "fail-worker"))) return;
      clearInterval(interval);
      worker.emit("error", new Error(`受控Worker I/O失败: ${control}/private-pty`));
    }, 10);
    interval.unref();
    return ready;
  };
}
