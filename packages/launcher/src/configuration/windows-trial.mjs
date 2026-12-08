import { readFileSync } from "node:fs";
import path from "node:path";

export function windowsTrialPath(root) {
  return path.join(root, ".boxteam-updates", "active.json");
}

export function readWindowsTrial(root, token) {
  const file = windowsTrialPath(root);
  let record;
  try {
    record = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    if (token) throw new Error("Windows 更新试启动已失效");
    return null;
  }
  if (record.id !== token) throw new Error(`Windows 更新安装中或等待恢复：${file}`);
  return record;
}
