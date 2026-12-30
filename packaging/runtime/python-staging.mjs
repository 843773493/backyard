import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

function removeLibraryCaches(directory, sitePackages) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const child = path.join(directory, entry.name);
    if (entry.name === "__pycache__") rmSync(child, { recursive: true });
    else if (child !== sitePackages) removeLibraryCaches(child, sitePackages);
  }
}

export function pythonDependencyInput(target, python, requirementsPath, uvVersion) {
  // 安装参数、字节码或裁剪规则改变时递增装配版本。SDK 单独装到 application。
  return createHash("sha256").update(JSON.stringify({
    format: 2, target, python: python.sha256, uvVersion,
    requirements: readFileSync(requirementsPath, "utf8")
      .split(/\r?\n/).filter(line => !line.trimStart().startsWith("#")).join("\n"),
  })).digest("hex");
}

// uv --target 将原生 Worker 和不可重定位的脚本混放。保留 wheel 的校验信息，
// 连同二进制一起交给 python-dependencies 组件，避免复用时漏掉 Worker。
function stageMontyWorker(sitePackages, windows) {
  const entries = readdirSync(sitePackages);
  const runtime = entries.filter(name => /^pydantic_monty_runtime-.*\.dist-info$/.test(name));
  if (runtime.length !== 1 || !entries.includes(runtime[0].replace("_runtime-", "_client-"))) {
    throw new Error("必须安装同版 Monty 客户端与 Worker");
  }
  const record = path.join(sitePackages, runtime[0], "RECORD");
  const name = windows ? "monty.exe" : "monty";
  const lines = readFileSync(record, "utf8").split("\n");
  const locations = windows ? ["bin", "Scripts", "../../Scripts"] : ["bin"];
  const index = lines.findIndex(line => locations.some(dir => line.startsWith(`${dir}/${name},`)));
  if (index === -1) throw new Error(`未找到目标平台 Monty Worker: ${name}`);
  const [source, hash, size] = lines[index].split(",");
  const worker = path.join(sitePackages, source);
  const content = readFileSync(worker);
  if (hash !== "sha256=" + createHash("sha256").update(content).digest("base64url") || content.length !== Number(size)) {
    throw new Error(`Monty Worker 与安装记录不符: ${name}`);
  }
  mkdirSync(path.join(sitePackages, "libexec"), { recursive: true });
  renameSync(worker, path.join(sitePackages, "libexec", name));
  lines[index] = `libexec/${name},${hash},${size}`;
  writeFileSync(record, lines.join("\n"));
}

export function finalizePythonStaging(pythonRoot, target, { reusedDependencies = false } = {}) {
  const windows = target === "windows-x64";
  const library = path.join(pythonRoot, windows ? "Lib" : "lib/python3.12");
  const sitePackages = path.join(library, "site-packages");
  // 标准库的临时字节码在每次组装时清理。复用包的依赖目录已在生成归档时裁剪。
  removeLibraryCaches(library, sitePackages);
  if (!reusedDependencies) stageMontyWorker(sitePackages, windows);
  if (windows) rmSync(path.join(pythonRoot, "Scripts"), { recursive: true, force: true });
  if (reusedDependencies) return;
  const scripts = windows ? ["bin/", "Scripts/", "../../Scripts/"] : ["bin/"];
  // 产品直接调用 Python 模块。uv 生成的入口含构建机绝对解释器路径，不能重定位。
  for (const relative of scripts) rmSync(path.join(sitePackages, relative), { recursive: true, force: true });
  for (const entry of readdirSync(sitePackages, { withFileTypes: true })) {
    if (!entry.isDirectory() || !entry.name.endsWith(".dist-info")) continue;
    const record = path.join(sitePackages, entry.name, "RECORD");
    const before = readFileSync(record, "utf8");
    const after = before.split("\n")
      .filter((line) => !scripts.some((relative) => line.replace(/^"/, "").startsWith(relative)))
      .join("\n");
    if (after !== before) writeFileSync(record, after);
  }
}
