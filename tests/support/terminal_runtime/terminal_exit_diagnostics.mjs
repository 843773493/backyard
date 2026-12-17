import { appendFileSync, existsSync, writeFileSync } from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { pathToFileURL } from "node:url";

// 只在真实 PTY 输出管道、原生停止回执与原诊断 writer 注入故障。
const control = process.env.BOXTEAM_TEST_TERMINAL_EXIT_CONTROL;
if (path.basename(process.argv[1] || "") === "entry.js") {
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
    await start.call(this, options);
    appendFileSync(path.join(control, "starts.jsonl"), JSON.stringify({ pid: this.pid }) + "\n");
    if (existsSync(path.join(control, "drop-exit-receipt"))) {
      this.exited = this.exited.then(outcome => ({
        ...outcome,
        cleanupResult: "cleanup_failed",
        error: new Error("受控原生退出回执缺失"),
      }));
    }
    const { terminate } = this.process;
    this.process.terminate = () => {
      if (existsSync(path.join(control, "fail-stop"))) {
        throw Object.assign(new Error(`受控首次停止失败: ${control}/private-stop`), { code: "EPERM" });
      }
      terminate();
    };
    const stream = this.process.stdout;
    const interval = setInterval(() => {
      if (!existsSync(path.join(control, "fail-output"))) return;
      clearInterval(interval);
      stream.destroy(new Error(`受控 PTY 输出失败: ${control}/private-pty`));
    }, 10);
    interval.unref();
    stream.once("close", () => clearInterval(interval));
  };
}
