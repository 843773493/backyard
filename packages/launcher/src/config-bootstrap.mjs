import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";

export function defaultBoxteamHome(distribution, homeDirectory = os.homedir()) {
  return path.join(
    homeDirectory,
    distribution === "source-development" ? ".boxteams-dev" : ".boxteams",
  );
}

export function initializeUserConfiguration({
  runtime,
  environment,
  args = [],
  spawnSyncImpl = spawnSync,
}) {
  const boxteamHome =
    environment.BOXTEAM_HOME?.trim() ||
    defaultBoxteamHome(runtime.distribution);
  const childEnvironment = {
    ...environment,
    BOXTEAM_HOME: boxteamHome,
    BOXTEAM_NODE_BIN: resolveNodeExecutable(runtime),
    BOXTEAM_RUNTIME_MANIFEST: runtime.manifestPath,
    ...(runtime.distribution !== "source-development" ? { PYTHONDONTWRITEBYTECODE: "1" } : {}),
    // stdout JSON 与下方解码共用UTF-8，不依赖目标终端的默认代码页。
    PYTHONIOENCODING: "utf-8",
    PYTHONPATH: [
      runtime.applicationRoot,
      environment.PYTHONPATH,
    ]
      .filter(Boolean)
      .join(path.delimiter),
  };
  const result = spawnSyncImpl(
    runtime.pythonExecutable,
    ["-m", "configs.boxteam", ...args, "--bundled-plugins", JSON.stringify(runtime.bundledPlugins)],
    {
      cwd: runtime.applicationRoot,
      env: childEnvironment,
      encoding: "utf8",
      windowsHide: true,
    },
  );
  if (result.error) {
    throw new Error(
      `启动内置 Python 配置初始化失败: ${runtime.pythonExecutable}: ${result.error.message}`,
      { cause: result.error },
    );
  }
  if (result.status !== 0) {
    throw new Error(
      `用户配置初始化失败: exit=${String(result.status)}\n` +
        `${String(result.stderr ?? "").trim()}`,
    );
  }
  return {
    boxteamHome,
    environment: childEnvironment,
    output: String(result.stdout ?? "").trim(),
  };
}
