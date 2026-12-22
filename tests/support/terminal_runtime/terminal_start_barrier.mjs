// 测试专用就绪回执屏障：保留真实PTY，仅延迟向Session交付原就绪结果。
import { appendFile, readFile, rename, writeFile } from "node:fs/promises";
import { appendFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

if (path.basename(process.argv[1] || "") === "entry.js") {
  const controlRoot = process.env.BACKYARD_TEST_TERMINAL_CONTROL;
  const entry = pathToFileURL(process.argv[1]);
  const { IsolatedPtyProcess } = await import(new URL("./processes/isolatedPtyProcess.js", entry));

  async function readControl(name) {
    try {
      return await readFile(path.join(controlRoot, name), "utf8");
    } catch (error) {
      if (error.code === "ENOENT") return null;
      throw error;
    }
  }

  const start = IsolatedPtyProcess.prototype.start;
  IsolatedPtyProcess.prototype.start = async function (options) {
    await start.call(this, options);
    const terminate = this.process.terminate;
    this.process.terminate = () => {
      appendFileSync(path.join(controlRoot, "shutdowns.jsonl"), `${JSON.stringify({ pid: this.pid })}\n`);
      return terminate();
    };
    const identity = this.processIdentity;
    await appendFile(path.join(controlRoot, "starts.jsonl"), `${JSON.stringify({ ...identity, worker_pid: this.workerPid })}\n`);
    if (!options.args.some((arg) => arg.includes("gated-terminal-start"))) return;
    await writeFile(path.join(controlRoot, "arrived.pending"), JSON.stringify({ ...identity, worker_pid: this.workerPid }));
    await rename(path.join(controlRoot, "arrived.pending"), path.join(controlRoot, "arrived.json"));
    let fatalTriggered = false;
    while (await readControl("release") === null) {
      const fatal = await readControl("fatal");
      if (fatal && !fatalTriggered) {
        fatalTriggered = true;
        const failure = new Error(`terminal-test-fatal-${fatal}`);
        if (fatal === "exception") setTimeout(() => { throw failure; }, 0);
        else void Promise.reject(failure);
      }
      await delay(10);
    }
    return;
  };
}
