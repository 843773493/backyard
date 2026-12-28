import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import path from "node:path";
import { buildCuaDriverDirectory as assemble } from "../../plugins/cua-driver/assemble.mjs";
import { archivePluginDirectory } from "./artifact-directory.mjs";
import { buildPluginSdk } from "./build-sdk.mjs";

export function buildCuaDriverDirectory(options) {
  const { projectRoot, uvExecutable } = options;
  return assemble({
    ...options,
    sdk: options.sdk ?? buildPluginSdk({ projectRoot, language: "python", uvExecutable }),
    packageRoot: path.join(projectRoot, "plugins/cua-driver"),
    cacheRoot: path.join(projectRoot, "out/plugin-dependencies/cua-driver"),
    pythonPreparer: path.join(projectRoot, "scripts/plugins/prepare-python-dependencies.mjs"),
    processBinding: path.join(projectRoot, "packages/process-runtime/bindings/python/backyard_process_runtime.py"),
  });
}

export async function packCuaDriver(options) {
  const { output } = options;
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".cua-driver-zip-"));
  try {
    const directory = await buildCuaDriverDirectory({ ...options, output: path.join(stage, "package") });
    return await archivePluginDirectory(directory, output, { bundled: options.bundled });
  } finally { rmSync(stage, { recursive: true, force: true }); }
}
