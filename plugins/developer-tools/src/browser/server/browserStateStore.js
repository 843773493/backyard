import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";

import path from "node:path";
import { lstat, mkdir, open, opendir, readFile, readdir, realpath, rename, rm, stat, writeFile } from "node:fs/promises";
import { createCipheriv, createDecipheriv, randomBytes, randomUUID } from "node:crypto";

const logger = createRuntimeLogger("browser", "browser.browserStateStore");

function recordStorageFailure(workspaceId, message, details, cause) {
  try {
    logger.withContext({ workspace_id: workspaceId }).error(message, details, cause);
  } catch (diagnosticError) {
    // 诊断次错只附入原失败链，不改变文件发布、清理或队列结算。
    return new AggregateError([cause, diagnosticError], "浏览器存储操作与诊断输出均失败", { cause });
  }
  return cause;
}

/**
 * 文件保存成功后形成的下载记录，不含真实路径或可直接请求的下载URI。
 * @typedef {object} BrowserSavedDownload
 * @property {string} download_id 当前浏览器资源内的下载身份，由本地存储生成。
 * @property {string} filename 从建议文件名取得的叶名；不包含内部存储前缀。
 * @property {string} url Playwright报告的下载来源URL，不是本地附件的访问地址。
 * @property {string} created_at saveAs成功后Node组装此记录的UTC ISO时刻，不是请求开始或文件系统mtime。
 * @property {"completed"} status 本次saveAs已成功返回，不表示记录已经写入browsers.json。
 */

export const DEFAULT_CHECKPOINT_LIMITS = Object.freeze({
  perCheckpointMaxBytes: 20 * 1024 * 1024,
  workspaceCheckpointMaxBytes: 2 * 1024 * 1024 * 1024,
});

// BCP2 = 版本标识 + 96 位随机数 + 128 位认证标签 + 加密 JSON。旧明文不能当作密文读取。
export const CHECKPOINT_FORMAT = Buffer.from("BCP2");
export const CHECKPOINT_OVERHEAD = CHECKPOINT_FORMAT.length + 12 + 16;
const CHECKPOINT_SCAN_BATCH_SIZE = 64;
export const SCREENSHOT_RETENTION_MS = 30 * 24 * 60 * 60 * 1000;

function browserRecordsVersion(browsers) {
  // 旧宿主必须在恢复页面前拒绝含显式网络绑定的资源。
  if (browsers.some(record => record?.network !== undefined)) return 4;
  // 纯普通 Browser 仍使用原格式。首次写入持久资料的运行记录时，
  // 旧插件必须在恢复和清理前拒绝整份快照，不能把它当普通 Browser 改写。
  return browsers.some(record => record?.persistent === true) ? 3 : 2;
}

function checkpointQuotaError(code, message, details) {
  const error = new Error(`${message}: ${Object.entries(details)
    .map(([key, value]) => `${key}=${value}`)
    .join(", ")}`);
  error.code = code;
  Object.assign(error, details);
  return error;
}

function sameCheckpointSizes(left, right) {
  if (left.size !== right.size) return false;
  for (const [browserId, size] of left) {
    if (right.get(browserId) !== size) return false;
  }
  return true;
}

/**
 * Manager交付的一轮浏览器恢复记录，不是页面检查点或HTTP/WebSocket展示快照。
 * @typedef {object} BrowserStateWriteSnapshot
 * @property {string} updated_at Manager开始组装本轮快照的UTC ISO时刻，早于逐资源toRecord；不是资源更新时间或写盘完成时间。
 * @property {ReturnType<import("./browserSession.js").BrowserSession["toRecord"]>[]} browsers 本轮保留的全部浏览器恢复记录，包括非运行记录。
 */

export class BrowserStateStore {
  constructor({ workspaceRoot, stateDir, workspaceId, gatewayId, checkpointLimits = DEFAULT_CHECKPOINT_LIMITS }) {
    this.workspaceRoot = path.resolve(workspaceRoot);
    this.workspaceId = workspaceId;
    this.gatewayId = gatewayId;
    this.stateDir = stateDir;
    this.screenshotDir = path.join(this.stateDir, "screenshots");
    this.downloadDir = path.join(this.stateDir, "downloads");
    this.captureDir = path.join(this.stateDir, "captures");
    this.captureStagingDir = path.join(this.captureDir, ".pending");
    this.checkpointDir = path.join(this.stateDir, "checkpoints");
    this.checkpointKeyPath = path.join(this.stateDir, "checkpoint.key");
    this.profileDir = path.join(this.stateDir, "profiles");
    this.stateFile = path.join(this.stateDir, "browsers.json");
    this.checkpointLimits = { ...DEFAULT_CHECKPOINT_LIMITS, ...checkpointLimits };
    // 配额索引记录密文文件的完整字节数，不是内容hash或检查点版本。
    /** @type {Map<string, number> | null} */
    this.checkpointSizeBytesByBrowserId = null;
    // 读、写、删除及配额查询共用串行尾部；失败不阻断下一次显式操作。
    this.checkpointOperationTail = Promise.resolve();
    this.checkpointFormatVerified = false;
  }

  checkpointPath(browserId) {
    if (typeof browserId !== "string" || !/^browser_[a-zA-Z0-9]+$/.test(browserId)) {
      throw new Error("浏览器 ID 不能用于检查点路径");
    }
    return path.join(this.checkpointDir, `${browserId}.json`);
  }

  profilePath(browserId) {
    if (!/^browser_[0-9a-f]{32}$/.test(browserId)) throw new Error("持久 Chromium 资料 ID 无效");
    return path.join(this.profileDir, browserId);
  }

  async checkpointKey(create) {
    const file = this.checkpointKeyPath;
    if (create) {
      try {
        await writeFile(file, randomBytes(32), { flag: "wx", mode: 0o600 });
      } catch (error) {
        if (error.code !== "EEXIST") throw error;
      }
    }
    const metadata = await lstat(file);
    if (!metadata.isFile() || metadata.size !== 32 || (process.platform !== "win32" &&
        ((metadata.mode & 0o077) !== 0 || metadata.uid !== process.getuid()))) {
      throw new Error("浏览器检查点密钥不是仅当前账户可用的有效密钥");
    }
    return readFile(file);
  }

  checkpointBinding(browserId) {
    return Buffer.from(JSON.stringify([CHECKPOINT_FORMAT.toString(), this.gatewayId, this.workspaceId, browserId]));
  }

  encodeCheckpoint(browserId, serialized, key) {
    const nonce = randomBytes(12);
    const cipher = createCipheriv("aes-256-gcm", key, nonce);
    cipher.setAAD(this.checkpointBinding(browserId));
    const body = cipher.update(serialized);
    const final = cipher.final();
    return Buffer.concat([CHECKPOINT_FORMAT, nonce, cipher.getAuthTag(), body, final]);
  }

  async decodeCheckpoint(browserId, bytes) {
    if (bytes.length < CHECKPOINT_OVERHEAD || !bytes.subarray(0, 4).equals(CHECKPOINT_FORMAT)) {
      throw new SyntaxError("检查点格式不受支持，请保留原件并核实来源版本");
    }
    const key = await this.checkpointKey(false);
    const decipher = createDecipheriv("aes-256-gcm", key, bytes.subarray(4, 16));
    decipher.setAAD(this.checkpointBinding(browserId));
    decipher.setAuthTag(bytes.subarray(16, CHECKPOINT_OVERHEAD));
    return Buffer.concat([decipher.update(bytes.subarray(CHECKPOINT_OVERHEAD)), decipher.final()]);
  }

  hasCheckpoint(browserId) {
    // 冷启动已建立的大小索引，仅用于判断是否有正式文件，正文仍须认证。
    return this.checkpointSizeBytesByBrowserId?.has(browserId) ?? false;
  }

  async readCheckpoint(browserId, summary) {
    const filePath = this.checkpointPath(browserId);
    const execution = this.checkpointOperationTail.then(async () => {
      let stage = "目录核验";
      try {
        await this.ensureCheckpointSizes();
        stage = "文件检查";
        const metadata = await this.verifyCheckpointSize(browserId);
        if (metadata === null) return null;
        if (metadata.size > this.checkpointLimits.perCheckpointMaxBytes) {
          throw checkpointQuotaError(
            "browser_checkpoint_too_large",
            "磁盘上的浏览器检查点超过单资源硬上限",
            {
              browser_id: browserId,
              actual_bytes: metadata.size,
              max_bytes: this.checkpointLimits.perCheckpointMaxBytes,
            },
          );
        }
        stage = "正文读取";
        const bytes = await readFile(filePath);
        stage = "正文解析";
        const checkpoint = JSON.parse((await this.decodeCheckpoint(browserId, bytes)).toString("utf8"));
        // 离线加密改变文件大小，冷启动成功后由 Manager 的原 persist 一并发布。
        if (summary) summary.size_bytes = bytes.length;
        return checkpoint;
      } catch (error) {
        if (error?.code === "ENOENT" && ["文件检查", "正文读取"].includes(stage)) {
          this.checkpointSizeBytesByBrowserId?.delete(browserId);
          return null;
        }
        if ([
          "browser_checkpoint_too_large",
          "browser_checkpoint_workspace_quota_exceeded",
          "browser_checkpoint_index_changed_externally",
        ].includes(error?.code)) throw error;
        const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 读取浏览器检查点失败", { browserId, filePath, stage }, error);
        const wrapped = new Error(
          `读取浏览器检查点失败: browser_id=${browserId}, stage=${stage}, code=${error?.code || "browser_checkpoint_read_failed"}`,
          { cause },
        );
        wrapped.code = error?.code || "browser_checkpoint_read_failed";
        throw wrapped;
      }
    });
    this.checkpointOperationTail = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  async writeCheckpoint(browserId, checkpoint) {
    const serialized = Buffer.from(JSON.stringify(checkpoint));
    const sizeBytes = CHECKPOINT_OVERHEAD + serialized.length;
    if (sizeBytes > this.checkpointLimits.perCheckpointMaxBytes) {
      throw checkpointQuotaError(
        "browser_checkpoint_too_large",
        "浏览器检查点超过单资源硬上限",
        {
          browser_id: browserId,
          actual_bytes: sizeBytes,
          max_bytes: this.checkpointLimits.perCheckpointMaxBytes,
        },
      );
    }
    const filePath = this.checkpointPath(browserId);
    const execution = this.checkpointOperationTail.then(async () => {
      let stage = "目录核验";
      const temporaryFile = `${filePath}.${process.pid}.${randomUUID()}.tmp`;
      let projectedBytes;
      try {
        await this.ensureCheckpointSizes();
        stage = "文件检查";
        await this.verifyCheckpointSize(browserId);
        const previousBytes = this.checkpointSizeBytesByBrowserId.get(browserId) || 0;
        const totalBytes = [...this.checkpointSizeBytesByBrowserId.values()].reduce((total, size) => total + size, 0);
        projectedBytes = totalBytes - previousBytes + sizeBytes;
        if (projectedBytes > this.checkpointLimits.workspaceCheckpointMaxBytes) {
          throw checkpointQuotaError(
            "browser_checkpoint_workspace_quota_exceeded",
            "浏览器检查点超过工作区硬上限",
            {
              browser_id: browserId,
              actual_bytes: sizeBytes,
              projected_workspace_bytes: projectedBytes,
              max_workspace_bytes: this.checkpointLimits.workspaceCheckpointMaxBytes,
            },
          );
        }
        stage = "目录创建";
        await mkdir(this.checkpointDir, { recursive: true });
        stage = "检查点密钥与原件核验";
        const key = await this.checkpointKey(!this.checkpointSizeBytesByBrowserId.size);
        if (this.checkpointSizeBytesByBrowserId.has(browserId)) {
          await this.decodeCheckpoint(browserId, await readFile(filePath));
        }
        stage = "正文写入";
        await writeFile(temporaryFile, this.encodeCheckpoint(browserId, serialized, key), { flag: "wx", mode: 0o600 });
        stage = "文件发布";
        await rename(temporaryFile, filePath);
      } catch (error) {
        if ([
          "browser_checkpoint_too_large",
          "browser_checkpoint_workspace_quota_exceeded",
          "browser_checkpoint_index_changed_externally",
        ].includes(error?.code)) throw error;
        let cause = error;
        if (["正文写入", "文件发布"].includes(stage)) {
          try {
            await rm(temporaryFile, { force: true });
          } catch (cleanupError) {
            cause = new AggregateError([error, cleanupError], "检查点写入失败且临时文件清理失败");
          }
        }
        cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 写入浏览器检查点失败", { browserId, filePath, stage }, cause);
        const wrapped = new Error(
          `写入浏览器检查点失败: browser_id=${browserId}, stage=${stage}, code=${error?.code || "browser_checkpoint_write_failed"}`,
          { cause },
        );
        wrapped.code = error?.code || "browser_checkpoint_write_failed";
        wrapped.preserveCheckpoint = this.checkpointSizeBytesByBrowserId?.has(browserId);
        throw wrapped;
      }
      this.checkpointSizeBytesByBrowserId.set(browserId, sizeBytes);
      return { path: filePath, size_bytes: sizeBytes, workspace_bytes: projectedBytes };
    });
    this.checkpointOperationTail = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  async deleteCheckpoint(browserId) {
    const execution = this.checkpointOperationTail.then(async () => {
      await this.ensureCheckpointSizes();
      const filePath = this.checkpointPath(browserId);
      try {
        await this.verifyCheckpointSize(browserId);
        await rm(filePath, { force: true });
      } catch (error) {
        if (error?.code === "browser_checkpoint_index_changed_externally") throw error;
        const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 删除浏览器检查点失败", { browserId, filePath }, error);
        const wrapped = new Error(
          `删除浏览器检查点失败: browser_id=${browserId}, code=${error?.code || "browser_checkpoint_delete_failed"}`,
          { cause },
        );
        wrapped.code = error?.code || "browser_checkpoint_delete_failed";
        throw wrapped;
      }
      this.checkpointSizeBytesByBrowserId.delete(browserId);
    });
    this.checkpointOperationTail = execution.then(() => undefined, () => undefined);
    await execution;
  }

  async checkpointBudgetSnapshot() {
    const execution = this.checkpointOperationTail.then(async () => {
      await this.ensureCheckpointSizes();
      const usedBytes = [...this.checkpointSizeBytesByBrowserId.values()].reduce((total, size) => total + size, 0);
      return {
        used_bytes: usedBytes,
        max_bytes: this.checkpointLimits.workspaceCheckpointMaxBytes,
        remaining_bytes: this.checkpointLimits.workspaceCheckpointMaxBytes - usedBytes,
      };
    });
    this.checkpointOperationTail = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  async ensureCheckpointSizes() {
    if (this.checkpointSizeBytesByBrowserId !== null) return;
    this.checkpointSizeBytesByBrowserId = await this.scanCheckpointSizes({ cleanupTemporaryFiles: true });
  }

  async verifyCheckpointSizes() {
    const execution = this.checkpointOperationTail.then(async () => {
      if (this.checkpointSizeBytesByBrowserId === null) {
        await this.ensureCheckpointSizes();
        // 旧运行记录没有外层格式声明，全部主文件核实后才能随本轮状态发布。
        if (!this.checkpointFormatVerified) {
          for (const id of this.checkpointSizeBytesByBrowserId.keys()) {
            const file = await open(this.checkpointPath(id), "r");
            try {
              const header = Buffer.alloc(CHECKPOINT_FORMAT.length);
              await file.read(header);
              if (!header.equals(CHECKPOINT_FORMAT)) throw new Error(`浏览器检查点需先离线迁移，保留原件: ${id}`);
            } finally {
              await file.close();
            }
          }
          this.checkpointFormatVerified = true;
        }
        return;
      }
      const actual = await this.scanCheckpointSizes({ cleanupTemporaryFiles: false });
      if (!sameCheckpointSizes(this.checkpointSizeBytesByBrowserId, actual)) {
        throw checkpointQuotaError(
          "browser_checkpoint_index_changed_externally",
          "浏览器检查点目录绕过软件发生变化",
          {
            indexed_count: this.checkpointSizeBytesByBrowserId.size,
            actual_count: actual.size,
          },
        );
      }
    });
    this.checkpointOperationTail = execution.then(() => undefined, () => undefined);
    await execution;
  }

  async verifyCheckpointSize(browserId) {
    let metadata = null;
    try {
      metadata = await stat(this.checkpointPath(browserId));
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    // 非普通文件仍交给原生正文操作报错，不能把它当成检查点不存在。
    const actualBytes = metadata?.isFile() ? metadata.size : null;
    const indexedBytes = this.checkpointSizeBytesByBrowserId.get(browserId) ?? null;
    if (actualBytes !== indexedBytes) {
      throw checkpointQuotaError(
        "browser_checkpoint_index_changed_externally",
        "浏览器检查点绕过软件发生变化",
        {
          browser_id: browserId,
          indexed_bytes: indexedBytes,
          actual_bytes: actualBytes,
        },
      );
    }
    return metadata;
  }

  async scanCheckpointSizes({ cleanupTemporaryFiles }) {
    const sizes = new Map();
    let stage = "目录读取";
    try {
      const entries = await readdir(this.checkpointDir, { withFileTypes: true });
      stage = "目录项检查或清理";
      for (let offset = 0; offset < entries.length; offset += CHECKPOINT_SCAN_BATCH_SIZE) {
        await Promise.all(entries.slice(offset, offset + CHECKPOINT_SCAN_BATCH_SIZE).map(async (entry) => {
          if (entry.isFile() && entry.name.endsWith(".tmp")) {
            if (cleanupTemporaryFiles) {
              await rm(path.join(this.checkpointDir, entry.name), { force: true });
            }
            return;
          }
          const match = entry.isFile() ? entry.name.match(/^(browser_[a-zA-Z0-9]+)\.json$/) : null;
          if (!match) return;
          const metadata = await stat(path.join(this.checkpointDir, entry.name));
          sizes.set(match[1], metadata.size);
        }));
      }
    } catch (error) {
      if (stage === "目录读取" && error?.code === "ENOENT") return sizes;
      const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 核验浏览器检查点目录失败", { directory: this.checkpointDir, stage }, error);
      const wrapped = new Error(
        `核验浏览器检查点目录失败: stage=${stage}, code=${error?.code || "browser_checkpoint_directory_failed"}`,
        { cause },
      );
      wrapped.code = error?.code || "browser_checkpoint_directory_failed";
      throw wrapped;
    }
    const totalBytes = [...sizes.values()].reduce((total, size) => total + size, 0);
    if (totalBytes > this.checkpointLimits.workspaceCheckpointMaxBytes) {
      throw checkpointQuotaError(
        "browser_checkpoint_workspace_quota_exceeded",
        "磁盘上的浏览器检查点超过工作区硬上限",
        {
          actual_workspace_bytes: totalBytes,
          max_workspace_bytes: this.checkpointLimits.workspaceCheckpointMaxBytes,
        },
      );
    }
    return sizes;
  }

  async readRecords() {
    let stage = "正文读取";
    try {
      const raw = await readFile(this.stateFile, "utf8");
      stage = "正文解析";
      const parsed = JSON.parse(raw);
      stage = "记录核验";
      if (parsed.workspace_id !== this.workspaceId || !Array.isArray(parsed.browsers)
        || parsed.schema_version !== browserRecordsVersion(parsed.browsers)) {
        throw new Error("浏览器状态文件格式错误");
      }
      if (parsed.checkpoint_format !== undefined && parsed.checkpoint_format !== CHECKPOINT_FORMAT.toString()) {
        throw new Error("浏览器检查点格式声明不受支持");
      }
      this.checkpointFormatVerified = parsed.checkpoint_format !== undefined;
      const ids = new Set();
      for (const record of parsed.browsers) {
        this.validateRecord(record);
        if (ids.has(record.browser_id)) throw new Error("Browser 运行记录身份重复");
        ids.add(record.browser_id);
      }
      return parsed.browsers;
    } catch (error) {
      if (stage === "正文读取" && error?.code === "ENOENT") return null;
      const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 读取浏览器状态失败", { workspaceId: this.workspaceId, filePath: this.stateFile, stage }, error);
      const wrapped = new Error(
        `读取浏览器状态失败: workspace_id=${this.workspaceId}, artifact=browser_records, stage=${stage}, code=${error?.code || "browser_records_read_failed"}`,
        { cause },
      );
      wrapped.code = error?.code || "browser_records_read_failed";
      throw wrapped;
    }
  }

  validateRecord(record) {
    if (!record || typeof record !== "object" || Array.isArray(record)
      || record.workspace_id !== this.workspaceId || !/^browser_[0-9a-f]{32}$/.test(record.browser_id)
      || !Number.isSafeInteger(record.transport_owner_revision) || record.transport_owner_revision < 1
      || !["verified", "unknown", "reconcile_required"].includes(record.reconciliation_status)) {
      throw new Error("Browser 运行记录缺少有效的 owner 身份、工作区或版本");
    }
    for (const key of ["session_id", "source_thread", "thread_associations", "retention_scope", "attach_url", "workspace_root"]) {
      if (Object.hasOwn(record, key)) throw new Error(`Browser 运行记录禁止包含领域字段: ${key}`);
    }
    if (record.checkpoint?.path || record.downloads?.some((item) => item.path || item.file_path)) {
      throw new Error("Browser 运行记录禁止持久化真实产物路径");
    }
  }

  /** @param {BrowserStateWriteSnapshot} stateSnapshot */
  async write(stateSnapshot) {
    for (const record of stateSnapshot.browsers) this.validateRecord(record);
    const stateFilePayload = { ...stateSnapshot,
      ...(this.checkpointFormatVerified && { checkpoint_format: CHECKPOINT_FORMAT.toString() }),
      schema_version: browserRecordsVersion(stateSnapshot.browsers), workspace_id: this.workspaceId };
    const serialized = `${JSON.stringify(stateFilePayload, null, 2)}\n`;
    const temporaryFile = `${this.stateFile}.${process.pid}.${randomUUID()}.tmp`;
    let stage = "目录创建";
    try {
      await mkdir(this.stateDir, { recursive: true });
      stage = "正文写入";
      await writeFile(temporaryFile, serialized, "utf8");
      stage = "文件发布";
      await rename(temporaryFile, this.stateFile);
    } catch (writeError) {
      let cause = writeError;
      if (stage !== "目录创建") {
        try {
          await rm(temporaryFile, { force: true });
        } catch (cleanupError) {
          cause = new AggregateError([writeError, cleanupError], "状态写入失败且临时文件清理失败", { cause: writeError });
        }
      }
      cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 写入浏览器状态失败", { workspaceId: this.workspaceId, filePath: this.stateFile, stage }, cause);
      const wrapped = new Error(
        `写入浏览器状态失败: workspace_id=${this.workspaceId}, artifact=browser_records, stage=${stage}, code=${writeError?.code || "browser_records_write_failed"}`,
        { cause },
      );
      wrapped.code = writeError?.code || "browser_records_write_failed";
      throw wrapped;
    }
  }

  async assertCaptureDirectory() {
    const root = await realpath(this.workspaceRoot);
    const expected = path.join(root, path.relative(this.workspaceRoot, this.captureStagingDir));
    if (await realpath(this.captureStagingDir) !== expected) {
      throw new Error("浏览器产物目录指向工作区外或符号链接");
    }
  }

  async openCapture(extension) {
    if (!this.gatewayId) throw new Error("发布浏览器产物需要原 Gateway 身份");
    const day = new Date().toISOString().slice(0, 10);
    const id = `${day}-${randomUUID()}${extension}`;
    const pending = path.join(this.captureStagingDir, id);
    await mkdir(this.captureStagingDir, { recursive: true, mode: 0o700 });
    await this.assertCaptureDirectory();
    const file = await open(pending, "wx", 0o600);
    return {
      id, file,
      uri: `backyard://${this.gatewayId}/workspace/${this.workspaceId}/resources/browser-captures/${id}`,
      publish: async () => {
        await file.close();
        await this.assertCaptureDirectory();
        await rename(pending, path.join(this.captureDir, id));
      },
      discard: async () => {
        await file.close();
        await this.assertCaptureDirectory();
        await rm(pending, { force: true });
      },
    };
  }

  async saveDisplayScreenshot(frame) {
    let stage = "目录准备";
    try {
      const target = await this.openCapture(".jpg");
      try {
        stage = "正文保存";
        await target.file.writeFile(frame.jpeg);
        stage = "产物发布";
        await target.publish();
      } catch (cause) {
        await target.discard().catch(error => {
          throw new AggregateError([cause, error], "浏览器截图保存和临时文件清理失败", { cause });
        });
        throw cause;
      }
      return { id: target.id, uri: target.uri, bytes: frame.jpeg.byteLength, mediaType: "image/jpeg" };
    } catch (error) {
      const browserId = frame.browserId;
      const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 保存所见画面失败", { browserId, stage }, error);
      const code = error?.code || "browser_capture_write_failed";
      throw Object.assign(new Error(`保存所见画面失败: browser_id=${browserId}, stage=${stage}, code=${code}`, { cause }), { code });
    }
  }

  async pruneAbandonedCaptures() {
    let directory;
    try {
      await this.assertCaptureDirectory();
      directory = await opendir(this.captureStagingDir);
    } catch (error) {
      if (error.code === "ENOENT") return;
      throw error;
    }
    // 在 Browser Manager 尚未准入任何新的写入前调用，不扫描已发布文件。
    for await (const entry of directory) {
      if (entry.isFile() && /^\d{4}-\d{2}-\d{2}-[a-f\d-]{36}\.(jpg|webm)$/.test(entry.name)) {
        await rm(path.join(this.captureStagingDir, entry.name));
      }
    }
  }

  async writeScreenshot(browserId, buffer) {
    // 非 canonical 身份：Node 进程（无 crypto.randomUUIDv7）生成的 screenshot_/*
    // 本地 id 允许继续使用 v4，不进入 canonical 校验器命名空间。
    const screenshotId = `screenshot_${randomUUID().replaceAll("-", "")}`;
    const fileName = `${browserId}-${screenshotId}.png`;
    const filePath = path.join(this.screenshotDir, fileName);
    let stage = "目录创建";
    try {
      await mkdir(this.screenshotDir, { recursive: true });
      stage = "正文保存";
      await writeFile(filePath, buffer);
    } catch (error) {
      const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 保存浏览器截图失败", { browserId, screenshotId, filePath, stage }, error);
      const wrapped = new Error(
        `保存浏览器截图失败: browser_id=${browserId}, screenshot_id=${screenshotId}, stage=${stage}, code=${error?.code || "browser_screenshot_write_failed"}`,
        { cause },
      );
      wrapped.code = error?.code || "browser_screenshot_write_failed";
      throw wrapped;
    }
    // 只返回不含文件系统路径的可寻址身份；真实路径仅在本调用栈内使用（裁定 D-A2/D-A3）。
    return { screenshot_id: screenshotId, byte_length: buffer.byteLength };
  }

  async pruneScreenshots() {
    let directory;
    try {
      directory = await opendir(this.screenshotDir);
    } catch (error) {
      if (error.code === "ENOENT") return;
      throw error;
    }
    const cutoff = Date.now() - SCREENSHOT_RETENTION_MS;
    for await (const entry of directory) {
      if (!entry.isFile() || !/^browser_[a-f0-9]{32}-screenshot_[a-f0-9]{32}\.png$/.test(entry.name)) continue;
      const file = path.join(this.screenshotDir, entry.name);
      if ((await stat(file)).mtimeMs <= cutoff) await rm(file);
    }
  }

  /** @returns {Promise<BrowserSavedDownload>} */
  async writeDownload(browserId, download) {
    const browserDownloadDir = path.join(this.downloadDir, browserId);
    // 非 canonical 身份：Node 进程生成的 download_/* 本地 id 允许继续使用 v4。
    const downloadId = `download_${randomUUID().replaceAll("-", "")}`;
    const suggestedName = path.basename(download.suggestedFilename() || "download");
    const storedName = `${downloadId}-${suggestedName}`;
    const filePath = path.join(browserDownloadDir, storedName);
    let stage = "目录创建";
    try {
      await mkdir(browserDownloadDir, { recursive: true });
      stage = "正文保存";
      await download.saveAs(filePath);
    } catch (error) {
      const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 保存浏览器下载失败", { browserId, downloadId, filePath, stage }, error);
      const wrapped = new Error(
        `保存浏览器下载失败: browser_id=${browserId}, download_id=${downloadId}, stage=${stage}, code=${error?.code || "browser_download_write_failed"}`,
        { cause },
      );
      wrapped.code = error?.code || "browser_download_write_failed";
      throw wrapped;
    }
    return {
      download_id: downloadId,
      filename: suggestedName,
      url: download.url(),
      created_at: new Date().toISOString(),
      status: "completed",
    };
  }

  assertBrowserId(browserId) {
    if (typeof browserId !== "string" || !/^browser_[a-zA-Z0-9]+$/.test(browserId)) {
      throw new Error(`浏览器 ID 不能用于产物路径: ${browserId}`);
    }
    return browserId;
  }

  async deleteDownloads(browserId, downloads) {
    for (const download of downloads) {
      const filePath = this.resolveDownloadPath(browserId, download.download_id, download.filename);
      try {
        await rm(filePath, { force: true });
      } catch (error) {
        const cause = recordStorageFailure(this.workspaceId, "[browser-state-store] 删除过期下载失败", {
          browserId, downloadId: download.download_id, filePath,
        }, error);
        throw Object.assign(new Error(
          `删除过期下载失败: browser_id=${browserId}, download_id=${download.download_id}, code=${error.code}`,
          { cause },
        ), { code: error.code });
      }
    }
  }

  async pruneDownloads(browserId, downloads) {
    const directory = path.join(this.downloadDir, this.assertBrowserId(browserId));
    const retained = new Set(downloads.map(download => path.basename(
      this.resolveDownloadPath(browserId, download.download_id, download.filename),
    )));
    let entries;
    try {
      entries = await readdir(directory, { withFileTypes: true });
    } catch (error) {
      if (error.code === "ENOENT") return;
      throw error;
    }
    // 只在启动尚未接纳下载时扫描，避免误删仍在 saveAs 的在途文件。
    for (const entry of entries) {
      if (entry.isFile() && /^download_[a-z0-9]+-.+$/s.test(entry.name) && !retained.has(entry.name)) {
        await rm(path.join(directory, entry.name));
      }
    }
  }

  // 文件名必须来自 owner 生成的安全字符集，避免 `../` 逃出产物目录。
  static assertSafeName(name) {
    if (typeof name !== "string" || name === "" || name !== path.basename(name)) {
      throw new Error(`产物文件名不能包含路径分隔符: ${name}`);
    }
    return name;
  }

  // 下载产物路径由 (browser_id, download_id, filename) 在调用栈内重推导，
  // 持久记录 MUST NOT 承载真实路径；越界校验强度不降低（裁定 D-A2/D-A6）。
  resolveDownloadPath(browserId, downloadId, filename) {
    this.assertBrowserId(browserId);
    if (typeof downloadId !== "string" || !/^download_[a-z0-9]+$/.test(downloadId)) {
      throw new Error(`下载 ID 不能用于产物路径: ${downloadId}`);
    }
    const storedName = `${downloadId}-${BrowserStateStore.assertSafeName(filename)}`;
    const resolved = path.resolve(this.downloadDir, browserId, storedName);
    const relative = path.relative(this.downloadDir, resolved);
    if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
      throw new Error(`下载文件越出 Browser Manager 目录: ${resolved}`);
    }
    return resolved;
  }

  resolveScreenshotPath(browserId, screenshotId) {
    this.assertBrowserId(browserId);
    if (typeof screenshotId !== "string" || !/^screenshot_[a-z0-9]+$/.test(screenshotId)) {
      throw new Error(`截图 ID 不能用于产物路径: ${screenshotId}`);
    }
    const resolved = path.resolve(this.screenshotDir, `${browserId}-${screenshotId}.png`);
    const relative = path.relative(this.screenshotDir, resolved);
    if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
      throw new Error(`截图文件越出 Browser Manager 目录: ${resolved}`);
    }
    return resolved;
  }
}
