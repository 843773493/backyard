import path from "node:path";
import { COMPONENT_PROTOCOL, manifestObject, sha256 } from "../component-manifest.mjs";

// v1 是 Insiders 1.0.8 及其旧 npm 入口写入的无顶层协议记录。
// v2 从 1.0.9 开始记录入口、当前代和上一代，渠道签名协议没有变化。
export function migrateNpmSelection(record, file, expectedEntry) {
  const invalid = () => new Error(`npm 安装记录身份或协议无效：${file}`);
  if (!record || Array.isArray(record) || typeof record !== "object" ||
      Object.keys(record).some(key => key !== "channels" && key !== "enabled")) throw invalid();
  const { channels = {}, enabled } = record;
  if (!channels || typeof channels !== "object" || Array.isArray(channels) ||
      Object.entries(channels).some(([key, item]) => !/^[a-f\d]{64}$/.test(key) ||
        !Number.isSafeInteger(item?.sequence) || item.sequence < 1 || !/^[a-f\d]{64}$/.test(item.digest))) throw invalid();
  const entry = enabled === undefined ? expectedEntry : enabled?.entry;
  if (entry === undefined && enabled === undefined) return { channels };
  if (typeof entry !== "string" || !path.isAbsolute(entry) ||
      (expectedEntry !== undefined && expectedEntry !== entry) ||
      path.basename(file) !== sha256(entry) + ".json") throw invalid();
  if (enabled === undefined) return { protocol: COMPONENT_PROTOCOL, entry, channels };
  const { version, manifest_sha256, npm_digest } = enabled;
  manifestObject("linux-x64", version, manifest_sha256);
  if (!/^[a-f\d]{64}$/.test(npm_digest)) throw invalid();
  return { protocol: COMPONENT_PROTOCOL, entry, channels, npm_digest, current: { version, manifest_sha256 }, enabled };
}

// 旧更新进程退出后，旧 Workbench 仍按此操作 ID 等待成功回执。
export function legacyCompletedNpmUpdate(record) {
  const { operation, pid, status, version } = record;
  if (Object.keys(record).length !== 4 || status !== "updated" ||
      !/^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/.test(operation) ||
      !Number.isSafeInteger(pid) || pid < 1 || typeof version !== "string") return null;
  return { operation, status, version, action: "start", stage: null };
}
