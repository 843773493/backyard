import path from "node:path";
import { pathToFileURL } from "node:url";

export async function spawnRuntimeProcess(command, { cwd, processRuntimeRoot = cwd, ...options }) {
  const binding = path.join(processRuntimeRoot, "packages/process-runtime/bindings/node/process-runtime.mjs");
  const { spawnOwnedProcess, processSupervisorPath } = await import(pathToFileURL(binding).href);
  return await spawnOwnedProcess(processSupervisorPath(processRuntimeRoot), command, { cwd, ...options });
}

export async function captureRuntimeCommand(command, { timeout, maxBuffer, ...options }) {
  const child = await spawnRuntimeProcess(command, { ...options, stdin: "ignore" });
  return await child.capture({ timeout, maxBuffer });
}
