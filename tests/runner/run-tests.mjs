import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { parse, printParseErrorCode } from "jsonc-parser";
import { beginPerformance, collectionOptions, finishPerformance, tee } from "./performance.mjs";

const projectRoot = path.resolve(process.env.BACKYARD_PROJECT_ROOT ?? process.cwd());
const matrixPath = path.join(projectRoot, "tests", "runner", "matrix.jsonc");

// 套件默认上限：无界增长的用例必须先撞上限失败，而不是把整机内存吃到 OOM。
// 实测最慢套件 unit-python（4825 用例）约 24:20、峰值 683MB，故默认超时留约 3.7 倍余量。
const defaultTimeoutMs = 90 * 60 * 1000;
const timeoutGraceMs = 30 * 1000;
const defaultDataLimitKb = 8 * 1024 * 1024;
const isWindows = process.platform === "win32";
const isPosix = !isWindows;

function validateSuite(suite) {
  if (!suite || typeof suite !== "object") throw new Error("测试 suite 必须是对象");
  if (typeof suite.id !== "string" || !suite.id) throw new Error("测试 suite 缺少 id");
  if (typeof suite.enabled !== "boolean") {
    throw new Error(`测试 suite ${suite.id} 缺少 enabled`);
  }
  if (suite.enabled && (!Array.isArray(suite.command) || suite.command.length === 0)) {
    throw new Error(`已启用测试 suite ${suite.id} 缺少 command`);
  }
  if (suite.command?.some((arg) => /^--(?:upstream|live-tool-tests|live-voice-tests|model-stream-mode)(?:=|$)/.test(arg))) {
    throw new Error(`测试 suite ${suite.id} 禁止预设上游模式，须由本次命令选择 --upstream`);
  }
  if (suite.timeoutMs !== undefined && (!Number.isInteger(suite.timeoutMs) || suite.timeoutMs <= 0)) {
    throw new Error(`测试 suite ${suite.id} 的 timeoutMs 必须是正整数`);
  }
  if (suite.dataLimitKb !== undefined && (!Number.isInteger(suite.dataLimitKb) || suite.dataLimitKb <= 0)) {
    throw new Error(`测试 suite ${suite.id} 的 dataLimitKb 必须是正整数`);
  }
  collectionOptions(suite);
}

// 用 ulimit -d 限定数据段：harness 一旦无界增长就立刻 MemoryExhaustion 退出，
// 不再把整机内存吃满；exec 保证退出码与信号语义不变。
function buildSuiteCommand(suite, dataLimitKb, timeoutMs) {
  if (isWindows) {
    return [
      "uv",
      "run",
      "--no-sync",
      "--",
      "python",
      "-I", "-m", "backyard_process_runtime",
      "--runtime-root", projectRoot,
      "--memory-limit-kb",
      String(dataLimitKb),
      "--timeout-seconds", String(timeoutMs / 1000),
      "--",
      ...suite.command,
    ];
  }
  return [
    "bash",
    "-c",
    'ulimit -d "$1" || exit 97; shift; exec "$@"',
    "bash",
    String(dataLimitKb),
    ...suite.command,
  ];
}

function isProcessRunning(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error?.code === "ESRCH") return false;
    throw error;
  }
}

function killWindowsProcessTree(pid, force) {
  if (!isProcessRunning(pid)) return;
  const command = ["taskkill", "/T", ...(force ? ["/F"] : []), "/PID", String(pid)];
  const result = Bun.spawnSync(command, {
    cwd: projectRoot,
    env: { ...process.env },
    stdout: "pipe",
    stderr: "pipe",
  });
  if (result.exitCode === 0 && result.signalCode === null) return;
  if (!isProcessRunning(pid)) return;
  const stdout = new TextDecoder().decode(result.stdout).trim();
  const stderr = new TextDecoder().decode(result.stderr).trim();
  throw new Error(
    `无法清理 Windows 测试进程树: ${command.join(" ")} ` +
      `exit=${String(result.exitCode)} signal=${result.signalCode ?? "none"}` +
      `${stdout ? `\n${stdout}` : ""}${stderr ? `\n${stderr}` : ""}`,
  );
}

// Windows 由共享Job Object helper回收suite后代；taskkill负责终止监督器进程树。
function terminateSuiteProcesses(pid, signal) {
  if (isWindows) {
    killWindowsProcessTree(pid, signal === "SIGKILL");
    return;
  }
  try {
    process.kill(-pid, signal);
  } catch (error) {
    if (error?.code === "ESRCH") return;
    throw error;
  }
}

async function loadMatrix() {
  const errors = [];
  const source = await readFile(matrixPath, "utf8");
  const matrix = parse(source, errors, { allowTrailingComma: true });
  if (errors.length > 0) {
    const details = errors
      .map((error) => `${printParseErrorCode(error.error)}@${error.offset}`)
      .join(", ");
    throw new Error(`测试矩阵 JSONC 无效: ${details}`);
  }
  if (matrix?.schemaVersion !== 1 || !Array.isArray(matrix.suites)) {
    throw new Error("测试矩阵必须包含 schemaVersion=1 和 suites 数组");
  }
  matrix.suites.forEach(validateSuite);
  return matrix;
}

function parseArguments(args) {
  let listCount = 0;
  let suiteCount = 0;
  let suiteId = null;
  let upstream;
  const collection = {};
  const options = { "--perf": "mode", "--perf-tool": "tool", "--perf-interval-ms": "sample_interval_ms", "--perf-limit-bytes": "sample_limit_bytes" };
  for (const argument of args) {
    const [flag, value] = argument.split("=", 2);
    if (flag === "--upstream") {
      if (upstream !== undefined || !/^--upstream=(replay|record|live)$/.test(argument)) {
        throw new Error("--upstream=replay|record|live 只能指定一次");
      }
      upstream = value;
    } else if (flag in options) {
      const key = options[flag];
      if (value === undefined || key in collection) throw new Error(`${flag} 需要唯一的值`);
      collection[key] = ["mode", "tool"].includes(key) ? value : Number(value);
    } else if (argument === "--list") {
      listCount += 1;
    } else if (argument === "--all") {
      throw new Error("不支持 --all；必须使用 --suite=<id> 选择单个测试套件");
    } else if (argument === "--suite") {
      throw new Error("--suite 缺少值；必须使用 --suite=<id>");
    } else if (argument.startsWith("--suite=")) {
      suiteCount += 1;
      suiteId = argument.slice("--suite=".length);
    } else {
      throw new Error(`未知参数: ${argument}`);
    }
  }
  if (listCount > 1) throw new Error("--list 不能重复");
  if (suiteCount > 1) throw new Error("--suite 不能重复");
  if (listCount > 0 && suiteCount > 0) throw new Error("--list 与 --suite 不能同时使用");
  if (listCount === 1) return { mode: "list" };
  if (suiteCount === 0) throw new Error("必须使用 --suite=<id> 选择测试套件；使用 --list 查看列表");
  if (!suiteId.trim()) throw new Error("--suite 的值不能为空");
  if (suiteId === "all") throw new Error("不支持 --suite=all；必须选择单个测试套件");
  return { mode: "suite", suiteId, collection, upstream };
}

function unmetPrerequisites(suite) {
  return (suite.requiredEnvironment ?? []).filter((name) => {
    // 旧 MCP 套件曾把模型密钥列为整组前提。其它环境前提仍由矩阵检查。
    if (name === "CCTQ_API_KEY" && suite.command.includes("pytest")) return false;
    const value = process.env[name];
    return !value || value === "0";
  });
}

async function runSuite(suite, overrides, upstream) {
  if (!suite.enabled) {
    process.stdout.write(`${JSON.stringify({ suite: suite.id, status: "skipped", reason: suite.todo })}\n`);
    return 0;
  }
  const missing = unmetPrerequisites(suite);
  if (missing.length > 0) {
    process.stdout.write(
      `${JSON.stringify({ suite: suite.id, status: "UNMET_PREREQUISITE", missing })}\n`,
    );
    return 2;
  }
  const collection = collectionOptions(suite, overrides);
  const isPytest = suite.command.includes("pytest");
  if (!isPytest && upstream && upstream !== "replay") {
    throw new Error(`测试 suite ${suite.id} 不支持真实上游`);
  }
  if (isPytest && upstream) suite.command.push(`--upstream=${upstream}`);
  if (suite.command[0] === "bun") suite.command.splice(1, 0, "--no-env-file");
  // Bun 外层命令可能已经读过根 .env。编译器、报告器和采样器不继承模型账号。
  const credentials = {};
  for (const name of Object.keys(process.env)) {
    if (/_(API_KEY|AUTH_TOKEN|ACCESS_TOKEN)$/.test(name) ||
        ["CODEX_HOME", "CHATGPT_TOKEN_DIR", "CHATGPT_AUTH_FILE", "BACKYARD_HOME"].includes(name)) {
      if (isPytest && (upstream === "record" || upstream === "live")) credentials[name] = process.env[name];
      delete process.env[name];
    }
  }
  // Bun 默认 spawn 环境可能保留启动时的凭据。给所有子进程显式传入清理后的副本。
  const environment = { ...process.env };
  const prepared = Bun.spawnSync(buildSuiteCommand({ command: [
    process.env.NODE_BIN ?? "node", path.join(projectRoot, "sdk/node/build.mjs"),
  ] }, suite.dataLimitKb ?? defaultDataLimitKb, 60_000), {
    cwd: projectRoot, env: environment, stdout: "inherit", stderr: "inherit", timeout: 60_000,
  });
  if (prepared.exitCode !== 0 || prepared.signalCode) {
    throw new Error(`测试 SDK 构建失败: exit=${prepared.exitCode} signal=${prepared.signalCode ?? "none"}`);
  }
  const timeoutMs = suite.timeoutMs ?? defaultTimeoutMs;
  const run = await beginPerformance(projectRoot, suite, collection);
  process.stdout.write(`性能运行: ${run.directory}\n`);
  const command = buildSuiteCommand(suite, suite.dataLimitKb ?? defaultDataLimitKb, timeoutMs + timeoutGraceMs);
  const child = Bun.spawn(command, {
    cwd: projectRoot,
    env: {
      ...environment,
      ...credentials,
      BACKYARD_TEST_SUITE: suite.id,
      BACKYARD_TEST_RUN_ID: process.env.BACKYARD_TEST_RUN_ID ?? `${Date.now()}-${process.pid}`,
      ...run.env,
      BACKYARD_TEST_PREPARED_NODE_SDK_ROOT: projectRoot,
    },
    stdin: "inherit",
    stdout: "pipe",
    stderr: "pipe",
    detached: true,
  });
  const outputs = Promise.allSettled([tee(child.stdout, path.join(run.directory, "stdout.log"), process.stdout),
    tee(child.stderr, path.join(run.directory, "stderr.log"), process.stderr)]);
  // 独立于受测事件循环；采样器本身也沿用同一内存保护及进程回收入口。
  let sampler = null;
  let samplingError = null;
  let timedOut = false;
  let interrupted = false;
  let interruptKillTimer = null;
  // 首次中断给退出宽限，再次中断立即强杀；不能先退出runner而撤掉回收责任。
  const onInterrupt = () => {
    if (interrupted) {
      terminateSuiteProcesses(child.pid, "SIGKILL");
      return;
    }
    interrupted = true;
    clearTimeout(termTimer);
    terminateSuiteProcesses(child.pid, "SIGTERM");
    interruptKillTimer = setTimeout(
      () => terminateSuiteProcesses(child.pid, "SIGKILL"),
      timeoutGraceMs,
    );
  };
  const termTimer = setTimeout(() => {
    timedOut = true;
    terminateSuiteProcesses(child.pid, "SIGTERM");
  }, timeoutMs);
  const killTimer = setTimeout(
    () => terminateSuiteProcesses(child.pid, "SIGKILL"),
    timeoutMs + timeoutGraceMs,
  );
  process.on("SIGINT", onInterrupt);
  process.on("SIGTERM", onInterrupt);
  let exitCode;
  try {
    if (collection.mode !== "off") {
      try {
        sampler = Bun.spawn(buildSuiteCommand({ command: [
          "uv", "run", "--no-sync", "python", "-m", "tests.harness.performance.resources",
          "--pid", String(child.pid), "--directory", run.directory,
          "--interval-ms", String(collection.sample_interval_ms), "--limit-bytes", String(collection.sample_limit_bytes),
          "--max-seconds", String((timeoutMs + timeoutGraceMs) / 1000),
        ] }, 1024 * 1024, timeoutMs + timeoutGraceMs), {
          cwd: projectRoot, env: environment, stdout: "inherit", stderr: "inherit", detached: true,
        });
      } catch (error) {
        samplingError = error;
      }
    }
    exitCode = await child.exited;
  } finally {
    clearTimeout(termTimer);
    clearTimeout(killTimer);
    clearTimeout(interruptKillTimer);
    process.off("SIGINT", onInterrupt);
    process.off("SIGTERM", onInterrupt);
    // POSIX根进程退出不等于进程组为空；Windows监督器关闭时由Job Object回收后代。
    if (isPosix) terminateSuiteProcesses(child.pid, "SIGKILL");
    if (sampler) {
      const stopTimer = setTimeout(() => terminateSuiteProcesses(sampler.pid, "SIGKILL"), 5000);
      try {
        try { await writeFile(path.join(run.directory, "stop-sampling"), "stop\n"); }
        catch (error) { samplingError = error; terminateSuiteProcesses(sampler.pid, "SIGKILL"); }
        await sampler.exited;
      } finally { clearTimeout(stopTimer); }
    }
  }
  const outputResults = await outputs;
  const infrastructureFailed = samplingError || (sampler && sampler.exitCode !== 0) || outputResults.some((item) => item.status === "rejected");
  if (samplingError) process.stderr.write(`性能采样失败: ${samplingError}\n`);
  for (const item of outputResults) if (item.status === "rejected") process.stderr.write(`性能输出失败: ${item.reason}\n`);
  await finishPerformance(projectRoot, run, { test_exit_code: exitCode, signal: child.signalCode,
    status: interrupted ? "interrupted" : timedOut ? "TIMEOUT" : exitCode === 0 ? "passed" : "failed",
    infrastructure_status: infrastructureFailed ? "failed" : "passed", timeout_ms: timeoutMs,
    data_limit_kb: suite.dataLimitKb ?? defaultDataLimitKb, supervised_command: command });
  const summary = Bun.spawnSync(["uv", "run", "--no-sync", "python", "-m", "tests.harness.performance.report", "summarize", run.directory],
    { cwd: projectRoot, env: environment, stdout: "inherit", stderr: "inherit", timeout: 30000 });
  process.stdout.write(`性能产物: ${run.directory}\n`);
  if (interrupted) return 130;
  if (timedOut) {
    process.stdout.write(
      `${JSON.stringify({ suite: suite.id, status: "TIMEOUT", timeoutMs, signal: child.signalCode })}\n`,
    );
    return 3;
  }
  return infrastructureFailed || summary.exitCode !== 0 ? (exitCode || 97) : exitCode;
}

const matrix = await loadMatrix();
const selection = parseArguments(process.argv.slice(2));
if (selection.mode === "list") {
  for (const suite of matrix.suites) {
    process.stdout.write(
      `${suite.id}\t${suite.layer}\t${suite.client ?? "system"}\t${suite.enabled ? "enabled" : "TODO"}\n`,
    );
  }
  process.exit(0);
}

const suite = matrix.suites.find((item) => item.id === selection.suiteId);
if (!suite) throw new Error(`测试矩阵中不存在 suite: ${selection.suiteId}`);
process.exit(await runSuite(suite, selection.collection, selection.upstream));
