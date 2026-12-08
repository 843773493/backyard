import { existsSync, mkdirSync, mkdtempSync, readFileSync, openSync, closeSync, linkSync, rmSync } from "node:fs";
import path from "node:path";
import { validateTerminalRecord } from "../../terminalSession.js";

export function importLegacy({ stateDir, stateFile, legacyFile, workspaceId, openDatabase, writeBatch }, progress, preview) {
  progress.stage = "旧记录读取";
  const original = readFileSync(legacyFile);
  const payload = JSON.parse(original.toString("utf8"));
  progress.stage = "记录核验";
  if (payload.schema_version !== 3 || payload.workspace_id !== workspaceId || !Array.isArray(payload.terminals)) {
    throw new Error("终端导入只接受同一工作区的 schema 3 JSON 状态");
  }
  const identities = new Set();
  for (const record of payload.terminals) {
    validateTerminalRecord(record, workspaceId);
    if (typeof record.terminal_id !== "string" || !record.terminal_id || identities.has(record.terminal_id)) throw new Error("终端导入记录身份为空或重复");
    identities.add(record.terminal_id);
  }
  if (existsSync(stateFile)) throw new Error("终端目标数据库已存在，拒绝重复导入或覆盖");
  if (preview) return { state: "preview", terminals: payload.terminals.length };
  progress.stage = "目录创建";
  mkdirSync(stateDir, { recursive: true });
  // 候选只在本次专属目录内写入；进程中断后可从未改写的原 JSON 重新准备。
  const staging = mkdtempSync(`${stateFile}.importing-`);
  const temporaryFile = path.join(staging, "terminal-state.sqlite");
  let imported, failure;
  try {
    closeSync(openSync(temporaryFile, "wx", 0o600));
    imported = openDatabase(temporaryFile);
    writeBatch(imported, {
      changed: payload.terminals.map((record, position) => ({ record, position })), positions: [], removed: [], updatedAt: payload.updated_at,
    });
    progress.stage = "转换结果核验";
    const integrity = imported.prepare("PRAGMA integrity_check").all();
    const actual = imported.prepare("SELECT payload FROM terminal_records ORDER BY position").all();
    if (integrity.length !== 1 || integrity[0].integrity_check !== "ok"
        || actual.length !== payload.terminals.length
        || actual.some((row, index) => row.payload !== JSON.stringify(payload.terminals[index]))) {
      throw new Error("终端迁移候选完整性或正文核验失败，原 JSON 已保留");
    }
    imported.close();
    imported = null;
    progress.stage = "文件发布";
    if (!original.equals(readFileSync(legacyFile))) throw new Error("终端旧状态在迁移期间发生变化，须停止旧服务后重试");
    // 同文件系统硬链接原子发布且拒绝覆盖，原 JSON 只作为离线原件保留。
    linkSync(temporaryFile, stateFile);
  } catch (error) {
    failure = error;
  } finally {
    try {
      imported?.close();
      rmSync(staging, { recursive: true });
    } catch (cleanupError) {
      if (!failure) throw cleanupError;
      failure.cleanupError = cleanupError;
    }
  }
  if (failure) throw failure;
  return { terminals: payload.terminals.length };
}
