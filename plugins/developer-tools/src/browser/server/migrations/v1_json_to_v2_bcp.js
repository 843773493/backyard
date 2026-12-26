import { createHash, randomUUID } from "node:crypto";
import { lstat, readFile, rename, rm, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { verifyWorkspacePaths } from "@backyard/plugin-sdk/workspace";
import { BrowserStateStore, CHECKPOINT_FORMAT, CHECKPOINT_OVERHEAD } from "../browserStateStore.js";

// TODO: 仅用于明确指定的 1.0.23 Insiders (d35ea6a012424ce71014b0a1d14e5f67af5f8fe0)；停止支持该来源时移除。
const SOURCE = "1.0.23-insiders";
const digest = bytes => createHash("sha256").update(bytes).digest("hex");

function verifySource(record, bytes) {
  const id = record.browser_id;
  let data;
  try {
    data = JSON.parse(bytes.toString("utf8"));
  } catch {
    // JSON.parse 的原异常可能包含登录态片段，不传到升级回执。
    throw new Error(`浏览器检查点不是受支持的 JSON，保留原件: ${id}`);
  }
  // 旧版普通浏览器的初始页沿用浏览器 ID，后续标签页使用 page_ ID。
  if (record.persistent || data?.version !== 1 || data.browser_id !== id ||
      record.checkpoint?.version !== 1 || record.checkpoint.size_bytes !== bytes.length ||
      !Number.isFinite(Date.parse(data.created_at)) || record.checkpoint.created_at !== data.created_at ||
      !Array.isArray(data.storage_state?.cookies) || !Array.isArray(data.storage_state?.origins) ||
      !Array.isArray(data.pages) || !data.pages.length ||
      !data.pages.every(page => (page?.page_id === id || /^page_[a-f0-9]{32}$/.test(page?.page_id)) &&
        typeof page.url === "string" && Array.isArray(page.controls)) ||
      !data.pages.some(page => page.page_id === data.active_page_id) ||
      new Set(data.pages.map(page => page.page_id)).size !== data.pages.length ||
      data.capabilities?.form_values !== true || JSON.stringify(data.capabilities) !== JSON.stringify(record.checkpoint.capabilities) ||
      !bytes.equals(Buffer.from(`${JSON.stringify(data)}\n`))) {
    throw new Error(`浏览器检查点版本、身份或内容与 1.0.23 Insiders 记录不符，保留原件: ${id}`);
  }
  if (data.pages.some(page => page.controls.length)) {
    throw new Error(`浏览器检查点未记录控件类型，不能区分密码、验证码和普通表单，已保留原件。请决定是否放弃旧表单值: ${id}`);
  }
}

async function inspect(store) {
  const records = new Map((await store.readRecords() ?? []).map(record => [record.browser_id, record]));
  const sizes = await store.scanCheckpointSizes({ cleanupTemporaryFiles: false });
  const items = [];
  const fingerprints = [];
  let total = 0;
  let needsKey = false;
  for (const [id, size] of sizes) {
    const file = store.checkpointPath(id);
    if (size > store.checkpointLimits.perCheckpointMaxBytes) throw new Error(`检查点超出单项配额: ${id}`);
    const bytes = await readFile(file);
    const hash = digest(bytes);
    fingerprints.push([id, hash]);
    total += bytes.length;
    if (bytes.subarray(0, CHECKPOINT_FORMAT.length).equals(CHECKPOINT_FORMAT)) {
      await store.decodeCheckpoint(id, bytes);
      needsKey = true;
      continue;
    }
    if (!records.has(id)) throw new Error(`浏览器检查点没有对应工作区记录，保留原件: ${id}`);
    verifySource(records.get(id), bytes);
    if (bytes.length + CHECKPOINT_OVERHEAD > store.checkpointLimits.perCheckpointMaxBytes) {
      throw new Error(`加密后检查点超出单项配额: ${id}`);
    }
    total += CHECKPOINT_OVERHEAD;
    const backup = `${file}.v1.bcp`;
    const existing = await lstat(backup).catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (existing) {
      if (!existing.isFile() || existing.size !== bytes.length + CHECKPOINT_OVERHEAD ||
          !(await store.decodeCheckpoint(id, await readFile(backup))).equals(bytes)) {
        throw new Error(`浏览器检查点与受保护备份不一致，保留原件: ${id}`);
      }
      needsKey = true;
    }
    items.push({ id, file, backup, backedUp: Boolean(existing), hash });
  }
  if (total > store.checkpointLimits.workspaceCheckpointMaxBytes) throw new Error("加密后检查点超过工作区配额");
  const key = await store.checkpointKey(false).catch(error => {
    if (needsKey || error.code !== "ENOENT") throw error;
    return null;
  });
  const proof = digest(JSON.stringify([store.gatewayId, store.workspaceId, [...records], fingerprints.sort(), key && digest(key)]));
  return { items, key, proof };
}

async function publish(store, item, key) {
  const { id, file, backup, backedUp, hash } = item;
  const source = await readFile(file);
  if (digest(source) !== hash) throw new Error(`浏览器检查点预检后发生变化，保留原件: ${id}`);
  const temp = `${file}.${randomUUID()}.tmp`;
  try {
    // 安全来源不含控件，原始 JSON (含末尾换行) 可逐字节保存在同一 BCP2 格式中。
    if (!backedUp) {
      await writeFile(temp, store.encodeCheckpoint(id, source, key), { flag: "wx", mode: 0o600, flush: true });
      await rename(temp, backup);
    }
    const protectedBytes = await readFile(backup);
    if (!(await store.decodeCheckpoint(id, protectedBytes)).equals(source)) throw new Error(`检查点备份校验失败: ${id}`);
    await writeFile(temp, protectedBytes, { flag: "wx", mode: 0o600, flush: true });
    if (!(await readFile(temp)).equals(protectedBytes) || !(await readFile(file)).equals(source)) {
      throw new Error(`浏览器检查点发布前校验失败，保留原件: ${id}`);
    }
    await rename(temp, file);
  } finally {
    await rm(temp, { force: true });
  }
}

// configs 在停掉原 writer 并持有维护锁后重新进入同一预检；离线 store 不接受运行时操作。
export async function migrateCheckpoints(store, { sourceVersion, preview, expectedProof }) {
  if (sourceVersion !== SOURCE) throw new Error("旧浏览器检查点没有发行标记，确认来源后请使用 migrate --credential-source 1.0.23-insiders --preview");
  if (!store.gatewayId || typeof preview !== "boolean") throw new Error("浏览器检查点迁移缺少 Gateway 身份或操作模式");
  if (!(await lstat(store.checkpointDir)).isDirectory() || !(await lstat(store.stateFile)).isFile()) {
    throw new Error("浏览器检查点目录或运行记录是链接或类型不正确，保留原件");
  }
  const { items, key, proof } = await inspect(store);
  if (preview) return { state: "migration_required", count: items.length, proof };
  if (proof !== expectedProof) throw new Error("浏览器检查点预检后发生变化，保留原件并请重新预检");
  if (items.length) {
    const current = key ?? await store.checkpointKey(true);
    for (const item of items) await publish(store, item, current);
  }
  return { state: "completed", count: items.length };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const chunks = [];
    for await (const chunk of process.stdin) chunks.push(chunk);
    const input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    await verifyWorkspacePaths(input);
    const result = await migrateCheckpoints(new BrowserStateStore(input), input);
    process.stdout.write(JSON.stringify(result));
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  }
}
