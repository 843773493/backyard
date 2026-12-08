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

export function finalizePythonStaging(pythonRoot, target) {
  const windows = target === "windows-x64";
  const library = path.join(pythonRoot, windows ? "Lib" : "lib/python3.12");
  const sitePackages = path.join(library, "site-packages");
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
  // 清除构建中导入标准库时生成的缓存。Windows 的依赖和应用仍使用预编译产物。
  removeLibraryCaches(library, sitePackages);
}
