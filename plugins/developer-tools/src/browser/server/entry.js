import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { closeHttpServer, createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";

import { BrowserManager, resolveRequiredWorkspaceRoot } from "./browserManager.js";
import { validateWorkspaceId } from "./workspaceIdentity.js";
import { createBrowserHttpServer } from "./transport/httpRoutes.js";
import { registerBrowserSocket } from "./transport/socketRoutes.js";

const logger = createRuntimeLogger("browser", "browser.backend");

const DEFAULT_HOST = "127.0.0.1";
function parseArgs(argv) {
  const args = new Map();
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (!arg.startsWith("--")) {
      continue;
    }
    const key = arg.slice(2);
    const value = argv[index + 1]?.startsWith("--") ? "true" : argv[index + 1];
    args.set(key, value ?? "true");
    if (value && value !== "true") {
      index += 1;
    }
  }
  return args;
}

function parsePositiveInt(value, fieldName) {
  const numberValue = Number(value);
  if (!Number.isInteger(numberValue) || numberValue <= 0) {
    throw new Error(`${fieldName} 必须是正整数`);
  }
  return numberValue;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const host = DEFAULT_HOST;
  const workspaceRoot = resolveRequiredWorkspaceRoot(args);
  const plugin = createPluginRuntimeManagement({
    service: "browser",
    logger,
    readJson: createJsonRequestReader(logger),
    shutdown: () => shutdown("browser_plugin_control", 0),
  });
  const { port, identity } = plugin;
  const workspaceId = validateWorkspaceId(identity.workspace_id);
  const workspaceLogger = logger.withContext({ workspace_id: workspaceId });
  const manager = new BrowserManager({ workspaceRoot, workspaceId, gatewayId: identity.gateway_id });
  await manager.init();
  const observations = new Set();
  manager.startArtifactPrune();
  manager.startResourceGovernor({
    policy: {
      ...(process.env.BACKYARD_BROWSER_IDLE_FREEZE_MS
        ? { idleFreezeMs: parsePositiveInt(process.env.BACKYARD_BROWSER_IDLE_FREEZE_MS, "BACKYARD_BROWSER_IDLE_FREEZE_MS") }
        : {}),
    },
  });
  const server = createBrowserHttpServer({ plugin, manager, workspaceId, workspaceLogger, observations });
  const wss = registerBrowserSocket(server, { plugin, manager, workspaceId, workspaceLogger });

  server.listen(port, host, () => {
    workspaceLogger.info(`[browser-backend] listening on http://${host}:${port}`);
    workspaceLogger.info(`[browser-backend] workspace ${workspaceRoot}`);
  });

  let shuttingDown = false;
  let hasFatalError = false;
  const shutdown = async (reason, exitCode, error = null) => {
    if (error) {
      hasFatalError = true;
      workspaceLogger.error(error);
    }
    if (shuttingDown) {
      return;
    }
    shuttingDown = true;
    for (const client of wss.clients) {
      client.close(1001, "browser manager shutting down");
    }
    try {
      await manager.shutdown(reason);
      for (const close of observations) close();
    } catch (shutdownError) {
      workspaceLogger.error(
        hasFatalError ? "[browser-backend] 致命错误后的关闭检查点失败:"
          : "[browser-backend] 关闭失败，保留原运行时与 HTTP 管理入口；核实原操作后再次发送关闭信号重试:",
        shutdownError,
      );
      if (!hasFatalError) {
        shuttingDown = false;
        return;
      }
    }
    // TODO：生产进程退出、同步阻塞与挂起操作终止仍须原 owner 核实。
    let finalExitCode = exitCode;
    try {
      wss.close();
      await closeHttpServer(server);
    } catch (transportError) {
      finalExitCode = 1;
      workspaceLogger.error("[browser-backend] transport 关闭失败", transportError);
    } finally {
      process.exit(hasFatalError ? 1 : finalExitCode);
    }
  };

  process.on("SIGINT", () => void shutdown("browser_manager_sigint", 130));
  process.on("SIGTERM", () => void shutdown("browser_manager_sigterm", 143));
  process.on("SIGHUP", () => void shutdown("browser_manager_sighup", 129));
  if (process.platform === "win32") {
    process.on("SIGBREAK", () => void shutdown("browser_manager_sigbreak", 143));
  }
  process.once("uncaughtException", (error) => {
    void shutdown("browser_manager_uncaught_exception", 1, error);
  });
  process.once("unhandledRejection", (reason) => {
    const error = reason instanceof Error ? reason : new Error(String(reason));
    void shutdown("browser_manager_unhandled_rejection", 1, error);
  });
}

await main();
