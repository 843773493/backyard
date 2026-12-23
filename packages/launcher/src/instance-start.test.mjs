import { expect, test } from "bun:test";
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import path from "node:path";
import { acquireLauncherInstance, readLauncherLock } from "./instance-lock.mjs";
import { connectLauncher } from "./gateway/client.mjs";
import { gatewaySupervisorControlAddress, requestGatewaySupervisorControl } from "./gateway/control-channel.mjs";

const project = process.cwd();
const output = path.resolve("out/tests/packages/launcher/src/instance-start");
const runId = randomUUID();
const workspace = path.join(output, "workspace", runId);
const artifacts = path.join(output, "artifacts", runId);
mkdirSync(workspace, { recursive: true });
mkdirSync(artifacts, { recursive: true });

// CLI、实例锁、控制Socket和日志真实运行；只替换Python初始化与Gateway子进程。
async function observeCli(cliUrl, home, manifestPath, events, gate, args) {
  const fs = await import("node:fs");
  const { default: net } = await import("node:net");
  const { EventEmitter } = await import("node:events");
  const { setTimeout: sleep } = await import("node:timers/promises");
  process.env.BACKYARD_HOME = home;
  process.env.BACKYARD_RUNTIME_MANIFEST = manifestPath;
  let gateway;
  // 控制 Socket 仍通过真实路径连接，测试的公开监听器使用系统分配的端口。
  const listen = net.Server.prototype.listen;
  net.Server.prototype.listen = function (target, ...args) {
    return listen.call(this, target?.port === 8014 ? { ...target, port: 0 } : target, ...args);
  };
  globalThis.fixtureRuntimeProcess = (command) => {
    if (command[2] === "configs.backyard") {
      fs.appendFileSync(events, command.includes("--gateway-startup") ? "initialize-for-gateway\n" : "initialize\n");
      return { async capture() { return { stdout: "fixture initialized" }; } };
    }
    if (command[2] !== "app.runtime.http_server") throw new Error(`意外的测试进程：${command[2]}`);
    fs.appendFileSync(events, "gateway\n");
    gateway = new EventEmitter();
    Object.assign(gateway, {
      pid: 17001, exitCode: null, signalCode: null, kill() { finish(); },
      exited: new Promise(resolve => gateway.once("exit", (code, signal) => resolve({ code, signal }))),
      closed: new Promise(resolve => gateway.once("close", (code, signal) => resolve({ code, signal }))),
    });
    gateway.stdout = new EventEmitter();
    gateway.stderr = new EventEmitter();
    gateway.stdin = { writableEnded: false, end() { this.writableEnded = true; finish(); } };
    return gateway;
  };
  function finish() {
    if (!gateway || gateway.exitCode !== null) return;
    gateway.exitCode = 0;
    gateway.emit("exit", 0, null);
    gateway.emit("close", 0, null);
  }
  process.on("message", finish);
  globalThis.fetch = async (_url, { signal }) => {
    fs.appendFileSync(events, "health\n");
    const deadline = performance.now() + 5000;
    while (!fs.existsSync(gate)) {
      if (performance.now() >= deadline) throw new Error("fixture readiness gate timed out");
      await sleep(10, undefined, { signal });
    }
    return Response.json({ data: { process_id: gateway.pid } });
  };
  try {
    const { main } = await import(cliUrl);
    await main(args);
  } catch (error) {
    console.error(error);
    process.exitCode = 1;
  } finally { process.disconnect(); }
}

const observer = path.join(artifacts, "observer.mjs");
writeFileSync(observer, `${observeCli.toString()}\nawait observeCli(...JSON.parse(process.argv[2]));\n`);

function fixture(name) {
  const root = path.join(workspace, name);
  const home = path.join(root, "home");
  const application = path.join(root, "application");
  mkdirSync(path.join(application, "node_modules/@backyard"), { recursive: true });
  symlinkSync(path.join(project, "sdk/node"), path.join(application, "node_modules/@backyard/plugin-sdk"), process.platform === "win32" ? "junction" : "dir");
  writeFileSync(path.join(application, "package.json"), '{"type":"module"}');
  const binding = path.join(application, "packages/process-runtime/bindings/node");
  mkdirSync(binding, { recursive: true });
  writeFileSync(path.join(binding, "process-runtime.mjs"), `
export const processSupervisorPath = () => null;
export const spawnOwnedProcess = (_, command) => globalThis.fixtureRuntimeProcess(command);
`);
  const config = path.join(root, "config.jsonc");
  writeFileSync(config, "{}");
  const manifest = { schema_version: 1, distribution: "npm", version: "1.2.3", python_executable: process.execPath,
    application_root: application, skill_resources: application, bundled_plugins: [],
    web_assets: null, chromium_executable: null, node: { source: "bundled", executable: process.execPath },
    config_resources: Object.fromEntries(["gateway_inline", "gateway_schema", "workspace_inline", "workspace_schema"].map(key => [key, config])) };
  const manifests = {};
  for (const [name, changes] of Object.entries({ npm: {}, standalone: { distribution: "standalone" }, other: { version: "2.0.0" } })) {
    manifests[name] = path.join(root, `${name}.json`);
    writeFileSync(manifests[name], JSON.stringify({ ...manifest, ...changes }));
  }
  return { root, home, manifests, events: path.join(root, "events"), gate: path.join(root, "ready") };
}

async function until(condition) {
  const deadline = performance.now() + 5000;
  while (!condition()) {
    if (performance.now() >= deadline) throw new Error("等待fixture事件超时");
    await Bun.sleep(10);
  }
}

for (const scenario of ["wait", "simultaneous", "startup-failure"]) test(`两个真实CLI共用Home：${scenario}`, async () => {
  const simultaneous = scenario === "simultaneous";
  const f = fixture(scenario);
  const children = [];
  function launch(name, args = ["--no-open"]) {
    const input = [new URL("./cli.mjs", import.meta.url).href, f.home, f.manifests[name], f.events, f.gate, args];
    const child = spawn("node", [observer, JSON.stringify(input)], { cwd: f.root, stdio: ["ignore", "pipe", "pipe", "ipc"] });
    const observed = { child, stdout: "", stderr: "", closed: null };
    child.stdout.on("data", chunk => { observed.stdout += chunk; });
    child.stderr.on("data", chunk => { observed.stderr += chunk; });
    observed.closed = new Promise((resolve, reject) => {
      child.once("error", reject);
      child.once("close", (code, signal) => {
        const index = children.indexOf(observed);
        writeFileSync(path.join(artifacts, `${index}-${name}.json`), JSON.stringify({ input, code, signal, stdout: observed.stdout, stderr: observed.stderr }, null, 2));
        resolve(code);
      });
    });
    children.push(observed);
    return observed;
  }
  try {
    launch("npm");
    if (simultaneous) launch("standalone");
    await until(() => existsSync(f.events) && readFileSync(f.events, "utf8").includes("health"));
    const owner = children.find(({ child }) => child.pid === readLauncherLock(f.home).value.pid);
    const identity = readFileSync(path.join(f.home, "state/launcher.lock"));
    const waiter = simultaneous ? children.find(child => child !== owner) : launch("standalone");
    await until(() => waiter.stdout.includes("正在连接已有本地服务"));
    expect(waiter.child.exitCode).toBeNull();
    expect(waiter.stdout).not.toContain("已连接");
    await expect(requestGatewaySupervisorControl({ address: gatewaySupervisorControlAddress(f.home), timeoutMs: 1000,
      payload: { operation: "connect", pid: owner.child.pid, launcher_token: "incorrect-token" } })).rejects.toThrow("身份不匹配");
    if (scenario === "startup-failure") {
      owner.child.send("finish before readiness");
      expect(await owner.closed).toBe(1);
      expect(await waiter.closed).toBe(1);
      expect(owner.stderr).toContain("Gateway 就绪前退出");
      expect(waiter.stderr).toMatch(/未就绪|已退出或被替换/);
      expect(readFileSync(f.events, "utf8").trim().split("\n")).toEqual(["initialize-for-gateway", "gateway", "health"]);
      expect(readLauncherLock(f.home)).toBeNull();
      return;
    }
    const rejected = launch("other");
    expect(await rejected.closed).toBe(1);
    expect(rejected.stderr).toContain("不兼容");
    expect(rejected.stderr).toContain("1.2.3");
    expect(rejected.stderr).toContain("2.0.0");
    const config = launch("npm", ["config", "init", "--force"]);
    expect(await config.closed).toBe(1);
    expect(config.stderr).toContain("停止服务后");
    const invalidRestart = launch("npm", ["restart", "--incorrect"]);
    expect(await invalidRestart.closed).toBe(1);
    expect(invalidRestart.stderr).toContain("未知 restart 参数");
    expect(owner.child.exitCode).toBeNull();
    expect(readFileSync(path.join(f.home, "state/launcher.lock"))).toEqual(identity);
    writeFileSync(f.gate, "ready");
    expect(await waiter.closed).toBe(0);
    expect(waiter.stdout).toContain("Backyard 已连接: http://127.0.0.1:8014");
    expect(owner.child.exitCode).toBeNull();
    expect(readFileSync(path.join(f.home, "state/launcher.lock"))).toEqual(identity);
    const connected = launch("npm");
    expect(await connected.closed).toBe(0);
    expect(readFileSync(f.events, "utf8").trim().split("\n")).toEqual(["initialize-for-gateway", "gateway", "health"]);
    owner.child.send("finish gateway");
    expect(await owner.closed).toBe(0);
    expect(readLauncherLock(f.home)).toBeNull();
    expect(owner.stderr).not.toMatch(/\[ERROR\]|uncaught|Traceback/i);
  } finally {
    for (const { child } of children) if (child.exitCode === null && child.signalCode === null) child.kill();
    await Promise.allSettled(children.map(child => child.closed));
  }
}, 15000);

test("并发准入只交付一个owner，版本冲突和损坏记录不改原锁", async () => {
  const home = path.join(workspace, "admission");
  const runtime = { version: "1.2.3", distribution: "npm", manifestPath: "/fixture/npm-manifest" };
  const instances = await Promise.all(Array.from({ length: 8 }, () => acquireLauncherInstance({ backyardHome: home, runtime })));
  const owner = instances.find(instance => instance.owned);
  try {
    expect(instances.filter(instance => instance.owned)).toHaveLength(1);
    expect(new Set(instances.map(instance => instance.value.token)).size).toBe(1);
    const original = readFileSync(owner.path);
    await expect(acquireLauncherInstance({ backyardHome: home, runtime: { ...runtime, version: "2.0.0" } })).rejects.toThrow("不兼容");
    expect(readFileSync(owner.path)).toEqual(original);
  } finally { owner.release(); }
  const lockPath = path.join(home, "state/launcher.lock");
  writeFileSync(lockPath, '{"pid":0}');
  await expect(acquireLauncherInstance({ backyardHome: home, runtime })).rejects.toThrow("原记录已保留");
  expect(readFileSync(lockPath, "utf8")).toBe('{"pid":0}');
  writeFileSync(path.join(artifacts, "admission.json"), JSON.stringify({ owners: instances.filter(instance => instance.owned).length, sharedToken: owner.value.token }));
});

test("等待已有实例有界超时，保留原锁；显式不同Home各有自己的owner", async () => {
  const runtime = { version: "1.2.3", distribution: "npm", manifestPath: "/fixture/manifest" };
  const home = path.join(workspace, "unavailable-control");
  const first = await acquireLauncherInstance({ backyardHome: home, runtime });
  const second = await acquireLauncherInstance({ backyardHome: `${home}-other`, runtime });
  try {
    expect(first.owned).toBe(true);
    expect(second.owned).toBe(true);
    const original = readFileSync(first.path);
    await expect(connectLauncher({ backyardHome: home, instance: first.value, timeoutMs: 25 })).rejects.toThrow("未完成启动");
    expect(readFileSync(first.path)).toEqual(original);
  } finally { first.release(); second.release(); }
});
