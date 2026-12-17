// 原生 PTY 已启动后才注入就绪和停止回执故障，状态仍由 Terminal Manager 提交。
import { appendFile, readFile, rename, writeFile } from "node:fs/promises";
import { appendFileSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";

const controlRoot = process.env.BOXTEAM_TEST_TERMINAL_CONTROL;
// 原诊断writer制造真实ENOTDIR；观察日志尝试，不接管状态写入或资源结算。
if (path.basename(process.argv[1] || "") === "entry.js") {
  const write = process.stderr.write.bind(process.stderr);
  process.stderr.write = (chunk, ...args) => {
    if (typeof chunk === "string" && chunk.includes("[terminal-session]")) {
      appendFileSync(path.join(controlRoot, "diagnostics.jsonl"), `${JSON.stringify({ chunk })}\n`);
      if (existsSync(path.join(controlRoot, "fail-sink"))) {
        appendFileSync(path.join(controlRoot, "log-parent/diagnostic.log"), chunk);
      }
    }
    return write(chunk, ...args);
  };
  const entry = pathToFileURL(process.argv[1]);
  // 注入实际执行包中的同一模块，不能修改仓库副本却让安装包实例绕过故障屏障。
  const { IsolatedPtyProcess } = await import(new URL("./processes/isolatedPtyProcess.js", entry));
  const { readProcessStat } = await import(pathToFileURL(createRequire(entry).resolve("@boxteam/plugin-sdk/process-lifecycle")));
  const start = IsolatedPtyProcess.prototype.start;

  IsolatedPtyProcess.prototype.start = async function (options) {
    await start.call(this, options);
    const identity = this.processIdentity;
    if (!options.command.includes("gated-terminal-startup-cleanup")
        && !options.args.some(arg => arg.includes("gated-terminal-startup-cleanup"))) {
      await appendFile(path.join(controlRoot, "starts.jsonl"), `${JSON.stringify(identity)}\n`);
      return;
    }
    let workload;
    const deadline = performance.now() + 5000;
    while (performance.now() < deadline) {
      try {
        workload = JSON.parse(await readFile(path.join(controlRoot, "workload.json"), "utf8"));
        break;
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
        await delay(10);
      }
    }
    if (workload?.pid !== this.pid) throw new Error("真实 PTY 与工作负载身份不符");
    const observed = { root: identity, child: await readProcessStat(workload.child_pid), supervisor: await readProcessStat(this.workerPid) };
    await writeFile(path.join(controlRoot, "observed.pending"), JSON.stringify(observed));
    await rename(path.join(controlRoot, "observed.pending"), path.join(controlRoot, "observed.json"));
    const mode = await readFile(path.join(controlRoot, "mode"), "utf8");
    if (mode === "stop-fails") {
      const terminate = this.process.terminate;
      this.process.terminate = () => {
        this.process.terminate = terminate;
        throw Object.assign(new Error("测试屏障拒绝首次PTY停止"), { code: "EPERM" });
      };
    }
    if (mode === "stop-receipt") {
      const stop = this.stop.bind(this);
      this.stop = async () => {
        this.stop = stop;
        const db = new DatabaseSync(path.join(process.env.WORKSPACE_ROOT,
          ".boxteam/terminal-manager/terminals.sqlite"), { readOnly: true });
        const records = db.prepare("SELECT payload FROM terminal_records ORDER BY position").all();
        db.close();
        const state = { terminals: records.map(row => JSON.parse(row.payload)) };
        const pid = this.pid;
        await appendFile(path.join(controlRoot, "shutdown-observations.jsonl"), `${JSON.stringify({ pid, state })}\n`);
        const cleanupResult = await stop();
        await appendFile(path.join(controlRoot, "stop-receipts.jsonl"), `${JSON.stringify({ pid, cleanupResult })}\n`);
        if (existsSync(path.join(controlRoot, "drop-stop-proof"))) throw new Error("测试屏障丢弃原生停止回执");
        return cleanupResult;
      };
    }
    throw new Error("测试屏障：原生创建后、就绪交付前失败");
  };
}
