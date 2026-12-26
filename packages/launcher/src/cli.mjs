import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import { productEdition } from "./configuration/product-edition.mjs";

const SUPPORTED_COMMANDS = new Set([
  "start",
  "stop",
  "restart",
  "update",
  "doctor",
  "config",
  "gateway",
  "installations",
]);

let launcherPackageMetadata;

function packageMetadata() {
  return launcherPackageMetadata ??= JSON.parse(
    readFileSync(new URL("../package.json", import.meta.url), "utf8"),
  );
}

function resolvePackageVersion() {
  const packageVersion = packageMetadata().version?.trim();
  if (packageVersion) return packageVersion;
  const projectRoot = path.resolve(
    process.env.BACKYARD_PROJECT_ROOT?.trim() || process.cwd(),
  );
  const projectPackagePath = path.join(projectRoot, "package.json");
  if (!existsSync(projectPackagePath)) {
    throw new Error(`无法解析 Backyard 版本，根 package.json 不存在: ${projectPackagePath}`);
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
    const manifest = process.env.BACKYARD_RUNTIME_MANIFEST;
    const version = manifest ? (await import("./configuration/runtime-manifest.mjs")).loadRuntimeManifest(manifest).version : packageVersion();
    process.stdout.write(`${version}\n`);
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
    environment.BACKYARD_RUNTIME_MANIFEST = manifestPath;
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
  const { defaultBackyardHome, initializeUserConfiguration } = await import(
    "./config-bootstrap.mjs"
  );
  const explicitManifest = environment.BACKYARD_RUNTIME_MANIFEST?.trim();
  const { discoverRuntime, discoverNpmComponentRelease } = await import("./configuration/runtime-discovery.mjs");
  const explicitRuntime = explicitManifest ? discoverRuntime({ environment }) : null;
  const installedNpm = !explicitManifest;
  const edition = explicitRuntime?.edition ?? productEdition(packageMetadata().backyardEdition).id;
  const { cliName } = productEdition(edition);
  let installedHome = null;
  let windowsInstallationRoot;
  if (process.platform === "win32" && explicitRuntime?.distribution === "standalone") {
    const { readWindowsInstalledHome } = await import("./configuration/windows-trial.mjs");
    const generation = path.resolve(explicitRuntime.runtimeRoot, "..");
    if (path.basename(path.dirname(generation)) === "versions" && /^[a-f0-9]{64}$/.test(path.basename(generation))) {
      windowsInstallationRoot = path.resolve(generation, "../..");
      installedHome = readWindowsInstalledHome(windowsInstallationRoot);
      if (!installedHome) throw new Error("Windows 已安装运行时代缺少本机安装记录");
    }
  }
  const backyardHome = path.resolve(
    installedHome || environment.BACKYARD_HOME?.trim() || defaultBackyardHome(explicitRuntime?.distribution ?? "npm", undefined, edition),
  );
  environment.BACKYARD_HOME = backyardHome;
  if (command === "installations") {
    if (effectiveArgs.length !== 1 || effectiveArgs[0] !== "clean") {
      throw new Error(`用法：${cliName} installations clean`);
    }
    const { cleanRuntimeInstallations } = await import("./configuration/component-installation.mjs");
    await cleanRuntimeInstallations(backyardHome);
    process.stdout.write("已清理未使用的 npm 运行时安装资源。\n");
    return;
  }
  if (command === "stop") {
    const { stopLauncher } = await import("./stop.mjs");
    if (effectiveArgs.length > 0) {
      throw new Error(`未知 stop 参数: ${effectiveArgs.join(", ")}`);
    }
    const { processIsAlive, readNpmSwitch } = await import("./instance-lock.mjs");
    const switching = readNpmSwitch(backyardHome);
    if (switching && processIsAlive(switching.pid)) throw new Error("本 Home 正在切换运行时代，请等待切换完成");
    const result = await stopLauncher({ backyardHome });
    if (result.status === "not-running") {
      process.stdout.write("Backyard 未运行\n");
      return;
    }
    process.stdout.write(
      `Backyard 已停止: pid=${String(result.pid)} status=${result.status}\n`,
    );
    return;
  }
  let npmSelection;
  if (command === "update" && !installedNpm) throw new Error(`${cliName} update 仅适用于 Linux npm 渠道安装`);
  if (installedNpm) {
    const managedUpdate = command === "update" ? environment.BACKYARD_NPM_ENTRY : undefined;
    const entry = managedUpdate ?? fileURLToPath(new URL("../package.json", import.meta.url));
    const release = discoverNpmComponentRelease(managedUpdate ? JSON.parse(readFileSync(entry, "utf8")).version : packageVersion(), edition, entry);
    const { enabledNpmRelease, preparedGeneration, prepareRuntimeGeneration } =
      await import("./configuration/component-installation.mjs");
    if (command === "start" || command === "restart") {
      const { recoverNpmSwitch } = await import("./npm-switch.mjs");
      await recoverNpmSwitch(backyardHome, entry, release);
    }
    const enabled = release.channel ? await enabledNpmRelease(backyardHome, entry, release) : null;
    const selectedRelease = enabled ?? release;
    function onComponent(event) {
      process.stderr.write(`Backyard 组件 ${event.id}: ${event.reused ? "复用" : event.transferred ? `准备 npm 组件归档 ${event.transferred} 字节` : "使用已安装的 npm 组件"}\n`);
    }
    delete environment.BACKYARD_NPM_CHANNEL_FOLLOW;
    delete environment.BACKYARD_LINUX_NPM_UPDATE;
    if (release.channel && release.target === "linux-x64") {
      environment.BACKYARD_LINUX_NPM_UPDATE = "1";
      if (environment.BACKYARD_AUTO_UPDATE !== "0") environment.BACKYARD_NPM_CHANNEL_FOLLOW = "1";
    }
    if (command === "update") {
      if (effectiveArgs.length || release.target !== "linux-x64" || !release.channel) {
        throw new Error(`用法：${cliName} update（Linux npm 签名渠道安装）`);
      }
      const { updateNpmRuntime } = await import("./npm-switch.mjs");
      const result = await updateNpmRuntime({ backyardHome, entry, release, current: selectedRelease, environment, onComponent });
      process.stdout.write(JSON.stringify(result) + "\n");
      return;
    }
    const selected = command === "doctor" ? await preparedGeneration(backyardHome, selectedRelease) :
      await prepareRuntimeGeneration({ backyardHome, release: selectedRelease, pin: true, onComponent });
    const { readLauncherLock, processIsAlive } = await import("./instance-lock.mjs");
    const running = readLauncherLock(backyardHome)?.value;
    npmSelection = { selected: release.version, prepared: selected ? selectedRelease.version : null,
      enabled: enabled?.version ?? null, running: running && processIsAlive(running.pid) ? running.version : null };
    if (selected === null) {
      if (effectiveArgs.some((arg) => arg !== "--json")) throw new Error("未知 doctor 参数");
      const detail = { ok: false, distribution: "npm", backyard_home: backyardHome, npm: npmSelection };
      process.stdout.write(effectiveArgs.includes("--json") ? JSON.stringify(detail, null, 2) + "\n" :
        `Backyard ${release.version} 尚未准备。当前运行版本：${npmSelection.running ?? "无"}。\n`);
      return;
    }
    environment.BACKYARD_RUNTIME_MANIFEST = path.join(selected, "runtime-manifest.json");
    environment.BACKYARD_NPM_ENTRY = entry;
    const runtime = discoverRuntime({ environment });
    if (runtime.version !== selectedRelease.version || runtime.distribution !== "npm" || runtime.edition !== edition) {
      throw new Error("发布的运行时代与 npm 选择不一致");
    }
    if (command === "restart" && process.platform !== "win32") {
      const { switchNpmRuntime } = await import("./npm-switch.mjs");
      const url = await switchNpmRuntime(runtime, backyardHome, environment, { release });
      if (!url && running && processIsAlive(running.pid)) throw new Error("运行中的任务暂时阻止切换，请稍后重试");
      if (url) {
        process.stdout.write(`Backyard ${runtime.version} 已启用: ${url}\n`);
        onReady?.(url);
        if (!effectiveArgs.includes("--no-open")) {
          const { openGatewayClient } = await import("./gateway/client.mjs");
          await openGatewayClient({ runtime, environment, url, logger: { warning: message => process.stderr.write(`${message}\n`) } });
        }
        return;
      }
    }
    if (command !== "doctor" && process.platform !== "win32") {
      if (typeof process.execve !== "function") throw new Error("Backyard npm 入口需要支持 execve 的 Node.js 22.17 或以上");
      process.execve(runtime.nodeExecutable, [runtime.nodeExecutable, path.join(selected, "launcher/bin/bkyd.mjs"),
        command === "restart" ? "start" : command, ...effectiveArgs], environment);
      throw new Error("未能进入已经准备的 Backyard 运行时代");
    }
  }
  const runtime = explicitRuntime ?? discoverRuntime({ environment });
  if (command === "doctor") {
    const { buildDoctorReport, printDoctorReport } = await import("./doctor.mjs");
    const invalidDoctorArgs = effectiveArgs.filter((arg) => arg !== "--json");
    if (invalidDoctorArgs.length > 0) {
      throw new Error(`未知 doctor 参数: ${invalidDoctorArgs.join(", ")}`);
    }
    const report = await buildDoctorReport({ runtime, backyardHome });
    printDoctorReport(npmSelection ? { ...report, npm: npmSelection } : report, {
      json: effectiveArgs.includes("--json"),
    });
    return;
  }
  if (command === "restart") {
    const { stopLauncher } = await import("./stop.mjs");
    const result = await stopLauncher({ backyardHome });
    if (result.status !== "not-running") {
      process.stdout.write(
        `Backyard 旧实例已停止: pid=${String(result.pid)} status=${result.status}\n`,
      );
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
        BACKYARD_HOME: backyardHome,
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
    const instance = await acquireLauncherInstance({ backyardHome, runtime });
    if (!instance.owned) throw new Error("本地服务正在启动或运行；请停止服务后再执行 config init");
    try {
      const bootstrap = await initializeUserConfiguration({
        runtime, environment: { ...environment, BACKYARD_HOME: backyardHome },
        args: effectiveArgs.includes("--force") ? ["--force"] : [],
      });
      if (bootstrap.output) process.stdout.write(`${bootstrap.output}\n`);
    } finally { instance.release(); }
    return;
  }
  const { acquireLauncherInstance } = await import("./instance-lock.mjs");
  const lock = await acquireLauncherInstance({ backyardHome, runtime,
    npmEntry: environment.BACKYARD_NPM_ENTRY, npmSwitchToken: environment.BACKYARD_NPM_SWITCH_TOKEN });
  if (!lock.owned) {
    const { connectLauncher, openGatewayClient } = await import("./gateway/client.mjs");
    process.stdout.write(`正在连接已有本地服务: pid=${lock.value.pid} 来源=${lock.value.distribution}\n`);
    const connection = await connectLauncher({ backyardHome, instance: lock.value });
    process.stdout.write(`Backyard 已连接: ${connection.url}\n`);
    onReady?.(connection.url);
    if (!effectiveArgs.includes("--no-open")) {
      await openGatewayClient({ runtime, environment: { ...environment, BACKYARD_HOME: backyardHome },
        url: connection.url, logger: { warning: message => process.stderr.write(`${message}\n`) } });
    }
    return;
  }
  let serviceLog = null;
  let gatewayLog = null;
  let updates;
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
      import(pathToFileURL(applicationRequire.resolve("@backyard/plugin-sdk/logging")).href),
      import(pathToFileURL(applicationRequire.resolve("@backyard/plugin-sdk/control")).href),
    ]);
    const logContract = loadRuntimeLogContract();
    const logEnvironment = { ...environment, BACKYARD_PROJECT_ROOT: runtime.applicationRoot };
    if (resolveServiceLogPath(backyardHome, logEnvironment, logContract) === resolveServiceLogPath(backyardHome, logEnvironment, logContract, "gateway")) {
      throw new Error("Launcher 显式日志路径不能占用 Gateway 日志文件");
    }
    serviceLog = await openServiceLog({ backyardHome, contract: logContract, environment: logEnvironment });
    registerRuntimeLogSink(serviceLog);
    const launcherLogger = createRuntimeLogger("launcher", "launcher", serviceLog.stderr, logContract);
    if (environment.BACKYARD_SERVICE_LOG_PATH?.trim()) {
      environment.BACKYARD_SERVICE_LOG_PATH = serviceLog.path;
    }
    launcherLogger.info(`日志: ${serviceLog.path}`);
    const supportsUpdates = process.platform === "linux" && lock.value.npm_entry && environment.BACKYARD_LINUX_NPM_UPDATE === "1";
    const options = { backyardHome, runtime, environment, logger: launcherLogger, launcherInstance: lock.value };
    const token = () => readFileSync(path.join(backyardHome, "state/gateway/credentials/local-token"), "utf8").trim();
    function authorizeStop(payload) {
      verifyRuntimeControlToken(payload.token, token());
      if (payload.pid !== lock.value.pid || payload.launcher_token !== lock.value.token) {
        throw new Error("停止请求的 Launcher 实例已变化");
      }
    }
    let openBrowser = !effectiveArgs.includes("--no-open");
    const ready = url => {
      onReady?.(url);
      onReady = undefined;
    };
    const maintenance = async (onUpdate, trial) => {
      const { serveMaintenance } = await import("./gateway/maintenance.mjs");
      const { openGatewayBrowser } = await import("./gateway/client.mjs");
      return serveMaintenance({ ...options, authorizeStop, onUpdate, trial, onReady(url) {
        launcherLogger.error(`业务不可用，可从原地址打开软件更新：${url}`);
        ready(url);
        if (openBrowser) void openGatewayBrowser({ url, logger: launcherLogger });
        openBrowser = false;
      } });
    };
    let resumeMaintenance;
    if (supportsUpdates) {
      if (environment.BACKYARD_NPM_SWITCH_TOKEN) resumeMaintenance = environment.BACKYARD_NPM_RESUME_MAINTENANCE;
      delete environment.BACKYARD_NPM_RESUME_MAINTENANCE;
      const { npmUpdateService } = await import("./npm-switch.mjs");
      updates = npmUpdateService(options);
      const trial = environment.BACKYARD_NPM_TRIAL;
      if (trial && trial !== environment.BACKYARD_NPM_SWITCH_TOKEN) throw new Error("试启动事务身份不符");
      delete environment.BACKYARD_NPM_TRIAL;
      delete environment.BACKYARD_NPM_SWITCH_TOKEN;
      if (trial) {
        const outcome = await maintenance(async payload => ({
          ...await updates.execute(payload), backend_status: "starting",
        }), trial);
        if (outcome !== "retry") return;
      }
      updates.schedule();
    }
    while (true) {
      try {
        if (resumeMaintenance) {
          const failure = resumeMaintenance;
          resumeMaintenance = undefined;
          throw new Error(`更新失败，已恢复原维护入口。后台仍需重试：${failure}`);
        }
        const args = ["--gateway-startup"];
        if (windowsInstallationRoot) {
          const { readWindowsStartupCredentialSource } = await import("./configuration/windows-installation.mjs");
          const source = await readWindowsStartupCredentialSource(windowsInstallationRoot, runtime, backyardHome);
          if (source) args.push("--credential-source", source);
        }
        const bootstrap = await initializeUserConfiguration({ runtime, args, environment });
        if (bootstrap.output) launcherLogger.info(`配置: ${bootstrap.output}`);
        gatewayLog ??= await openServiceLog({ backyardHome, contract: logContract, environment: logEnvironment, role: "gateway" });
        process.exitCode = await superviseGateway({
          ...options,
          environment: bootstrap.environment,
          openBrowser,
          onReady(url) { openBrowser = false; ready(url); },
          gatewayStdout: gatewayLog.stdout,
          gatewayStderr: gatewayLog.stderr,
          gatewayLogIdentity: () => gatewayLog.sink,
          authorizeStop,
          onNpmUpdate: updates && (async payload => {
            verifyRuntimeControlToken(payload.token, token());
            const data = await updates.execute({ ...payload, operation: payload.expected_operation });
            return { ...data, cursor: updates.cursorFor(data), backend_status: "ready" };
          }),
          onRuntimeLogging(payload) {
            return runtimeLoggingControl(payload, { service: "launcher", token: token(), contract: logContract, logger: launcherLogger });
          },
        });
        break;
      } catch (error) {
        if (!updates || error instanceof AggregateError) throw error;
        launcherLogger.error(String(error));
        const outcome = await maintenance(async payload => {
          const data = await updates.execute(payload);
          return { ...data, backend_status: "failed", error: [data.error, error.message.slice(-1536)].filter(Boolean).join("\n") };
        }).catch(failure => {
          throw new AggregateError([error, failure],
            `原地址维护入口不可用，请运行 ${cliName} doctor --json 检查安装，排除冲突后再启动：${failure.message}`);
        });
        if (outcome === "stop") break;
      }
    }
  } finally {
    updates?.dispose();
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
