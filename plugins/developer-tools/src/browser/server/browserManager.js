import { openRealtimeObservation } from "@backyard/plugin-sdk/realtime";
import path from "node:path";
import { randomBytes } from "node:crypto";
import { readFile, readlink, rm } from "node:fs/promises";
import { existsSync, statSync } from "node:fs";
import { hostname } from "node:os";
import { formatFailureDiagnostic } from "@backyard/plugin-sdk/failures";
import { startMaintenance } from "@backyard/plugin-sdk/maintenance";
import { validateWorkspaceId } from "./workspaceIdentity.js";
import { BrowserSession } from "./browserSession.js";
import { DEFAULT_OPERATION_DRAIN_TIMEOUT_MS, drainBrowserExecutions } from "./browserRuntime.js";
import { BrowserStateStore } from "./browserStateStore.js";
import { normalizeBrowserUrl, nowIso } from "./url.js";
import { BrowserRuntimePool } from "./resources/browserRuntimePool.js";
import { BrowserMemoryPressureMonitor } from "./resources/memoryPressure.js";
import { BrowserResourceGovernor } from "./resources/resourceGovernor.js";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import {
  DEFAULT_BROWSER_DEVICE_ORIENTATION,
  DEFAULT_BROWSER_DEVICE_PROFILE,
  resolveBrowserDeviceState,
} from "./browserDeviceProfiles.js";

export const DEFAULT_MAX_LOGICAL_BROWSERS_PER_WORKSPACE = 500;
const logger = createRuntimeLogger("browser", "browser.browserManager");

export class BrowserTransportGrantRejected extends Error {
  constructor(snapshot) {
    super("Browser 传输版本或运行状态冲突");
    this.name = "BrowserTransportGrantRejected";
    this.code = "browser_transport_grant_rejected";
    this.operationOutcome = "rejected";
    this.browser = snapshot;
  }
}

const DEFAULT_CHECKPOINT_RESERVATION_BYTES = 4 * 1024 * 1024;
const MIB = 1024 * 1024;
// 准入预算，不是 Chromium 的进程硬限额。冷启动另为 Chromium 本体预留空间。
const CONTEXT_MEMORY_BUDGET = 512 * MIB;
const COLD_BROWSER_MEMORY_BUDGET = 1024 * MIB;

function checkpointPageSummaries(checkpoint) {
  return checkpoint.pages.map((page) => ({
    page_id: page.page_id,
    title: page.title || "无标题",
    url: page.requested_url || page.url,
    actual_url: page.url,
    navigation_error: page.navigation_error || null,
    active: page.page_id === checkpoint.active_page_id,
    created_at: page.created_at,
  }));
}

export function resolveWorkspaceRoot() {
  if (process.env.BACKYARD_BROWSER_WORKSPACE_ROOT) {
    return path.resolve(process.env.BACKYARD_BROWSER_WORKSPACE_ROOT);
  }
  if (process.env.WORKSPACE_ROOT) {
    return path.resolve(process.env.WORKSPACE_ROOT);
  }
  throw new Error(
    "BrowserManager 启动必须显式提供 workspace root："
      + "请传入 --workspace-root、BACKYARD_BROWSER_WORKSPACE_ROOT 或 WORKSPACE_ROOT。",
  );
}

export function resolveRequiredWorkspaceRoot(args) {
  const raw = args.has("workspace-root")
    ? args.get("workspace-root")
    : resolveWorkspaceRoot();
  if (typeof raw !== "string" || raw.trim() === "" || raw === "true") {
    throw new Error("--workspace-root 必须提供有效路径值");
  }
  const resolved = path.resolve(raw);
  if (!existsSync(resolved) || !statSync(resolved).isDirectory()) {
    throw new Error(`--workspace-root 必须指向已存在的目录: ${resolved}`);
  }
  return resolved;
}

/**
 * Node 持有的一次性浏览器传输授权；领域关联的合法性由工作区 owner 核实。
 * @typedef {object} BrowserTransportGrant
 * @property {string} browserId 被授权连接的稳定浏览器资源 ID，不是内部标签页 ID。
 * @property {number} transportOwnerRevision 发放时冻结的 owner 版本影子，仅用于连接撤权。
 * @property {unknown} association 领域 owner 传入的不透明关联，Node 不据此决定资源生命周期。
 * @property {number} expiresAtUnixMs 授权过期的 Unix 毫秒时刻，不是存活时长或 ISO 字符串。
 */

export class BrowserManager {
  constructor({
    workspaceRoot = resolveWorkspaceRoot(),
    workspaceId,
    gatewayId,
    runtimePool = null,
    memoryMonitor = new BrowserMemoryPressureMonitor(),
    maxLogicalBrowsersPerWorkspace = DEFAULT_MAX_LOGICAL_BROWSERS_PER_WORKSPACE,
    checkpointReservationBytes = DEFAULT_CHECKPOINT_RESERVATION_BYTES,
  } = {}) {
    this.workspaceRoot = path.resolve(workspaceRoot);
    this.workspaceId = validateWorkspaceId(workspaceId);
    this.stateStore = new BrowserStateStore({ workspaceRoot: this.workspaceRoot, workspaceId: this.workspaceId, gatewayId });
    /** @type {Map<string, BrowserSession>} 以browser_id定位浏览器资源实例，不是聊天Session集合。 */
    this.browsersById = new Map();
    this.stateObservers = new Set();
    /** @type {Map<string, BrowserTransportGrant>} */
    this.transportGrants = new Map();
    this.stateWriteRequested = false;
    this.stateWritePromise = null;
    this.persistTimer = null;
    this.artifactMaintenance = null;
    this.createAdmissionTail = Promise.resolve();
    this.closingRequested = false;
    this.shutdownPromise = null;
    this.shutdownStage = null;
    this.shutdownBrowserIds = new Set();
    this.runtimeShutdownComplete = false;
    this.pendingCreations = new Set();
    this.pendingCreationBytes = 0;
    this.memoryMonitor = memoryMonitor;
    this.checkpointCaptureTail = Promise.resolve();
    this.runtimePool = runtimePool || new BrowserRuntimePool({
      onDisconnect: (chromiumInstanceGeneration) => this.handleChromiumDisconnect(chromiumInstanceGeneration),
    });
    this.resourceGovernor = null;
    this.maxLogicalBrowsersPerWorkspace = maxLogicalBrowsersPerWorkspace;
    this.checkpointReservationBytes = checkpointReservationBytes;
  }

  startResourceGovernor(options = {}) {
    if (this.resourceGovernor) return this.resourceGovernor.snapshot();
    this.resourceGovernor = new BrowserResourceGovernor({ ...options, manager: this, memoryMonitor: this.memoryMonitor });
    this.resourceGovernor.start();
    return this.resourceGovernor.snapshot();
  }

  startArtifactPrune() {
    if (this.artifactMaintenance) return;
    this.artifactMaintenance = startMaintenance({
      identity: { workspace_id: this.workspaceId },
      reportError: (taskId, identity, durationMs, error) => logger.error(
        `[browser-manager] ${taskId} 截图清理失败`, { ...identity, duration_ms: durationMs }, formatFailureDiagnostic(error),
      ),
      tasks: [{
        id: "screenshots",
        interval_ms: 3_600_000,
        run_immediately: true,
        run: () => this.stateStore.pruneScreenshots(),
      }],
    });
  }

  stopResourceGovernor() {
    this.resourceGovernor?.stop();
  }

  resourceGovernorSnapshot() {
    return this.resourceGovernor?.snapshot() || {
      running: false,
      last_sample: null,
      last_action: null,
      error: null,
    };
  }

  runningSessions() {
    return [...this.browsersById.values()].filter((session) => session.status === "running");
  }

  async runCheckpointCapture(callback) {
    const execution = this.checkpointCaptureTail.then(callback);
    this.checkpointCaptureTail = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  handleChromiumDisconnect(chromiumInstanceGeneration) {
    for (const session of this.runningSessions()) {
      if (session.chromiumInstanceGeneration === chromiumInstanceGeneration) {
        void session.handleChromiumDisconnect(chromiumInstanceGeneration);
      }
    }
  }

  async init() {
    const identity = JSON.parse(await readFile(path.join(this.workspaceRoot, ".bkyd", "workspace-identity.json"), "utf8"));
    if (validateWorkspaceId(identity.workspace_id) !== this.workspaceId) {
      throw new Error("Browser 工作区 UUID 与权威身份文件不一致");
    }
    const records = await this.stateStore.readRecords();
    await this.stateStore.pruneAbandonedCaptures();
    await this.stateStore.verifyCheckpointSizes();
    if (records === null) {
      await this.persist();
      return;
    }
    for (const rawRecord of records) {
      if (!rawRecord || typeof rawRecord !== "object") {
        throw new Error(`浏览器状态文件包含非对象记录: ${this.stateStore.stateFile}`);
      }
      const record = { ...rawRecord };
      const agentLockExpiresAtUnixMs = Date.parse(record.agent_lock_expires_at || "");
      if (record.agent_access_locked === true
        && (!Number.isFinite(agentLockExpiresAtUnixMs) || agentLockExpiresAtUnixMs <= Date.now())) {
        record.agent_access_locked = false;
        record.agent_lock_owner_id = null;
        record.agent_lock_expires_at = null;
      }
      // TODO: Browser Manager 在无客户端的后台会话重启时可能先标记 lost；只要检查点仍在，就应允许后续唤醒恢复。
      const canRecoverFromCheckpoint = !record.persistent && (
        record.status === "running"
        || record.status === "lost"
      ) && (
        ["frozen", "discarded"].includes(record.resource_state)
        || Boolean(record.checkpoint)
      );
      if (canRecoverFromCheckpoint) {
        const checkpoint = await this.stateStore.readCheckpoint(record.browser_id);
        if (checkpoint) {
          const recoveredAt = nowIso();
          record.status = "running";
          record.resource_state = "discarded";
          record.client_count = 0;
          record.ended_at = null;
          record.updated_at = recoveredAt;
          record.discarded_at = recoveredAt;
          record.release_reason = "browser_manager_startup_checkpoint_recovery";
          record.error_message = null;
          record.resource_transition_error = null;
          record.discarded_pages = checkpointPageSummaries(checkpoint);
        } else {
          record.status = "lost";
          record.resource_state = "lost";
          record.ended_at = record.ended_at || nowIso();
          record.updated_at = nowIso();
          record.release_reason = "browser_checkpoint_missing_on_startup";
          record.error_message = `浏览器记录声明已冷回收，但检查点不存在: browser_id=${record.browser_id}`;
        }
      } else if (record.status === "running") {
        record.status = "lost";
        record.resource_state = "lost";
        record.ended_at = record.ended_at || nowIso();
        record.updated_at = nowIso();
        record.release_reason = "browser_manager_startup_cleanup";
        record.client_count = 0;
      }
      if (record.persistent && record.status === "lost") {
        try {
          await this.settlePersistentProfile(record.browser_id, false);
          // 原进程已不持有资料；只确认运行已结束，不确认正常保存或重放旧操作。
          record.status = "failed";
          record.reconciliation_status = "verified";
          record.release_reason = "persistent_runtime_lost_on_restart";
          record.error_message = "持久 Chromium 的原运行已退出；资料保留，可显式重开";
        } catch (error) {
          if (error.code !== "browser_persistent_profile_in_use") throw error;
          record.error_message = error.message;
        }
      }
      const session = new BrowserSession({ manager: this, record });
      this.browsersById.set(session.id, session);
    }
    await this.persist();
    for (const session of this.browsersById.values()) {
      await this.stateStore.pruneDownloads(session.id, session.record.downloads || []);
    }
  }

  async writeScreenshot(id, buffer) {
    return await this.stateStore.writeScreenshot(id, buffer);
  }

  screenshot(id, screenshotId) {
    // 先核实浏览器资源存在，避免对任意 id 生成产物路径（不存在则抛 404）。
    this.get(id);
    return {
      path: this.stateStore.resolveScreenshotPath(id, screenshotId),
    };
  }

  async writeDownload(id, download) {
    return await this.stateStore.writeDownload(id, download);
  }

  download(id, downloadId) {
    const record = this.get(id).download(downloadId);
    return {
      path: this.stateStore.resolveDownloadPath(
        id,
        record.download_id,
        record.filename,
      ),
      filename: record.filename,
    };
  }

  async persist() {
    if (this.persistTimer !== null) {
      clearTimeout(this.persistTimer);
      this.persistTimer = null;
    }
    this.stateWriteRequested = true;
    if (!this.stateWritePromise) {
      // 先登记共享Promise再取快照；同步异常也必须经过同一清理入口。
      this.stateWritePromise = Promise.resolve().then(() => this.drainStateWrites());
    }
    await this.stateWritePromise;
  }

  async drainStateWrites() {
    try {
      while (this.stateWriteRequested) {
        this.stateWriteRequested = false;
        await this.stateStore.write({
          updated_at: nowIso(),
          browsers: [...this.browsersById.values()].map((session) => session.toRecord()),
        });
      }
    } finally {
      this.stateWritePromise = null;
    }
  }

  schedulePersist(delayMs = 150) {
    if (this.persistTimer !== null) {
      return;
    }
    this.persistTimer = setTimeout(() => {
      this.persistTimer = null;
      void this.persist();
    }, delayMs);
  }

  notifyWorkspaceChange(resourceId) {
    for (const notify of this.stateObservers) notify([resourceId]);
  }

  observe(response) {
    const event = "resources_changed";
    const notify = resourceIds => stream.send(event, { resource_ids: resourceIds }, { event, data: { resource_ids: null } });
    const stream = openRealtimeObservation(response, () => this.stateObservers.delete(notify));
    this.stateObservers.add(notify);
    notify(null);
    return stream.close;
  }

  list(resourceIds = []) {
    const selected = resourceIds.length
      ? [...new Set(resourceIds)].flatMap(id => this.browsersById.has(id) ? [this.browsersById.get(id)] : [])
      : [...this.browsersById.values()];
    return selected
      .map((session) => session.snapshot())
      .sort((left, right) => String(right.updated_at || "").localeCompare(String(left.updated_at || "")));
  }

  get(id) {
    const session = this.browsersById.get(id);
    if (!session) throw new Error(`浏览器页面不存在: ${id}`);
    return session;
  }

  async cancelCreation(id, ownerRevision) {
    if (!/^browser_[a-f0-9]{32}$/.test(id) || !Number.isSafeInteger(ownerRevision) || ownerRevision < 1) {
      throw new Error("Browser取消创建缺少有效身份或版本");
    }
    let session = this.browsersById.get(id);
    if (session?.transportOwnerRevision === ownerRevision && session.startupPromise
      && session.record.reconciliation_status !== "verified"
      && ["created", "running"].includes(session.status)) {
      await session.cancelStartup();
    }
    if (session && (session.record.release_reason !== "creation_cancelled" || session.transportOwnerRevision !== ownerRevision)) {
      return { resource_id: id, workspace_id: this.workspaceId, owner_revision: ownerRevision,
        outcome: "present", resource: session.snapshot() };
    }
    if (!session) {
      const stamp = nowIso();
      session = new BrowserSession({ manager: this, record: {
        browser_id: id, page_id: id, workspace_id: this.workspaceId, transport_owner_revision: ownerRevision,
        status: "deleted", reconciliation_status: "verified", release_reason: "creation_cancelled",
        title: "已取消的创建", url: "about:blank", created_at: stamp, updated_at: stamp, ended_at: stamp,
      } });
      // 与原创建最后一次准入核验共用Map；未发布的候选不能成为停止证明。
      session.creationCancellationPending = true;
      this.browsersById.set(id, session);
    }
    await this.persist();
    session.creationCancellationPending = false;
    return { resource_id: id, workspace_id: this.workspaceId, owner_revision: ownerRevision, outcome: "not_created" };
  }

  async syncOwnerRevision(id, transportOwnerRevision, {
    operationDrainTimeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS,
    forStop = false,
    retainedAssociations = null,
  } = {}) {
    const session = this.get(id);
    const retained = !forStop && retainedAssociations?.length ? new Set(retainedAssociations) : null;
    await session.syncOwnerRevision(transportOwnerRevision, retained);
    for (const [token, grant] of this.transportGrants) {
      if (grant.browserId === id && grant.transportOwnerRevision !== transportOwnerRevision) this.transportGrants.delete(token);
    }
    // 停止准入后先确认撤权落盘，原执行须由close释放context后沿原队列核实。
    if (forStop) session.closingRequested = true;
    const draining = forStop ? null : session.operationQueue.drain(operationDrainTimeoutMs, retained !== null);
    // 旧授权立即撤销并先持久化新版本；排空失败不回退版本，也不销毁原操作。
    await this.persist();
    if (draining && !await draining) {
      const error = new Error(`Browser 撤销旧授权后操作未能排空: browser_id=${id}, owner_revision=${transportOwnerRevision}`);
      error.code = "browser_owner_revision_drain_timeout";
      error.statusCode = 408;
      throw error;
    }
  }

  issueTransportGrant(id, { ownerRevision, association }) {
    const browser = this.get(id);
    browser.assertReconciled();
    if (browser.transportOwnerRevision !== ownerRevision || browser.status !== "running" || browser.closingRequested) {
      // 拒绝发生在生成 token 和修改 grant Map 前，快照就是本次无副作用拒绝的事实。
      throw new BrowserTransportGrantRejected(browser.snapshot());
    }
    const token = randomBytes(32).toString("base64url");
    const expiresAtUnixMs = Date.now() + 30_000;
    for (const [existing, grant] of this.transportGrants) {
      if (grant.expiresAtUnixMs <= Date.now()) this.transportGrants.delete(existing);
    }
    this.transportGrants.set(token, { browserId: id, transportOwnerRevision: ownerRevision, association, expiresAtUnixMs });
    return {
      resource_id: id, owner_revision: ownerRevision,
      grant_token: token, expires_at: new Date(expiresAtUnixMs).toISOString(),
    };
  }

  consumeTransportGrant(id, token) {
    const grant = this.transportGrants.get(token);
    this.transportGrants.delete(token);
    if (!grant || grant.browserId !== id || grant.expiresAtUnixMs <= Date.now()
      || this.get(id).transportOwnerRevision !== grant.transportOwnerRevision) {
      throw new Error("Browser 一次传输授权无效、过期或已消费");
    }
    return grant;
  }

  assertCreationAdmission({ workspaceId, browserId, ownerRevision }) {
    if (workspaceId !== this.workspaceId || !/^browser_[0-9a-f]{32}$/.test(browserId)
      || !Number.isSafeInteger(ownerRevision) || ownerRevision < 1 || this.browsersById.has(browserId)) {
      throw new Error("Browser 创建必须使用当前 Python owner 的唯一身份、工作区与版本");
    }
    if (this.closingRequested) {
      const error = new Error(`Browser Manager 正在关闭，不能接纳创建: workspace_id=${this.workspaceId}`);
      error.code = "browser_manager_closing";
      error.statusCode = 503;
      error.creationReceipt = { resource_id: browserId, workspace_id: workspaceId, owner_revision: ownerRevision, outcome: "not_created" };
      throw error;
    }
  }

  async create({
    workspaceId,
    browserId,
    ownerRevision,
    title = "Browser Page",
    persistent = false,
    url = "about:blank",
    viewport = null,
    deviceProfile = DEFAULT_BROWSER_DEVICE_PROFILE,
    deviceOrientation = DEFAULT_BROWSER_DEVICE_ORIENTATION,
  }) {
    this.assertCreationAdmission({ workspaceId, browserId, ownerRevision });
    const settled = Promise.withResolvers();
    this.pendingCreations.add(settled.promise);
    let memoryBudget = 0;
    try {
      const admission = this.createAdmissionTail.then(async () => {
        this.assertCreationAdmission({ workspaceId, browserId, ownerRevision });
        try {
          let logicalBrowserCount = 0;
          for (const session of this.browsersById.values()) {
            if (session.status === "created" || session.status === "running") {
              logicalBrowserCount += 1;
            }
          }
          if (logicalBrowserCount >= this.maxLogicalBrowsersPerWorkspace) {
            const error = new Error(
              `工作区浏览器数量达到硬上限: workspace_id=${workspaceId}, count=${logicalBrowserCount}, max=${this.maxLogicalBrowsersPerWorkspace}`,
            );
            error.code = "browser_workspace_logical_limit_exceeded";
            error.limit = this.maxLogicalBrowsersPerWorkspace;
            throw error;
          }
          if (persistent && [...this.browsersById.values()].some(session => session.persistent && session.status !== "deleted")) {
            throw new Error("当前工作区已有持久 Chromium 资料");
          }
          const budget = persistent ? null : await this.stateStore.checkpointBudgetSnapshot();
          let uncheckpointedManagedBrowserCount = 0;
          for (const session of this.browsersById.values()) {
            if (
              (session.status === "created" || session.status === "running")
              && !session.persistent && !session.record.checkpoint
            ) {
              uncheckpointedManagedBrowserCount += 1;
            }
          }
          const projectedReservedBytes = budget === null ? 0 : budget.used_bytes
            + (uncheckpointedManagedBrowserCount + 1) * this.checkpointReservationBytes;
          if (budget !== null && projectedReservedBytes > budget.max_bytes) {
            const error = new Error(
              `工作区浏览器检查点预留预算不足: used=${budget.used_bytes}, uncheckpointed=${uncheckpointedManagedBrowserCount}, reservation=${this.checkpointReservationBytes}, max=${budget.max_bytes}`,
            );
            error.code = "browser_checkpoint_workspace_quota_exceeded";
            error.projected_workspace_bytes = projectedReservedBytes;
            error.max_workspace_bytes = budget.max_bytes;
            error.limit = budget.max_bytes;
            throw error;
          }
          const canReuse = !persistent && this.runtimePool.snapshot().connected;
          const requestedBytes = canReuse ? CONTEXT_MEMORY_BUDGET : COLD_BROWSER_MEMORY_BUDGET;
          const availableBytes = await this.memoryMonitor.availableMemoryBytes();
          const requiredBytes = requestedBytes + this.pendingCreationBytes;
          if (availableBytes < requiredBytes) {
            throw Object.assign(new Error(
              `目标机器可用内存 ${Math.floor(availableBytes / MIB)} MiB，本次创建需要 ${requiredBytes / MIB} MiB（含在途预留）。未启动新浏览器；请复用已打开的浏览器，或释放目标机器内存后再试，不要连续重试。`,
            ), {
              code: "browser_creation_paused_memory_pressure",
              retryable: false,
              recovery: "free_memory_or_reuse_browser",
            });
          }
          this.assertCreationAdmission({ workspaceId, browserId, ownerRevision });
          const id = browserId;
          const browserCreatedAtIso = nowIso();
          const deviceState = resolveBrowserDeviceState(deviceProfile, deviceOrientation);
          const session = new BrowserSession({
            manager: this,
            record: {
              browser_id: id,
              ...(persistent ? { persistent: true } : {}),
              page_id: id,
              workspace_id: workspaceId,
              transport_owner_revision: ownerRevision,
              reconciliation_status: "unknown",
              title,
              url: normalizeBrowserUrl(url),
              viewport_override: viewport,
              device_profile: deviceState.id,
              device_orientation: deviceState.orientation,
              device_scale_factor: deviceState.deviceScaleFactor,
              touch_simulation_enabled: deviceState.hasTouch,
              resource_state: "background",
              resource_policy: "automatic",
              // 尚无用户交互观察时，以资源创建时刻初始化空闲计算基线。
              last_user_interaction_at: browserCreatedAtIso,
              last_agent_operation_at: null,
              last_attach_at: null,
              last_detach_at: null,
              last_network_activity_at: null,
              agent_access_locked: false,
              agent_lock_updated_at: null,
              status: "created",
              created_at: browserCreatedAtIso,
              updated_at: browserCreatedAtIso,
            },
          });
          this.browsersById.set(id, session);
          memoryBudget = requestedBytes;
          this.pendingCreationBytes += memoryBudget;
          return session;
        } catch (error) {
          error.creationReceipt = {
            resource_id: browserId, workspace_id: workspaceId, owner_revision: ownerRevision,
            outcome: "not_created",
          };
          throw error;
        }
      });
      this.createAdmissionTail = admission.then(() => undefined, () => undefined);
      const session = await admission;
      try {
        // 原生context创建前先保存同一恢复意图；原调用在场才能证明尚未派发。
        await this.persist();
      } catch (error) {
        try {
          await session.failStartup(error.message, { reason: "browser_creation_not_dispatched" });
        } catch (cleanupError) {
          const failure = new AggregateError([error, cleanupError],
            `Browser未派发创建的收尾失败: browser_id=${session.id}`, { cause: error });
          failure.code = error.code;
          failure.statusCode = error.statusCode;
          throw failure;
        }
        error.creationReceipt = {
          resource_id: browserId, workspace_id: workspaceId, owner_revision: ownerRevision,
          outcome: "not_created",
        };
        throw error;
      }
      await session.start();
      await this.persist();
      return session.snapshot();
    } finally {
      this.pendingCreationBytes -= memoryBudget;
      this.pendingCreations.delete(settled.promise);
      settled.resolve();
    }
  }

  async close(id, { agentOwnerRevision } = {}) {
    const session = this.get(id);
    return await session.close({
      status: "closed",
      reason: agentOwnerRevision === undefined ? "browser_closed_by_user" : "browser_closed_by_agent",
      agentOwnerRevision,
    });
  }

  async reopenPersistent(id) {
    const session = this.get(id);
    if (!session.persistent || !["closed", "failed"].includes(session.status) || this.closingRequested) {
      throw new Error("仅可显式重开已经核实停止的持久浏览器");
    }
    return await session.reopenPersistent();
  }

  async setAgentAccessLocked(id, locked, ownerId) {
    return await this.get(id).setAgentAccessLocked(locked, ownerId);
  }

  async delete(id) {
    const session = this.get(id);
    const snapshot = await session.close({ status: "deleted", reason: "browser_deleted_by_user" });
    await this.persist();
    return { deleted: true, browser_id: session.id, browser: snapshot };
  }

  async discard(id, reason = "browser_discarded_by_user") {
    return await this.get(id).discard({ reason });
  }

  async settlePersistentProfile(id, deleteProfile) {
    const profile = this.stateStore.profilePath(id);
    const occupied = Object.assign(new Error("Chromium 资料仍有原生使用锁；无法核实停止，不会删除或换用空资料"), {
      code: "browser_persistent_profile_in_use",
    });
    let lock;
    try {
      lock = await readlink(path.join(profile, "SingletonLock"));
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    if (lock !== undefined) {
      const sameHost = `${hostname()}-`;
      const pid = lock.startsWith(sameHost) ? lock.slice(sameHost.length) : "";
      if (!/^[1-9]\d*$/.test(pid)) throw occupied;
      try {
        process.kill(Number(pid), 0);
        throw occupied;
      } catch (error) {
        // 保留残锁供 Chromium 自己结算，不把外部或仍存活的进程当成残锁。
        if (error.code !== "ESRCH") throw occupied;
      }
    }
    if (deleteProfile) await rm(profile, { recursive: true, force: true });
  }

  async shutdown(reason = "browser_manager_shutdown", {
    operationDrainTimeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS,
    shutdownWaitTimeoutMs = 30_000,
  } = {}) {
    this.closingRequested = true;
    this.stopResourceGovernor();
    for (const session of this.browsersById.values()) session.closingRequested = true;
    if (!this.shutdownPromise) {
      // 唯一执行覆盖全部阶段；观察到期不取消原任务，也不启动第二批检查点或关闭。
      const execution = Promise.resolve().then(() => this.drainShutdown(reason, operationDrainTimeoutMs)).catch((error) => {
        this.shutdownPromise = null;
        try {
          logger.error("[browser-manager] 原关闭任务失败，保留未完成资源供显式重试", {
            workspace_id: this.workspaceId, stage: this.shutdownStage,
          }, error);
        } catch (diagnosticError) {
          throw new AggregateError([error, diagnosticError], "Browser关闭与诊断输出均失败", { cause: error });
        }
        throw error;
      });
      this.shutdownPromise = execution;
      // 等待者可能已到期；原任务的失败仍在上面完整记录，不产生悬空rejection。
      void execution.catch(() => undefined);
    }
    let timer;
    try {
      await Promise.race([this.shutdownPromise, new Promise((_, reject) => {
        timer = setTimeout(() => {
          const pendingBrowserIds = [...this.shutdownBrowserIds];
          const error = new Error(`Browser Manager关闭尚未完成: workspace_id=${this.workspaceId}, stage=${this.shutdownStage}, browsers=${pendingBrowserIds.join(",")}`);
          error.code = "browser_manager_shutdown_timeout";
          error.stage = this.shutdownStage;
          error.pending_browser_ids = pendingBrowserIds;
          reject(error);
        }, shutdownWaitTimeoutMs);
      })]);
    } finally {
      clearTimeout(timer);
    }
  }

  async drainShutdown(reason, operationDrainTimeoutMs) {
    const shutdownFailures = [];
    if (this.artifactMaintenance) {
      this.shutdownStage = "artifacts";
      try {
        await this.artifactMaintenance.close();
      } catch (error) {
        shutdownFailures.push(error);
      }
      this.artifactMaintenance = null;
    }
    const withShutdownFailures = error => shutdownFailures.length === 0
      ? error
      : new AggregateError([...shutdownFailures, error], "Browser Manager关闭包含维护与资源错误", { cause: error });
    const drainDeadline = performance.now() + operationDrainTimeoutMs;
    this.shutdownStage = "creations";
    if (!await drainBrowserExecutions(() => [...this.pendingCreations], Math.max(0, drainDeadline - performance.now()))) {
      const error = new Error(`Browser 创建尚未结束，不能关闭共享运行时: workspace_id=${this.workspaceId}, pending=${this.pendingCreations.size}`);
      error.code = "browser_shutdown_creation_drain_timeout";
      throw withShutdownFailures(error);
    }
    const unverified = [...this.browsersById.values()].filter((session) => session.status === "created"
      || (session.status === "failed" && session.record.reconciliation_status !== "verified"));
    if (unverified.length > 0) {
      const error = new Error(`Browser 创建收尾尚未核实: ${unverified.map((session) => session.id).join(",")}`);
      error.code = "browser_shutdown_unverified_creation";
      throw withShutdownFailures(error);
    }
    const sessions = this.runningSessions();
    // 创建和交互共用本批单调预算；创建迟到完成也必须进入同一检查点链。
    this.shutdownStage = "resources";
    this.shutdownBrowserIds = new Set(sessions.map((session) => session.id));
    let canShutdownRuntime = true;
    const results = await Promise.allSettled(sessions.map(async (session) => {
      try {
        const options = {
          operationDrainTimeoutMs: Math.max(0, drainDeadline - performance.now()),
        };
        if (session.persistent) await session.close({ ...options, reason });
        else await session.checkpointForManagerShutdown(reason, options);
      } catch (error) {
        let failure = error;
        if (session.persistent || error.code === "browser_shutdown_operation_drain_timeout") {
          canShutdownRuntime = false;
        } else {
          try {
            await session.markManagerShutdownCheckpointFailed(reason, error);
          } catch (cleanupError) {
            canShutdownRuntime = false;
            failure = new AggregateError([error, cleanupError],
              `浏览器关闭检查点与失败收尾均失败: browser_id=${session.id}`, { cause: error });
          }
        }
        throw failure;
      } finally {
        this.shutdownBrowserIds.delete(session.id);
      }
    }));
    const checkpointFailures = results.flatMap((result, index) => result.status === "rejected"
      ? [{ browserId: sessions[index].id, error: result.reason }] : []);
    const failure = checkpointFailures.length > 0
      ? new AggregateError(
        checkpointFailures.map((item) => item.error),
        `Browser Manager 关闭时有 ${checkpointFailures.length} 个浏览器无法生成检查点: ${checkpointFailures.map((item) => item.browserId).join(",")}`,
      ) : null;
    // 排空或失败收尾未核实完成时，原owner仍持有运行时，不能关闭共享池。
    if (!canShutdownRuntime) {
      if (failure) throw withShutdownFailures(failure);
      if (shutdownFailures.length === 1) throw shutdownFailures[0];
      if (shutdownFailures.length > 1) throw new AggregateError(shutdownFailures, "Browser维护关闭失败");
      throw new Error("Browser共享运行时仍有未核实资源，不能关闭");
    }
    try {
      this.shutdownStage = "runtime";
      if (!this.runtimeShutdownComplete) {
        await this.runtimePool.shutdown();
        this.runtimeShutdownComplete = true;
      }
      this.shutdownStage = "persist";
      await this.persist();
    } catch (error) {
      throw withShutdownFailures(error);
    }
    if (failure) throw withShutdownFailures(failure);
    if (shutdownFailures.length === 1) throw shutdownFailures[0];
    if (shutdownFailures.length > 1) throw new AggregateError(shutdownFailures, "Browser维护关闭失败");
    this.shutdownStage = "complete";
    // TODO：同步阻塞、原生调用强制终止与生产进程退出仍须单独核实。
  }
}
