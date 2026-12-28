import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

export async function buildMcpStdioDirectory(options) {
  const { packageRoot = import.meta.dirname, pythonPreparer } = options;
  const { assemblePythonDirectory } = await import(pathToFileURL(pythonPreparer).href);
  return assemblePythonDirectory({ ...options, packageRoot }, ["LICENSE", "bridge.py"]);
}

if (import.meta.main) {
  const { values } = parseArgs({ options: Object.fromEntries(
    ["out", "target-json", "sdk", "cache", "python", "uv", "sdk-version", "process-binding", "python-preparer"].map(name => [name, { type: "string" }]),
  ) });
  const archive = path.resolve(values.sdk);
  await buildMcpStdioDirectory({
    output: path.resolve(values.out),
    cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    pythonExecutable: path.resolve(values.python),
    uvExecutable: path.resolve(values.uv),
    pythonPreparer: path.resolve(values["python-preparer"]),
    processBinding: path.resolve(values["process-binding"]),
    sdk: {
      archive,
      digest: createHash("sha256").update(readFileSync(archive)).digest("hex"),
      version: values["sdk-version"],
    },
  });
}
