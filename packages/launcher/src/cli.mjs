import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const SUPPORTED_COMMANDS = new Set([
  "start",
  "stop",
  "restart",
  "doctor",
  "config",
  "gateway",
  "installations",
]);

function resolvePackageVersion() {
  const launcherPackageMetadata = JSON.parse(
    readFileSync(new URL("../package.json", import.meta.url), "utf8"),
  );
  const packageVersion = launcherPackageMetadata.version?.trim();
  if (packageVersion) return packageVersion;
  const projectRoot = path.resolve(
    process.env.BOXTEAM_PROJECT_ROOT?.trim() || process.cwd(),
  );
  const projectPackagePath = path.join(projectRoot, "package.json");
  if (!existsSync(projectPackagePath)) {
    throw new Error(`无法解析 BoxTeam 版本，根 package.json 不存在: ${projectPackagePath}`);
  }
  const projectPackage = JSON.parse(
    readFileSync(projectPackagePath, "utf8"),
  );
  const version = projectPackage.version?.trim();
  if (!version) {
    throw new Error(`根 package.json 缺少有效 version: ${projectPackagePath}`);
  }
  return version;
}

let cachedPackageVersion = null;

function packageVersion() {
  cachedPackageVersion ??= resolvePackageVersion();
  return cachedPackageVersion;
}

export async function main(args, { onReady } = {}) {
  if (args.includes("--version") || args.includes("-v")) {
    process.stdout.write(`${packageVersion()}\n`);
    return;
  }
  const command = args[0]?.startsWith("-") ? "start" : (args[0] ?? "start");
  if (!SUPPORTED_COMMANDS.has(command)) throw new Error(`未知命令: ${command}`);
  const commandArgs = command === args[0] ? args.slice(1) : args;
  const manifestIndex = commandArgs.indexOf("--runtime-manifest");
  const environment = { ...process.env };
  if (manifestIndex !== -1) {
    const manifestPath = commandArgs[manifestIndex + 1];
    if (!manifestPath || manifestPath.startsWith("-")) {
      throw new Error("--runtime-manifest 必须提供路径");
    }
    environment.BOXTEAM_RUNTIME_MANIFEST = manifestPath;
  }
  const effectiveArgs =
    manifestIndex === -1
      ? commandArgs
      : commandArgs.filter(
          (_, index) => index !== manifestIndex && index !== manifestIndex + 1,
        );
  if (command === "start" || command === "restart") {
    const unknownArgs = effectiveArgs.filter(arg => arg !== "--no-open");
    if (unknownArgs.length) throw new Error(`未知 ${command} 参数: ${unknownArgs.join(", ")}`);
  }
  const { defaultBoxteamHome, initializeUserConfiguration } = await import(
    "./config-bootstrap.mjs"
  );
  const explicitManifest = environment.BOXTEAM_RUNTIME_MANIFEST?.trim();
  const { discoverRuntime, discoverNpmComponentRelease } = await import("./configuration/runtime-discovery.mjs");
  const installedNpm = !explicitManifest && (process.platform === "linux" || process.platform === "darwin");
  const boxteamHome = path.resolve(
    environment.BOXTEAM_HOME?.trim() ||
    defaultBoxteamHome(explicitManifest ? discoverRuntime({ environment }).distribution : "npm"),
  );
  environment.BOXTEAM_HOME = boxteamHome;
  if (command === "installations") {
    if (!["linux", "darwin"].includes(process.platform) || effectiveArgs.length !== 1 || effectiveArgs[0] !== "clean") {
      throw new Error("用法：boxteam installations clean（Linux / macOS npm 安装）");
    }
    const { cleanRuntimeInstallations } = await import("./configuration/component-installation.mjs");
    await cleanRuntimeInstallations(boxteamHome);
    process.stdout.write("已清理未使用的 npm 运行时安装资源。\n");
    return;
  }
  if (command === "stop") {
    const { stopLauncher } = await import("./stop.mjs");
    if (effectiveArgs.length > 0) {
      throw new Error(`未知 stop 参数: ${effectiveArgs.join(", ")}`);
    }
    const { processIsAlive, readNpmSwitch } = await import("./instance-lock.mjs");
    const switching = readNpmSwitch(boxteamHome);
    if (switching && processIsAlive(switching.pid)) throw new Error("本 Home 正在切换运行时代，请等待切换完成");
    const result = await stopLauncher({ boxteamHome });
    if (result.status === "not-running") {
      process.stdout.write("BoxTeam 未运行\n");
      return;
    }
    process.stdout.write(
      `BoxTeam 已停止: pid=${String(result.pid)} status=${result.status}\n`,
    );
    return;
  }
  let npmSelection;
  if (installedNpm) {
    const release = discoverNpmComponentRelease(packageVersion());
    const { preparedGeneration, prepareRuntimeGeneration } = await import("./configuration/component-installation.mjs");
    const selected = command === "doctor" ? await preparedGeneration(boxteamHome, release) :
      await prepareRuntimeGeneration({ boxteamHome, release, pin: true, onComponent(event) {
        process.stderr.write(`BoxTeam 组件 ${event.id}: ${event.reused ? "复用" : `下载 ${event.transferred} 字节`}\n`);
      } });
    const { readLauncherLock, processIsAlive } = await import("./instance-lock.mjs");
    const running = readLauncherLock(boxteamHome)?.value;
    npmSelection = { selected: release.version, prepared: selected ? release.version : null,
      running: running && processIsAlive(running.pid) ? running.version : null };
    if (selected === null) {
      if (effectiveArgs.some((arg) => arg !== "--json")) throw new Error("未知 doctor 参数");
      const detail = { ok: false, distribution: "npm", boxteam_home: boxteamHome, npm: npmSelection };
      process.stdout.write(effectiveArgs.includes("--json") ? JSON.stringify(detail, null, 2) + "\n" :
        `BoxTeam ${release.version} 尚未准备。当前运行版本：${npmSelection.running ?? "无"}。\n`);
      return;
    }
    environment.BOXTEAM_RUNTIME_MANIFEST = path.join(selected, "runtime-manifest.json");
    environment.BOXTEAM_NPM_ENTRY = fileURLToPath(new URL("../package.json", import.meta.url));
    const runtime = discoverRuntime({ environment });
    if (runtime.version !== release.version || runtime.distribution !== "npm") throw new Error("发布的运行时代与 npm 选择不一致");
    if (command !== "doctor") {
      if (typeof process.execve !== "function") throw new Error("BoxTeam npm 入口需要支持 execve 的 Node.js 22.17 或以上");
      process.execve(runtime.nodeExecutable, [runtime.nodeExecutable, path.join(selected, "launcher/bin/boxteam.mjs"),
        command, ...effectiveArgs], environment);
      throw new Error("未能进入已经准备的 BoxTeam 运行时代");
    }
  }
  const runtime = discoverRuntime({ environment });
  if (process.platform === "win32" && runtime.distribution === "standalone" &&
      (command === "start" || command === "restart" || command === "config")) {
    const { readWindowsTrial, windowsTrialPath } = await import("./configuration/windows-trial.mjs");
    const root = path.dirname(runtime.runtimeRoot);
    const trial = readWindowsTrial(root, command === "config" ? undefined : environment.BOXTEAM_WINDOWS_TRIAL_TOKEN);
    if (trial) {
      if (trial.boxteamHome !== boxteamHome || trial.to !== runtime.version) throw new Error("试启动 Home 或目标版本不匹配");
      environment.BOXTEAM_WINDOWS_INSTALLATION_TRIAL = windowsTrialPath(root);
    }
  }
  if (command === "doctor") {
    const { buildDoctorReport, printDoctorReport } = await import("./doctor.mjs");
    const invalidDoctorArgs = effectiveArgs.filter((arg) => arg !== "--json");
    if (invalidDoctorArgs.length > 0) {
      throw new Error(`未知 doctor 参数: ${invalidDoctorArgs.join(", ")}`);
    }
    const report = await buildDoctorReport({ runtime, boxteamHome });
    printDoctorReport(npmSelection ? { ...report, npm: npmSelection } : report, {
      json: effectiveArgs.includes("--json"),
    });
    return;
  }
  if (command === "restart") {
    if (environment.BOXTEAM_NPM_ENTRY && runtime.distribution === "npm") {
      const { switchNpmRuntime } = await import("./npm-switch.mjs");
      const url = await switchNpmRuntime(runtime, boxteamHome, environment);
      if (url) {
        process.stdout.write(`BoxTeam ${runtime.version} 已启用: ${url}\n`);
        onReady?.(url);
        if (!effectiveArgs.includes("--no-open")) {
          const { openGatewayClient } = await import("./gateway/client.mjs");
          await openGatewayClient({ runtime, environment, url, logger: { warning: message => process.stderr.write(`${message}\n`) } });
        }
        return;
      }
    } else {
      const { stopLauncher } = await import("./stop.mjs");
      const result = await stopLauncher({ boxteamHome });
      if (result.status !== "not-running") {
        process.stdout.write(
          `BoxTeam 旧实例已停止: pid=${String(result.pid)} status=${result.status}\n`,
        );
      }
    }
  }
  if (command === "gateway") {
    const { issueFederationToken } = await import("./federation-token.mjs");
    if (effectiveArgs[0] !== "issue-federation-token") {
      throw new Error("未知 gateway 子命令；当前支持 issue-federation-token");
    }
    const output = await issueFederationToken({
      runtime,
      environment: {
        ...environment,
        BOXTEAM_HOME: boxteamHome,
      },
      args: effectiveArgs.slice(1),
    });
    if (output) {
      process.stdout.write(`${output}\n`);
    }
    return;
  }
  if (command === "config") {
    if (
      effectiveArgs[0] !== "init" ||
      effectiveArgs.slice(1).some((arg) => arg !== "--force")
    ) {
      throw new Error("未知 config 参数；当前支持 init [--force]");
    }
    const { acquireLauncherInstance } = await import("./instance-lock.mjs");
    const instance = await acquireLauncherInstance({ boxteamHome, runtime });
    if (!instance.owned) throw new Error("本地服务正在启动或运行；请停止服务后再执行 config init");
    try {
      const bootstrap = await initializeUserConfiguration({
        runtime, environment: { ...environment, BOXTEAM_HOME: boxteamHome },
        args: effectiveArgs.includes("--force") ? ["--force"] : [],
      });
      if (bootstrap.output) process.stdout.write(`${bootstrap.output}\n`);
    } finally { instance.release(); }
    return;
  }
  const { acquireLauncherInstance } = await import("./instance-lock.mjs");
  const lock = await acquireLauncherInstance({ boxteamHome, runtime,
    npmEntry: environment.BOXTEAM_NPM_ENTRY, npmSwitchToken: environment.BOXTEAM_NPM_SWITCH_TOKEN });
  if (!lock.owned) {
    const { connectLauncher, openGatewayClient } = await import("./gateway/client.mjs");
    process.stdout.write(`正在连接已有本地服务: pid=${lock.value.pid} 来源=${lock.value.distribution}\n`);
    const connection = await connectLauncher({ boxteamHome, instance: lock.value });
    process.stdout.write(`BoxTeam 已连接: ${connection.url}\n`);
    onReady?.(connection.url);
    if (!effectiveArgs.includes("--no-open")) {
      await openGatewayClient({ runtime, environment: { ...environment, BOXTEAM_HOME: boxteamHome },
        url: connection.url, logger: { warning: message => process.stderr.write(`${message}\n`) } });
    }
    return;
  }
  let serviceLog = null;
  let gatewayLog = null;
  try {
    const applicationRequire = createRequire(path.join(runtime.applicationRoot, "package.json"));
    const [
      { openServiceLog, resolveServiceLogPath },
      { superviseGateway },
      { loadRuntimeLogContract, createRuntimeLogger, registerRuntimeLogSink },
      { runtimeLoggingControl, verifyRuntimeControlToken },
    ] = await Promise.all([
      import("./logging/service-log.mjs"),
      import("./gateway/supervisor.mjs"),
      import(pathToFileURL(applicationRequire.resolve("@boxteam/plugin-sdk/logging")).href),
      import(pathToFileURL(applicationRequire.resolve("@boxteam/plugin-sdk/control")).href),
    ]);
    const logContract = loadRuntimeLogContract();
    const logEnvironment = { ...environment, BOXTEAM_PROJECT_ROOT: runtime.applicationRoot };
    if (resolveServiceLogPath(boxteamHome, logEnvironment, logContract) === resolveServiceLogPath(boxteamHome, logEnvironment, logContract, "gateway")) {
      throw new Error("Launcher 显式日志路径不能占用 Gateway 日志文件");
    }
    serviceLog = await openServiceLog({ boxteamHome, contract: logContract, environment: logEnvironment });
    registerRuntimeLogSink(serviceLog);
    const launcherLogger = createRuntimeLogger("launcher", "launcher", serviceLog.stderr, logContract);
    if (environment.BOXTEAM_SERVICE_LOG_PATH?.trim()) {
      environment.BOXTEAM_SERVICE_LOG_PATH = serviceLog.path;
    }
    launcherLogger.info(`日志: ${serviceLog.path}`);
    const bootstrap = await initializeUserConfiguration({
      runtime,
      args: ["--gateway-startup"],
      environment: {
        ...environment,
        BOXTEAM_HOME: boxteamHome,
      },
    });
    if (bootstrap.output) {
      launcherLogger.info(`配置: ${bootstrap.output}`);
    }
    gatewayLog = await openServiceLog({ boxteamHome, contract: logContract, environment: logEnvironment, role: "gateway" });
    const exitCode = await superviseGateway({
      runtime,
      environment: bootstrap.environment,
      openBrowser: !effectiveArgs.includes("--no-open"),
      onReady,
      launcherInstance: lock.value,
      gatewayStdout: gatewayLog.stdout,
      gatewayStderr: gatewayLog.stderr,
      logger: launcherLogger,
      authorizeStop(payload) {
        const token = readFileSync(path.join(boxteamHome, "state", "gateway", "credentials", "local-token"), "utf8").trim();
        verifyRuntimeControlToken(payload.token, token);
        if (payload.pid !== lock.value.pid || payload.launcher_token !== lock.value.token) {
          throw new Error("停止请求的 Launcher 实例已变化");
        }
      },
      onRuntimeLogging(payload) {
        const token = readFileSync(path.join(boxteamHome, "state", "gateway", "credentials", "local-token"), "utf8").trim();
        return runtimeLoggingControl(payload, { service: "launcher", token, contract: logContract, logger: launcherLogger });
      },
    });
    process.exitCode = exitCode;
  } finally {
    try {
      try {
        await gatewayLog?.close();
      } finally {
        await serviceLog?.close();
      }
    } finally {
      lock.release();
    }
  }
}
