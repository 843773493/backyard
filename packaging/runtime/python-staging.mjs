import { createHash } from "node:crypto";
import { readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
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
    format: 1, target, python: python.sha256, uvVersion,
    requirements: readFileSync(requirementsPath, "utf8")
      .split(/\r?\n/).filter(line => !line.trimStart().startsWith("#")).join("\n"),
  })).digest("hex");
}

export function finalizePythonStaging(pythonRoot, target, { reusedDependencies = false } = {}) {
  const windows = target === "windows-x64";
  const library = path.join(pythonRoot, windows ? "Lib" : "lib/python3.12");
  const sitePackages = path.join(library, "site-packages");
  // 标准库的临时字节码在每次组装时清理。复用包的依赖目录已在生成归档时裁剪。
  removeLibraryCaches(library, sitePackages);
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
