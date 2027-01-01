import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";

import { assertNetworkCurrent, contextNetworkOptions, validateBrowserNetwork } from "./resources/browserNetwork.js";
import { EventEmitter } from "node:events";
import { randomUUID } from "node:crypto";
import { normalizeBrowserUrl, nowIso } from "./url.js";
import { BrowserPointerController, dispatchKey, insertText } from "./operations/browserInput.js";
import {
  clickElement,
  dragElement,
  handleDialog,
  hoverElement,
  inspectPageElement,
  readBrowserSummary,
  runWithStaleSelectorRecovery,
  runPlaywrightCode,
  screenshotPage,
  typeInPage,
} from "./operations/browserPageActions.js";
import {
  BrowserToolTimeoutError,
  DEFAULT_OPERATION_DRAIN_TIMEOUT_MS,
  DEFAULT_VIEWPORT,
  NAVIGATION_TIMEOUT_MS,
  TOOL_TIMEOUT_MS,
  browserRuntimeFailure,
  withTimeout,
} from "./browserRuntime.js";
import {
  browserDeviceContextOptions,
  browserDeviceEmulationOptions,
  DEFAULT_BROWSER_DEVICE_ORIENTATION,
  DEFAULT_BROWSER_DEVICE_PROFILE,
  DEFAULT_BROWSER_NETWORK_PROFILE,
  getBrowserNetworkProfile,
  listBrowserDeviceProfiles,
  listBrowserNetworkProfiles,
  resolveBrowserDeviceState,
} from "./browserDeviceProfiles.js";
import { BrowserOperationQueue } from "./operations/browserOperationQueue.js";
import { BrowserPageDiagnostics } from "./diagnostics/pageDiagnostics.js";
import { summarizeBrowserStreamMetrics } from "./diagnostics/streamMetrics.js";
import { browserStreamQuality, jpegFrameSize, limitFrameSize } from "./transport/browserStreamQuality.js";
import { BrowserRecording } from "./resources/browserRecording.js";
import { launchPersistentWindow } from "./resources/persistentWindow.js";
import { installHtmlPreview, PREVIEW_ORIGINS } from "./resources/browserHtmlPreview.js";
import {
  captureBrowserCheckpoint,
  restoreBrowserCheckpoint,
} from "./resources/browserCheckpoint.js";

const logger = createRuntimeLogger("browser", "browser.browserSession");

const BROWSER_MODAL_DETECTION_MS = 1000;
const AGENT_LOCK_LEASE_MS = 45_000;
const SOFT_PROTECTION_LEASE_MS = 5 * 60_000;
const PROTECTION_INSPECTION_RETRY_MS = 5_000;
const STREAM_RELAX_DELAY_MS = 5_000;
const STREAM_PROFILES = Object.freeze({
  interactive: Object.freeze({ quality: 65, intervalMs: 32, bytesPerSecond: 225_000 }),
  relaxed: Object.freeze({ quality: 50, intervalMs: 110, bytesPerSecond: 80_000 }),
});

function navigationFailure({ browserId, pageId, requestedUrl, actualUrl, stage, error, publicMessage }) {
  // 保留结构化错误码；Chromium仅提供文本时提取net错误码，不复制原生调用日志。
  const message = error instanceof Error ? error.message : String(error);
  const code = error?.code || /\bnet::(ERR_[A-Z0-9_]+)\b/.exec(message)?.[1]
    || (error?.name === "TimeoutError" ? "navigation_timeout" : "navigation_failed");
  return {
    page_id: pageId,
    requested_url: requestedUrl,
    actual_url: actualUrl,
    message: publicMessage || `打开 ${requestedUrl} 失败: browser_id=${browserId}, page_id=${pageId}, stage=${stage}, code=${code}`,
    occurred_at: nowIso(),
  };
}

function visiblePageUrl(entry, actualUrl) {
  if (actualUrl === "chrome-error://chromewebdata/" && entry?.requestedUrl) {
    return entry.requestedUrl;
  }
  return actualUrl;
}

export class BrowserSession extends EventEmitter {
  constructor({ manager, record }) {
    super();
    this.manager = manager;
    const { network, ...facts } = record;
    validateBrowserNetwork(network);
    this.network = network;
    this.record = {
      viewport: { ...DEFAULT_VIEWPORT },
      viewport_override: null,
      device_profile: DEFAULT_BROWSER_DEVICE_PROFILE,
      device_orientation: DEFAULT_BROWSER_DEVICE_ORIENTATION,
      device_scale_factor_override: null,
      user_agent_override: null,
      touch_simulation_override: null,
      network_profile_id: DEFAULT_BROWSER_NETWORK_PROFILE,
      device_presets: [],
      client_count: 0,
      sequence: 0,
      resource_state: "background",
      resource_policy: "automatic",
      ...facts,
    };
    const baseDeviceState = resolveBrowserDeviceState(
      this.record.device_profile,
      this.record.device_orientation,
    );
    this.record.device_orientation = baseDeviceState.orientation;
    if (this.record.viewport_override === undefined) {
      const storedViewport = this.record.viewport;
      const isCustomViewport = storedViewport
        && (storedViewport.width !== baseDeviceState.viewport.width
          || storedViewport.height !== baseDeviceState.viewport.height);
      this.record.viewport_override = isCustomViewport ? { ...storedViewport } : null;
    }
    this.record.device_scale_factor_override = this.record.device_scale_factor_override ?? null;
    this.record.user_agent_override = this.record.user_agent_override || null;
    this.record.touch_simulation_override = this.record.touch_simulation_override ?? null;
    this.record.network_profile_id = this.record.network_profile_id || DEFAULT_BROWSER_NETWORK_PROFILE;
    this.record.device_presets = Array.isArray(this.record.device_presets)
      ? this.record.device_presets
      : [];
    this.syncDeviceStateRecord();
    if (this.persistent) {
      this.record.recent_activity = (this.record.recent_activity ?? []).slice(-200).map(item =>
        item.status === "running" ? { ...item, status: "unknown" } : item);
    }
    this.browser = null;
    this.browserHandle = null;
    this.context = null;
    this.page = null;
    this.cdpSession = null;
    this.streaming = false;
    this.clients = new Set();
    this.transports = new Map();
    this.transportOwnerRevision = record.transport_owner_revision;
    this.creationCancellationPending = false;
    this.startupPromise = null;
    this.startupCancellationPromise = null;
    this.startupCancellationRequested = false;
    this.refSelectors = new Map();
    this.documentRevision = Number(this.record.document_revision || 0);
    this.operationQueue = new BrowserOperationQueue({
      browserSession: this,
      operationRevision: this.record.operation_revision,
    });
    this.lastFrame = null;
    this.pageEntries = new Map();
    this.screencastFrames = new Map();
    this.activePageId = null;
    this.pageRegistrationPromises = new WeakMap();
    this.pointerController = new BrowserPointerController();
    this.baseUserAgent = null;
    this.basePlatform = null;
    this.deviceEmulationApplied = false;
    /** @type {number|null} 最近取得 context 所属的池内 Chromium 实例代际，首次取得前为 null。 */
    this.chromiumInstanceGeneration = null;
    this.inFlightOperations = 0;
    this.pendingOperations = 0;
    this.pendingAttachRequests = 0;
    this.activeDownloads = 0;
    this.cachedProtectionReasons = [];
    this.cachedHardProtectionReasons = [];
    this.cachedSoftProtectionReasons = [];
    /** @type {Map<string, number>} 保护码到最近一次成功页面检查的Unix毫秒观察时刻。 */
    this.softProtectionObservedAtUnixMsByReason = new Map();
    // 检查失败所产生硬保护的过期时刻；不是重试间隔，也不持有定时任务。
    this.protectionInspectionFailureExpiresAtUnixMs = 0;
    // Node观察时刻，由持久ISO字段恢复；网络记录按一秒节流，WebSocket活动逐次记录。
    this.lastNetworkActivityAtUnixMs = Date.parse(this.record.last_network_activity_at || "") || 0;
    this.lastWebSocketActivityAtUnixMs = Date.parse(this.record.last_websocket_activity_at || "") || 0;
    this.resourceTransition = Promise.resolve();
    this.streamProfile = null;
    this.streamQuality = "balanced";
    this.followWindow = null;
    this.streamTransition = Promise.resolve();
    this.streamRequestedProfile = null;
    this.streamTransitionActiveProfile = null;
    this.streamRelaxTimer = null;
    /** @type {import("./diagnostics/streamMetrics.js").BrowserFrameObservation[]} */
    this.frameObservations = [];
    this.frameSequence = 0;
    /** @type {number|null} 最近attach开始的进程内单调整毫秒；止于下一次帧观察，不持久化。 */
    this.attachRequestedAtMonotonicMs = null;
    this.closingRequested = false;
    this.recoveringTimedOutPageIds = new Set();
    this.timeoutRecovery = Promise.resolve();
  }

  get id() {
    return this.record.browser_id;
  }

  get status() {
    return this.record.status;
  }

  get persistent() {
    return this.record.persistent === true;
  }

  deviceStateOverrides() {
    return {
      ...(this.record.viewport_override ? { viewport: this.record.viewport_override } : {}),
      ...(this.record.device_scale_factor_override !== null
        ? { deviceScaleFactor: this.record.device_scale_factor_override }
        : {}),
      ...(this.record.touch_simulation_override !== null
        ? { touchEnabled: this.record.touch_simulation_override }
        : {}),
      ...(this.record.user_agent_override
        ? { userAgent: this.record.user_agent_override }
        : {}),
    };
  }

  effectiveDeviceState() {
    return resolveBrowserDeviceState(
      this.record.device_profile,
      this.record.device_orientation,
      this.deviceStateOverrides(),
    );
  }

  syncDeviceStateRecord() {
    const state = this.effectiveDeviceState();
    this.record.viewport = { ...state.viewport };
    this.record.device_scale_factor = state.deviceScaleFactor;
    this.record.touch_simulation_enabled = state.hasTouch;
  }

  noteNetworkActivity() {
    const nowUnixMs = Date.now();
    if (nowUnixMs - this.lastNetworkActivityAtUnixMs < 1_000) return;
    this.lastNetworkActivityAtUnixMs = nowUnixMs;
    this.record.last_network_activity_at = new Date(nowUnixMs).toISOString();
  }

  noteWebSocketActivity() {
    const nowUnixMs = Date.now();
    this.lastWebSocketActivityAtUnixMs = nowUnixMs;
    this.record.last_websocket_activity_at = new Date(nowUnixMs).toISOString();
    this.noteNetworkActivity();
  }

  assertPublicAccess() {
    if (this.privateViewer) {
      throw Object.assign(new Error("用户正在原生窗口独占登录，请等待该浏览器停止"), {
        code: "browser_agent_access_locked", statusCode: 423,
      });
    }
  }

  async prepareForOperation({ actor, action }) {
    if (action !== "website-delivery") this.assertPublicAccess();
    if (this.closingRequested) {
      const error = new Error(`浏览器正在关闭，不能开始新操作: browser_id=${this.id}`);
      error.code = "browser_closing";
      throw error;
    }
    this.assertReconciled();
    await this.timeoutRecovery;
    this.pendingOperations += 1;
    try {
      const replaceActivePage = !this.persistent && ["navigate:url", "command:goto", "open-html"].includes(action);
      await this.wake({ reason: `operation:${actor}`, replaceActivePage });
      this.assertReconciled();
      if (!this.persistent && (this.browser || this.context || this.page || this.pageEntries.size > 0)) {
        await this.ensureActivePage();
      }
    } catch (error) {
      this.pendingOperations = Math.max(0, this.pendingOperations - 1);
      throw error;
    }
  }

  async ensureActivePage() {
    const isClosed = (entry) => (
      typeof entry.page.isClosed === "function" && entry.page.isClosed()
    );
    const activeEntry = this.pageEntries.get(this.activePageId);
    if (activeEntry && !isClosed(activeEntry)) {
      if (this.page !== activeEntry.page || this.cdpSession !== activeEntry.cdpSession) {
        await this.activatePage(activeEntry.pageId);
      }
      return activeEntry;
    }

    if (activeEntry && isClosed(activeEntry)) {
      await this.handlePageClosed(activeEntry.pageId, activeEntry.page);
    }
    const replacement = [...this.pageEntries.values()]
      .reverse()
      .find((entry) => !isClosed(entry));
    if (!replacement) {
      throw new Error(`当前没有可用的浏览器标签页: browser_id=${this.id}`);
    }
    await this.activatePage(replacement.pageId);
    return replacement;
  }

  beginOperation(operation) {
    this.pendingOperations = Math.max(0, this.pendingOperations - 1);
    this.inFlightOperations += 1;
    const timestamp = nowIso();
    if (String(operation.actor).startsWith("agent")) {
      this.record.last_agent_operation_at = timestamp;
    } else {
      this.record.last_user_interaction_at = timestamp;
    }
    if (!["frozen", "discarded", "restoring"].includes(this.record.resource_state)) {
      this.record.resource_state = "active";
    }
    if (operation.visible !== false || operation.interactive === true) {
      this.boostScreencast();
    }
  }

  boostScreencast() {
    if (this.streamRelaxTimer) clearTimeout(this.streamRelaxTimer);
    if (this.streaming) {
      void this.queueScreencastProfile("interactive").catch((error) => {
        const message = error instanceof Error ? error.message : String(error);
        this.record.stream_error = `切换交互流失败: ${message}`;
        logger.error(`[browser-session] ${this.record.stream_error}`);
      });
    }
    this.streamRelaxTimer = setTimeout(() => {
      this.streamRelaxTimer = null;
      if (!this.streaming || this.clients.size === 0 || this.inFlightOperations > 0) return;
      void this.queueScreencastProfile("relaxed").catch((error) => {
        const message = error instanceof Error ? error.message : String(error);
        this.record.stream_error = `切换低活动流失败: ${message}`;
        logger.error(`[browser-session] ${this.record.stream_error}`);
      });
    }, STREAM_RELAX_DELAY_MS);
    this.streamRelaxTimer.unref?.();
  }

  endOperation() {
    this.inFlightOperations = Math.max(0, this.inFlightOperations - 1);
    if (this.inFlightOperations === 0
      && this.clients.size === 0
      && this.record.resource_state === "active") {
      this.record.resource_state = "background";
    }
  }

  synchronousHardProtectionReasons() {
    const reasons = [];
    if (this.clients.size > 0) reasons.push("user_attached");
    if (this.pendingAttachRequests > 0) reasons.push("user_attach_pending");
    if (this.pendingOperations > 0) reasons.push("operation_pending");
    if (this.inFlightOperations > 0) reasons.push("operation_in_flight");
    for (const entry of this.pageEntries.values()) {
      if (entry.pendingDialog) reasons.push("dialog_pending");
      if (entry.pendingFileChooser) reasons.push("file_chooser_pending");
    }
    if (this.activeDownloads > 0) reasons.push("download_active");
    if (this.recording?.phase === "recording") reasons.push("recording_active");
    if (this.activeAgentLock()) reasons.push("user_agent_lock");
    return reasons;
  }

  synchronousSoftProtectionReasons() {
    const reasons = [];
    if (this.record.resource_policy === "keep_alive") reasons.push("keep_alive");
    const hasOpenWebSocket = [...this.pageEntries.values()]
      .some((entry) => (entry.webSockets?.size || 0) > 0);
    if (hasOpenWebSocket
      && Date.now() - this.lastWebSocketActivityAtUnixMs <= SOFT_PROTECTION_LEASE_MS) {
      reasons.push("websocket_recent_activity");
    }
    return reasons;
  }

  synchronousProtectionReasons() {
    return [
      ...this.synchronousHardProtectionReasons(),
      ...this.synchronousSoftProtectionReasons(),
    ];
  }

  validCachedSoftProtectionReasons() {
    const nowUnixMs = Date.now();
    return this.cachedSoftProtectionReasons.filter((reason) => {
      if (reason === "keep_alive") return true;
      if (reason === "websocket_recent_activity") {
        return nowUnixMs - this.lastWebSocketActivityAtUnixMs <= SOFT_PROTECTION_LEASE_MS;
      }
      const observedAtUnixMs = this.softProtectionObservedAtUnixMsByReason.get(reason) || 0;
      return observedAtUnixMs > 0 && nowUnixMs - observedAtUnixMs <= SOFT_PROTECTION_LEASE_MS;
    });
  }

  activeInspectionFailureReasons() {
    if (Date.now() >= this.protectionInspectionFailureExpiresAtUnixMs) return [];
    return this.cachedHardProtectionReasons.filter((reason) => (
      String(reason).startsWith("protection_inspection_failed:")
    ));
  }

  protectionEntries(hardReasons, softReasons) {
    const nowUnixMs = Date.now();
    return [
      ...hardReasons.map((code) => ({
        code,
        class: "hard",
        observed_at: new Date(nowUnixMs).toISOString(),
        expires_at: null,
      })),
      ...softReasons.map((code) => ({
        code,
        class: "soft",
        observed_at: new Date(
          code === "websocket_recent_activity"
            ? this.lastWebSocketActivityAtUnixMs
            : (this.softProtectionObservedAtUnixMsByReason.get(code) || nowUnixMs),
        ).toISOString(),
        expires_at: code === "keep_alive"
          ? null
          : new Date(
              (code === "websocket_recent_activity"
                ? this.lastWebSocketActivityAtUnixMs
                : (this.softProtectionObservedAtUnixMsByReason.get(code) || nowUnixMs))
              + SOFT_PROTECTION_LEASE_MS,
            ).toISOString(),
      })),
    ];
  }

  async inspectPageEntryProtectionReasons(entry) {
    try {
      const reasons = [];
      if (entry.page.isClosed()) return reasons;
      const state = await entry.page.evaluate(() => {
        const mediaElements = [...document.querySelectorAll("audio, video")];
        const playingMedia = mediaElements.some((element) => !element.paused && !element.ended);
        const liveMediaStream = mediaElements.some((element) => {
          const stream = element.srcObject;
          return stream instanceof MediaStream
            && stream.getTracks().some((track) => track.readyState === "live");
        });
        return {
          playingMedia,
          liveMediaStream,
          pictureInPicture: document.pictureInPictureElement !== null,
        };
      });
      if (state.playingMedia) reasons.push(`media_playing:${entry.pageId}`);
      if (state.liveMediaStream) reasons.push(`webrtc_media_live:${entry.pageId}`);
      if (state.pictureInPicture) reasons.push(`picture_in_picture:${entry.pageId}`);
      return reasons;
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: "inspect_protection", cause });
    }
  }

  async inspectPageProtectionReasons() {
    const reasons = [];
    for (const entry of this.pageEntries.values()) {
      reasons.push(...await this.inspectPageEntryProtectionReasons(entry));
    }
    return reasons;
  }

  /** 只读取当前已知保护事实，不执行页面脚本或组装完整展示态。 */
  resourcePolicySnapshot() {
    const hardReasons = this.synchronousHardProtectionReasons();
    const softReasons = this.synchronousSoftProtectionReasons();
    if (this.record.resource_state === "frozen") {
      hardReasons.push(...this.cachedHardProtectionReasons);
      softReasons.push(...this.validCachedSoftProtectionReasons());
    } else if (["active", "background"].includes(this.record.resource_state)) {
      hardReasons.push(...this.activeInspectionFailureReasons());
    }
    const uniqueHardReasons = [...new Set(hardReasons)];
    const uniqueSoftReasons = [...new Set(softReasons)];
    return {
      browser_id: this.id,
      resource_state: this.record.resource_state,
      resource_policy: this.record.resource_policy,
      client_count: this.clients.size,
      created_at: this.record.created_at,
      last_user_interaction_at: this.record.last_user_interaction_at,
      last_agent_operation_at: this.record.last_agent_operation_at,
      last_attach_at: this.record.last_attach_at,
      frozen_at: this.record.frozen_at,
      resource_protections: this.protectionEntries(uniqueHardReasons, uniqueSoftReasons),
      resource_hard_protection_reasons: uniqueHardReasons,
      resource_soft_protection_reasons: uniqueSoftReasons,
      resource_protection_reasons: [...new Set([...uniqueHardReasons, ...uniqueSoftReasons])],
    };
  }

  /** 冻结前实际检查页面并刷新保护缓存，返回本次检查后的资源快照。 */
  async inspectResourceSnapshot() {
    const hardReasons = this.synchronousHardProtectionReasons();
    const softReasons = this.synchronousSoftProtectionReasons();
    if (["active", "background"].includes(this.record.resource_state)
      && this.browser
      && this.context) {
      try {
        const inspectedSoftReasons = await this.inspectPageProtectionReasons();
        for (const reason of [...this.softProtectionObservedAtUnixMsByReason.keys()]) {
          if (reason !== "keep_alive" && reason !== "websocket_recent_activity") {
            this.softProtectionObservedAtUnixMsByReason.delete(reason);
          }
        }
        const observedAtUnixMs = Date.now();
        for (const reason of inspectedSoftReasons) {
          this.softProtectionObservedAtUnixMsByReason.set(reason, observedAtUnixMs);
        }
        softReasons.push(...inspectedSoftReasons);
        this.protectionInspectionFailureExpiresAtUnixMs = 0;
      } catch (error) {
        logger.error("[browser-session] 资源保护检查失败", { browser_id: this.id }, error);
        hardReasons.push("protection_inspection_failed:stage=inspect_protection");
        this.protectionInspectionFailureExpiresAtUnixMs = Date.now() + PROTECTION_INSPECTION_RETRY_MS;
      }
    } else if (this.record.resource_state === "frozen") {
      hardReasons.push(...this.cachedHardProtectionReasons);
      softReasons.push(...this.validCachedSoftProtectionReasons());
    }
    this.cachedHardProtectionReasons = [...new Set(hardReasons)];
    this.cachedSoftProtectionReasons = [...new Set(softReasons)];
    this.cachedProtectionReasons = [
      ...this.cachedHardProtectionReasons,
      ...this.cachedSoftProtectionReasons,
    ];
    return {
      ...this.snapshot(),
      resource_protections: this.protectionEntries(
        this.cachedHardProtectionReasons,
        this.cachedSoftProtectionReasons,
      ),
      resource_hard_protection_reasons: this.cachedHardProtectionReasons,
      resource_soft_protection_reasons: this.cachedSoftProtectionReasons,
      resource_protection_reasons: this.cachedProtectionReasons,
    };
  }

  async runResourceTransition(callback) {
    const execution = this.resourceTransition.then(callback);
    this.resourceTransition = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  async exposeResourceTransitionFailure(error) {
    this.record.resource_transition_error = error instanceof Error ? error.message : String(error);
    this.record.updated_at = nowIso();
    await this.manager.persist();
    this.emit("state", this.snapshot());
  }

  assertNoHardProtectionDuringTransition(stage) {
    const reasons = this.synchronousHardProtectionReasons();
    if (reasons.length === 0) return;
    const error = new Error(
      `浏览器资源转换期间出现hard保护: browser_id=${this.id}, stage=${stage}, reasons=${reasons.join(",")}`,
    );
    error.code = "browser_resource_protected_during_transition";
    throw error;
  }

  async freeze({
    reason = "resource_policy",
    allowSoftProtection = false,
    allowHardProtection = false,
  } = {}) {
    if (this.persistent) throw new Error("持久浏览器不使用临时页面冻结及检查点");
    return await this.runResourceTransition(async () => {
      this.assertReconciled();
      if (this.record.resource_state === "frozen") return this.snapshot();
      this.assertRunning();
      const state = await this.inspectResourceSnapshot();
      const blockingReasons = [
        ...(allowHardProtection ? [] : state.resource_hard_protection_reasons),
        ...(allowSoftProtection ? [] : state.resource_soft_protection_reasons),
      ];
      if (blockingReasons.length > 0) {
        const error = new Error(
          `浏览器当前不能冻结: browser_id=${this.id}, reasons=${blockingReasons.join(",")}`,
        );
        error.code = "browser_resource_protected";
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      let checkpoint;
      let checkpointWrite;
      try {
        ({ checkpoint, checkpointWrite } = await this.manager.runCheckpointCapture(async () => {
          const captured = await captureBrowserCheckpoint(this);
          const refreshedState = await this.inspectResourceSnapshot();
          const refreshedBlockingReasons = [
            ...(allowHardProtection ? [] : refreshedState.resource_hard_protection_reasons),
            ...(allowSoftProtection ? [] : refreshedState.resource_soft_protection_reasons),
          ];
          if (refreshedBlockingReasons.length > 0) {
            const error = new Error(
              `浏览器检查点捕获期间出现新的保护状态: browser_id=${this.id}, reasons=${refreshedBlockingReasons.join(",")}`,
            );
            error.code = "browser_resource_protected_during_transition";
            throw error;
          }
          const write = await this.manager.stateStore.writeCheckpoint(this.id, captured);
          return { checkpoint: captured, checkpointWrite: write };
        }));
      } catch (error) {
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      this.record.checkpoint = {
        version: checkpoint.version,
        size_bytes: checkpointWrite.size_bytes,
        created_at: checkpoint.created_at,
        capabilities: checkpoint.capabilities,
      };
      const changedProtectionReasons = [
        ...(allowHardProtection ? [] : this.synchronousHardProtectionReasons()),
        ...(allowSoftProtection ? [] : this.synchronousSoftProtectionReasons()),
      ];
      if (changedProtectionReasons.length > 0) {
        const error = new Error(
          `浏览器冻结准备期间出现新的保护状态: browser_id=${this.id}, reasons=${changedProtectionReasons.join(",")}`,
        );
        error.code = "browser_resource_protected_during_transition";
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      const previousState = this.record.resource_state;
      this.record.resource_state = "freezing";
      this.record.resource_transition_reason = reason;
      this.emit("state", this.snapshot());
      const frozenEntries = [];
      let streamStopped = !this.streaming;
      try {
        if (this.streaming) await this.stopScreencast();
        streamStopped = true;
        for (const entry of this.pageEntries.values()) {
          if (!allowHardProtection) {
            this.assertNoHardProtectionDuringTransition("before_suspend_rendering");
          }
          if (!allowSoftProtection) {
            const entrySoftReasons = await this.inspectPageEntryProtectionReasons(entry);
            if (entrySoftReasons.length > 0) {
              const error = new Error(
                `浏览器冻结期间出现新的soft保护: browser_id=${this.id}, reasons=${entrySoftReasons.join(",")}`,
              );
              error.code = "browser_resource_protected_during_transition";
              throw error;
            }
          }
          frozenEntries.push(entry);
          await this.suspendPageRendering(entry);
          if (!allowHardProtection) {
            this.assertNoHardProtectionDuringTransition("before_lifecycle_freeze");
          }
          await this.sendResourceCommand(entry, "Page.setWebLifecycleState", { state: "frozen" });
          if (!allowHardProtection) {
            this.assertNoHardProtectionDuringTransition("before_disable_script");
          }
          await this.sendResourceCommand(entry, "Emulation.setScriptExecutionDisabled", { value: true });
        }
      } catch (error) {
        const rollback = await Promise.allSettled(
          frozenEntries.map((entry) => this.resumePageRendering(entry)),
        );
        const rollbackErrors = rollback.flatMap((result) => result.status === "rejected" ? [result.reason] : []);
        if (streamStopped && rollbackErrors.length === 0) {
          this.record.resource_state = previousState;
        } else {
          this.record.reconciliation_status = "unknown";
        }
        const failure = rollbackErrors.length === 0 ? error : new AggregateError(
          [error, ...rollbackErrors],
          `浏览器冻结失败且恢复未核实: ${[error, ...rollbackErrors].map((item) => item instanceof Error ? item.message : String(item)).join("; ")}`,
        );
        await this.exposeResourceTransitionFailure(failure);
        throw failure;
      }
      this.record.resource_state = "frozen";
      this.record.frozen_at = nowIso();
      this.record.resource_transition_error = null;
      this.record.updated_at = this.record.frozen_at;
      await this.manager.persist();
      this.manager.notifyWorkspaceChange(this.id);
      this.emit("state", this.snapshot());
      return this.snapshot();
    });
  }

  async wake({ reason = "resource_access", replaceActivePage = false } = {}) {
    return await this.runResourceTransition(async () => {
      this.assertReconciled();
      if (!["frozen", "discarded"].includes(this.record.resource_state)) return this.snapshot();
      const previousState = this.record.resource_state;
      const previousStatus = this.record.status;
      if (previousState === "frozen") this.assertRunning();
      if (previousState === "discarded" && !["running", "lost"].includes(this.record.status)) {
        throw new Error(`已冷回收的浏览器状态非法: browser_id=${this.id}, status=${this.record.status}`);
      }
      if (previousState === "discarded") assertNetworkCurrent(this.network);
      this.record.resource_state = "restoring";
      this.record.resource_transition_reason = reason;
      this.emit("state", this.snapshot());
      try {
        if (previousState === "discarded") {
          const checkpoint = await this.manager.stateStore.readCheckpoint(this.id);
          if (!checkpoint) {
            throw new Error(`浏览器检查点不存在: browser_id=${this.id}`);
          }
          await restoreBrowserCheckpoint(this, checkpoint, { replaceActivePage });
          this.record.discarded_pages = null;
          this.record.runtime_generation = this.chromiumInstanceGeneration;
        } else {
          for (const entry of this.pageEntries.values()) {
            await this.resumePageRendering(entry);
            entry.lastFrame = null;
          }
        }
      } catch (error) {
        if (previousState === "frozen" || this.record.reconciliation_status === "unknown") {
          this.record.reconciliation_status = "unknown";
        } else {
          this.record.status = previousStatus;
          this.record.resource_state = previousState;
        }
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      this.lastFrame = null;
      this.record.status = "running";
      this.record.ended_at = null;
      this.record.error_message = null;
      this.cachedProtectionReasons = [];
      this.cachedHardProtectionReasons = [];
      this.cachedSoftProtectionReasons = [];
      this.softProtectionObservedAtUnixMsByReason.clear();
      this.record.resource_state = this.clients.size > 0 || this.inFlightOperations > 0
        ? "active"
        : "background";
      this.record.last_wake_at = nowIso();
      this.record.resource_transition_error = null;
      this.record.updated_at = this.record.last_wake_at;
      await this.manager.persist();
      this.manager.notifyWorkspaceChange(this.id);
      this.emit("state", this.snapshot());
      return this.snapshot();
    });
  }

  async discard({
    reason = "resource_policy",
    allowSoftProtection = false,
    allowHardProtection = false,
  } = {}) {
    if (this.persistent) throw new Error("持久浏览器只允许显式停止，不执行页面冷回收");
    return await this.runResourceTransition(async () => {
      this.assertReconciled();
      if (this.record.resource_state === "discarded") return this.snapshot();
      if (this.record.resource_state !== "frozen") {
        const error = new Error(`浏览器必须先冻结才能冷回收: browser_id=${this.id}, state=${this.record.resource_state}`);
        error.code = "browser_must_be_frozen_before_discard";
        throw error;
      }
      const reasons = [
        ...(allowHardProtection ? [] : this.synchronousHardProtectionReasons()),
        ...(allowHardProtection ? [] : this.cachedHardProtectionReasons),
        ...(allowSoftProtection
          ? []
          : [...this.synchronousSoftProtectionReasons(), ...this.validCachedSoftProtectionReasons()]),
      ];
      if (reasons.length > 0) {
        const error = new Error(`浏览器当前不能冷回收: browser_id=${this.id}, reasons=${reasons.join(",")}`);
        error.code = "browser_resource_protected";
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      const checkpoint = await this.manager.stateStore.readCheckpoint(this.id);
      if (!checkpoint) {
        const error = new Error(`浏览器冷回收检查点不存在: browser_id=${this.id}`);
        error.code = "browser_checkpoint_unavailable";
        throw error;
      }
      const changedProtectionReasons = [
        ...(allowHardProtection ? [] : this.synchronousHardProtectionReasons()),
        ...(allowHardProtection ? [] : this.cachedHardProtectionReasons),
        ...(allowSoftProtection
          ? []
          : [...this.synchronousSoftProtectionReasons(), ...this.validCachedSoftProtectionReasons()]),
      ];
      if (changedProtectionReasons.length > 0) {
        const error = new Error(
          `浏览器冷回收准备期间出现新的保护状态: browser_id=${this.id}, reasons=${changedProtectionReasons.join(",")}`,
        );
        error.code = "browser_resource_protected_during_transition";
        await this.exposeResourceTransitionFailure(error);
        throw error;
      }
      this.record.resource_state = "discarding";
      this.record.resource_transition_reason = reason;
      this.emit("state", this.snapshot());
      await this.releaseRuntime();
      this.record.resource_state = "discarded";
      this.record.discarded_at = nowIso();
      this.record.discarded_pages = checkpoint.pages.map((page) => ({
        page_id: page.page_id,
        title: page.title || "无标题",
        url: page.requested_url || page.url,
        actual_url: page.url,
        navigation_error: null,
        active: page.page_id === checkpoint.active_page_id,
        created_at: page.created_at,
      }));
      this.record.resource_transition_error = null;
      this.record.updated_at = this.record.discarded_at;
      this.cachedProtectionReasons = [];
      this.cachedHardProtectionReasons = [];
      this.cachedSoftProtectionReasons = [];
      this.softProtectionObservedAtUnixMsByReason.clear();
      await this.manager.persist();
      this.manager.notifyWorkspaceChange(this.id);
      this.emit("state", this.snapshot());
      return this.snapshot();
    });
  }

  async checkpointForManagerShutdown(
    reason,
    { operationDrainTimeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS } = {},
  ) {
    this.closingRequested = true;
    if (!await this.operationQueue.drain(operationDrainTimeoutMs)) {
      const error = new Error(
        `浏览器关闭前已接纳操作未能排空: browser_id=${this.id}, pending=${this.pendingOperations}, in_flight=${this.inFlightOperations}`,
      );
      error.code = "browser_shutdown_operation_drain_timeout";
      throw error;
    }
    if (this.record.resource_state === "discarded") return this.snapshot();
    this.clients.clear();
    this.pendingAttachRequests = 0;
    this.record.agent_access_locked = false;
    this.record.agent_lock_owner_id = null;
    this.record.agent_lock_expires_at = null;
    if (this.record.resource_state !== "frozen") {
      await this.freeze({
        reason,
        allowSoftProtection: true,
        allowHardProtection: true,
      });
    }
    await this.discard({
      reason,
      allowSoftProtection: true,
      allowHardProtection: true,
    });
    this.record.release_reason = reason;
    this.record.updated_at = nowIso();
    await this.manager.persist();
    return this.snapshot();
  }

  async markManagerShutdownCheckpointFailed(reason, error) {
    this.closingRequested = true;
    const previousStatus = this.record.status;
    const previousEndedAt = this.record.ended_at;
    this.record.resource_state = "lost";
    this.record.reconciliation_status = "unknown";
    this.record.release_reason = `${reason}_checkpoint_failed`;
    this.record.error_message = error instanceof Error ? error.message : String(error);
    this.record.updated_at = nowIso();
    try {
      await this.releaseRuntime();
      this.clients.clear();
      // 捕获失败不代表旧检查点失效。保留已发布文件，冷启动时按原身份认证。
      if (!this.manager.stateStore.hasCheckpoint(this.id)) this.record.checkpoint = null;
      this.record.discarded_pages = null;
      this.record.status = "lost";
      this.record.ended_at = nowIso();
      await this.manager.persist();
      this.emit("state", this.snapshot());
      return this.snapshot();
    } catch (cleanupError) {
      // 收尾未完成不能提前落为终态，否则下一次Manager关闭会跳过原资源。
      this.record.status = previousStatus;
      this.record.ended_at = previousEndedAt;
      try {
        await this.manager.persist();
      } catch (persistError) {
        throw new AggregateError([cleanupError, persistError],
          `浏览器失败收尾与未知状态保存均失败: browser_id=${this.id}`, { cause: cleanupError });
      }
      throw cleanupError;
    }
  }

  async suspendPageRendering(entry) {
    // 显式暂停活动动画：仅将动画时钟置零仍会唤醒合成线程，启用 CSS 检查又会等待预览样式。
    entry.frozenAnimations = await entry.page.evaluateHandle(() =>
      document.getAnimations().filter(animation => animation.playState === "running"));
    await entry.frozenAnimations.evaluate(animations => {
      for (const animation of animations) animation.pause();
    });
  }

  async resumePageRendering(entry) {
    await this.sendResourceCommand(entry, "Emulation.setScriptExecutionDisabled", { value: false });
    await this.sendResourceCommand(entry, "Page.setWebLifecycleState", { state: "active" });
    const animations = entry.frozenAnimations;
    if (animations) {
      entry.frozenAnimations = undefined;
      try {
        await animations.evaluate(items => {
          for (const animation of items) if (animation.playState === "paused") animation.play();
        });
      } finally {
        await animations.dispose();
      }
    }
  }

  async sendResourceCommand(entry, method, params) {
    try {
      return await entry.cdpSession.send(method, params);
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: method, cause });
    }
  }

  async handleChromiumDisconnect(chromiumInstanceGeneration) {
    if (chromiumInstanceGeneration !== this.chromiumInstanceGeneration
      || this.record.status !== "running"
      || this.record.resource_state === "discarded"
      || !this.context) return;
    this.browser = null;
    this.browserHandle = null;
    this.context = null;
    this.page = null;
    this.cdpSession = null;
    this.deviceEmulationApplied = false;
    this.pageEntries.clear();
    this.activePageId = null;
    this.record.status = "lost";
    this.record.resource_state = "lost";
    this.record.release_reason = "shared_browser_runtime_disconnected";
    this.record.error_message = `共享 Chromium 运行时意外断开: generation=${chromiumInstanceGeneration}`;
    this.record.ended_at = nowIso();
    this.record.updated_at = this.record.ended_at;
    await this.manager.persist();
    this.emit("state", this.snapshot());
  }

  async start() {
    // 原创建只执行一次；管理取消必须等待它取得迟到context并完成原失败收尾。
    this.startupPromise ??= this.startRuntime();
    try {
      return await this.startupPromise;
    } finally {
      this.startupPromise = null;
    }
  }

  async reopenPersistent() {
    assertNetworkCurrent(this.network);
    this.record.status = "created";
    this.record.reconciliation_status = "unknown";
    this.record.error_message = null;
    this.record.ended_at = null;
    this.record.started_at = null;
    this.closingRequested = false;
    this.startupCancellationRequested = false;
    this.startupCancellationPromise = null;
    await this.manager.persist();
    return await this.start();
  }

  assertStartupNotCancelled() {
    if (!this.startupCancellationRequested) return;
    const error = new Error(`Browser创建已由管理操作取消: browser_id=${this.id}`);
    error.code = "browser_creation_cancelled";
    error.statusCode = 409;
    throw error;
  }

  async cancelStartup() {
    if (!this.startupPromise) {
      // TODO（5.2）：冷记录没有原执行/context身份，不能据空句柄签发终态证明。
      throw new Error(`Browser原创建执行不可用，仍须核实: browser_id=${this.id}`);
    }
    this.startupCancellationRequested = true;
    this.closingRequested = true;
    this.startupCancellationPromise ??= (async () => {
      const [released, started] = await Promise.allSettled([
        this.runResourceTransition(() => this.releaseRuntime()), this.startupPromise,
      ]);
      if (released.status === "rejected") {
        if (started.status === "rejected") {
          throw new AggregateError([released.reason, started.reason],
            `Browser取消创建与原创建收尾失败: browser_id=${this.id}`, { cause: released.reason });
        }
        throw released.reason;
      }
      if (started.status === "rejected" && started.reason.creationReceipt?.outcome === "failed"
        && this.record.status === "failed" && this.record.reconciliation_status === "verified") {
        return this.snapshot();
      }
      if (started.status === "rejected") throw started.reason;
      throw new Error(`Browser取消创建未取得原执行的停止证明: browser_id=${this.id}`);
    })();
    return await this.startupCancellationPromise;
  }

  async startRuntime() {
    if (this.browser) {
      return this.snapshot();
    }
    try {
      this.assertStartupNotCancelled();
      const deviceOptions = browserDeviceContextOptions(
        this.record.device_profile,
        this.record.device_orientation,
        this.record.viewport_override,
        this.deviceStateOverrides(),
      );
      await this.acquireRuntime({
        ...deviceOptions,
        ignoreHTTPSErrors: true,
      });
      this.assertStartupNotCancelled();
      const restored = this.persistent ? this.context.pages().filter(page => this.isWebPage(page)) : [];
      const initialPage = restored[0] ?? await this.createRuntimePage(this.id);
      const initial = await this.registerPage(initialPage);
      for (const page of restored.slice(1)) await this.registerPage(page, { activate: false });
      if (!this.persistent && !deviceOptions.isMobile) {
        let browserDefaults;
        try {
          browserDefaults = await initialPage.evaluate(() => ({
            userAgent: navigator.userAgent,
            platform: navigator.platform,
          }));
        } catch (cause) {
          throw browserRuntimeFailure({ browserId: this.id, pageId: initial.pageId, stage: "read_browser_defaults", cause });
        }
        this.baseUserAgent = browserDefaults.userAgent;
        this.basePlatform = browserDefaults.platform;
      }
      if (!this.persistent) {
        this.deviceEmulationApplied = true;
        await this.applyDeviceEmulation(initial);
      }
      this.assertStartupNotCancelled();
      this.bindContextPageEvents();
      this.record.status = "running";
      this.record.resource_state = "background";
      this.record.runtime_generation = this.chromiumInstanceGeneration;
      this.record.started_at = this.record.started_at || nowIso();
      if (!this.persistent) await this.goto(this.record.url || "about:blank");
      else {
        if (!this.browser.isConnected() || this.nativeWindow.displayExited()) {
          throw new Error("持久 Chromium 未能保持运行");
        }
        this.record.reconciliation_status = "verified";
        await this.syncAndEmitState();
        if (!this.browser?.isConnected() || this.nativeWindow?.displayExited()) {
          throw new Error("持久 Chromium 在启动完成前已退出");
        }
      }
      this.assertStartupNotCancelled();
      this.record.reconciliation_status = "verified";
      return this.snapshot();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      try {
        await this.failStartup(message);
      } catch (cleanupError) {
        const failure = new AggregateError(
          [error, cleanupError],
          `浏览器启动失败且清理失败: ${message}; ${cleanupError.message}`,
          { cause: error },
        );
        failure.code = error.code;
        failure.statusCode = error.statusCode;
        throw failure;
      }
      error.creationReceipt = {
        resource_id: this.id, workspace_id: this.record.workspace_id,
        owner_revision: this.transportOwnerRevision, outcome: "failed", resource: this.snapshot(),
      };
      throw error;
    }
  }

  async acquireRuntime(options) {
    let runtime;
    try {
      if (this.persistent) {
        const window = await launchPersistentWindow(this.manager.stateStore.profilePath(this.id), this.network);
        this.nativeWindow = window;
        const browser = window.context.browser();
        runtime = {
          context: window.context, browser, browserHandle: browser,
          chromiumInstanceGeneration: randomUUID(),
        };
        const unexpectedExit = () => {
          if (this.nativeWindow !== window || this.closingRequested || this.status !== "running") return;
          void this.close({ reason: "persistent_chromium_exited" }).catch(error => {
            logger.error("持久 Chromium 意外退出后未能核实资源释放", { browser_id: this.id }, error);
          }).finally(() => {
            this.manager.notifyWorkspaceChange(this.id);
          });
        };
        window.context.once("close", unexpectedExit);
        void window.exited.then(unexpectedExit);
      } else {
        runtime = await this.manager.runtimePool.acquireContext({ ...options, ...contextNetworkOptions(this.network) });
      }
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, stage: "acquire_context", cause });
    }
    this.browser = runtime.browser;
    this.browserHandle = runtime.browserHandle;
    this.context = runtime.context;
    await this.context.route(PREVIEW_ORIGINS, route => route.abort());
    this.chromiumInstanceGeneration = runtime.chromiumInstanceGeneration;
  }

  async createRuntimePage(pageId = null) {
    try {
      return await this.context.newPage();
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "create_page", cause });
    }
  }

  bindContextPageEvents() {
    if (!this.context) throw new Error(`浏览器 context 尚未建立: browser_id=${this.id}`);
    const context = this.context;
    context.on("page", (page) => {
      if (this.context !== context || !this.browser) return;
      if ([...this.pageEntries.values()].some((entry) => entry.page === page)) {
        return;
      }
      const registration = this.registerPage(page, { activate: !this.persistent });
      void registration.catch((error) => {
        if (this.context !== context || !this.browser) return;
        this.record.error_message = error.message;
        this.emit("state", this.snapshot());
      });
    });
  }

  async releaseRuntime() {
    const context = this.context;
    let stage = "drain_screencast_frames";
    try {
      await this.drainScreencastFrames([...this.pageEntries.values()]);
      stage = "finalize_captures";
      await this.finishRecording({ reason: "runtime_released" });
      const active = this.pageEntries.get(this.activePageId);
      this.record.preview_reopen = active?.htmlPreview?.entry || active?.reopenHtml || this.record.preview_reopen;
      for (const entry of this.pageEntries.values()) await this.clearHtmlPreview(entry);
      this.browser = null;
      this.browserHandle = null;
      this.page = null;
      this.cdpSession = null;
      this.deviceEmulationApplied = false;
      this.streaming = false;
      this.pageEntries.clear();
      this.activePageId = null;
      this.lastFrame = null;
      if (this.streamRelaxTimer) clearTimeout(this.streamRelaxTimer);
      this.streamRelaxTimer = null;
      this.streamProfile = null;
      this.frameObservations = [];
      stage = "reset_pointer";
      await this.pointerController.reset();
      stage = "release_context";
      if (this.nativeWindow) {
        await this.nativeWindow.close();
        this.nativeWindow = null;
      } else if (context && !this.persistent) {
        await this.manager.runtimePool.releaseContext(context);
      }
    } catch (cause) {
      const error = browserRuntimeFailure({ browserId: this.id, stage, cause });
      this.record.reconciliation_status = "unknown";
      await this.exposeResourceTransitionFailure(error);
      throw error;
    }
    this.context = null;
    this.privateViewer = null;
    this.websiteConfirmation = null;
  }

  // 非 canonical 身份：Node 进程（无 crypto.randomUUIDv7）生成的 page_/* 本地 id
  // 允许继续使用 v4，不进入 canonical 校验器命名空间。
  async registerPage(page, { activate = true } = {}) {
    const pendingRegistration = this.pageRegistrationPromises.get(page);
    if (pendingRegistration) {
      const existing = await pendingRegistration;
      if (activate) {
        await this.activatePage(existing.pageId);
      }
      return existing;
    }
    const pageId = `page_${randomUUID().replaceAll("-", "")}`;
    const registration = this._registerPage(page, { pageId, activate }).catch((cause) => {
      const error = new Error(`注册浏览器标签页失败: browser_id=${this.id}, page_id=${pageId}, stage=register_page`, { cause });
      // 原有协议拒绝码与HTTP分类不因原生异常正文退出普通响应而改变。
      error.code = cause?.code;
      error.statusCode = cause?.statusCode;
      logger.error("[browser-session] 注册浏览器标签页失败", { browser_id: this.id, page_id: pageId }, cause);
      throw error;
    });
    this.pageRegistrationPromises.set(page, registration);
    try {
      // 弹出页由context事件接纳，也须由原执行集合排空，不能先发布关闭终态。
      return await this.operationQueue.track(registration);
    } finally {
      if (this.pageRegistrationPromises.get(page) === registration) {
        this.pageRegistrationPromises.delete(page);
      }
    }
  }

  async _registerPage(page, { pageId, activate }) {
    const existing = [...this.pageEntries.values()].find((entry) => entry.page === page);
    if (existing) {
      if (activate) {
        await this.activatePage(existing.pageId);
      }
      return existing;
    }
    const context = this.context;
    const cdpSession = await context.newCDPSession(page);
    await Promise.all([
      cdpSession.send("Page.enable"),
      cdpSession.send("Runtime.enable"),
      cdpSession.send("Network.enable"),
    ]);
    const entry = {
      pageId,
      page,
      cdpSession,
      documentRevision: 0,
      refSelectors: new Map(),
      lastFrame: null,
      streaming: false,
      title: "",
      url: page.url(),
      actualUrl: page.url(),
      requestedUrl: page.url(),
      navigationError: null,
      createdAt: nowIso(),
      webSockets: new Set(),
      ...(this.persistent ? { pointerController: new BrowserPointerController() } : {}),
    };
    if (this.deviceEmulationApplied) {
      await this.applyDeviceEmulation(entry);
    }
    if (this.context !== context || !this.browser) {
      throw new Error("浏览器标签页注册所属context已释放，不能发布迟到页面");
    }
    entry.diagnostics = new BrowserPageDiagnostics(page);
    this.pageEntries.set(pageId, entry);
    if (this.persistent && this.isWebPage(page)) this.noteNativePageChange(entry, "page_opened");
    cdpSession.on("Page.screencastFrame", (event) => {
      this.receiveScreencastFrame(event, entry);
    });
    cdpSession.on("Network.webSocketCreated", ({ requestId }) => {
      entry.webSockets.add(requestId);
      this.noteWebSocketActivity();
    });
    cdpSession.on("Network.webSocketClosed", ({ requestId }) => {
      entry.webSockets.delete(requestId);
      this.noteWebSocketActivity();
    });
    cdpSession.on("Network.webSocketFrameReceived", () => this.noteWebSocketActivity());
    cdpSession.on("Network.webSocketFrameSent", () => this.noteWebSocketActivity());
    page.on("framenavigated", (frame) => {
      if (frame !== page.mainFrame()) {
        return;
      }
      if (entry.htmlPreview && !frame.url().startsWith(`${entry.htmlPreview.origin}/`)) {
        void this.clearHtmlPreview(entry).catch(error => logger.error("工作区 HTML 预览退出失败", error));
      }
      const documentRevision = ++entry.documentRevision;
      entry.lastFrame = null;
      // 旧文档异步返回时只能写入旧索引。
      entry.refSelectors = new Map();
      if (this.activePageId === pageId) this.refSelectors = entry.refSelectors;
      if (this.persistent && this.isWebPage(page)) this.noteNativePageChange(entry, "page_navigation");
      if (this.persistent) void this.refreshPageStreams().catch(error => logger.error("更新标签页画面源失败", error));
      const active = this.activePageId === pageId;
      if (active) {
        this.lastFrame = null;
        this.documentRevision = documentRevision;
        this.record.document_revision = this.documentRevision;
      }
      if (!active && !this.persistent) return;
      const navigation = this.syncAndEmitState({ entry, persist: false }).then(() => {
        if (active) this.manager.schedulePersist();
      });
      // Chromium 可能不返回已被后续导航替换的截图。补帧是显示读取，撤权只等待原页面状态结算。
      void this.operationQueue.track(navigation).then(async () => {
        if (entry.documentRevision === documentRevision && !entry.lastFrame) {
          await this.captureCurrentPageFrame(entry, null, { navigation: true });
        }
      }).catch(error =>
        logger.error("发布浏览器导航状态或画面失败", { browser_id: this.id, page_id: pageId }, error));
    });
    page.on("request", (request) => {
      this.noteNetworkActivity();
      if (!request.isNavigationRequest() || request.frame() !== page.mainFrame()) {
        return;
      }
      entry.requestedUrl = request.url();
      // 重定向仍是同一次导航，不能把该导航已经判定的失败清掉。
      if (!request.redirectedFrom()) entry.navigationError = null;
    });
    const reportNavigationFailure = (requestedUrl, error, stage, publicMessage) => {
      entry.requestedUrl = requestedUrl;
      entry.navigationError = navigationFailure({
        browserId: this.id,
        pageId,
        requestedUrl,
        actualUrl: page.url(),
        error,
        stage,
        publicMessage,
      });
      logger.error(
        `[browser-session] 主文档导航失败: browser_id=${this.id} page_id=${pageId} url=${requestedUrl} error=${error}`,
      );
      if (this.activePageId === pageId) {
        // 失败回执不等待正在导航的渲染器读取标题；页面真正提交时再同步标题。
        entry.actualUrl = this.record.actual_url = page.url();
        entry.url = this.record.url = visiblePageUrl(entry, entry.actualUrl);
        this.record.navigation_error = entry.navigationError;
        this.emit("state", this.snapshot());
        this.manager.schedulePersist();
      }
    };
    page.on("response", (response) => {
      const request = response.request();
      if (!entry.htmlPreview || ![301, 302, 303, 307, 308].includes(response.status())
        || !request.isNavigationRequest() || request.frame() !== page.mainFrame()) return;
      const location = response.headers().location;
      if (!location || !URL.canParse(location, request.url())) return;
      const destination = new URL(location, request.url()).href;
      if (PREVIEW_ORIGINS.test(destination)) {
        // 渲染器不一定为被拒的重定向段提供及时的 requestfailed；原文件读授权已在离开时终止。
        reportNavigationFailure(destination, "preview_redirect_denied", "preview_redirect",
          "工作区 HTML 不允许通过重定向打开，请显式选择文件");
      }
    });
    page.on("requestfailed", (request) => {
      if (!request.isNavigationRequest() || request.frame() !== page.mainFrame()) return;
      const requestedUrl = request.url() || entry.requestedUrl || page.url();
      if (entry.navigationError?.requested_url === requestedUrl) return;
      reportNavigationFailure(requestedUrl, request.failure()?.errorText || "未知网络错误", "request_failed");
    });
    page.on("domcontentloaded", () => {
      if (this.persistent && this.activePageId !== pageId) {
        void this.syncAndEmitState({ entry, persist: false }).catch(error => logger.error("读取标签页变化失败", error));
      } else if (this.activePageId === pageId) {
        void this.syncAndEmitState({ persist: false }).then(() => this.manager.schedulePersist());
      }
    });
    page.on("load", () => {
      if (this.persistent && this.activePageId !== pageId) {
        void this.syncAndEmitState({ entry, persist: false }).catch(error => logger.error("读取标签页变化失败", error));
      } else if (this.activePageId === pageId) {
        void this.syncAndEmitState({ persist: false }).then(() => this.manager.schedulePersist());
      }
    });
    page.on("dialog", (dialog) => {
      entry.pendingDialog = {
        type: dialog.type(),
        message: dialog.message(),
        defaultValue: dialog.defaultValue(),
        pageId,
        dialog,
      };
      this.emit("browser-modal", { kind: "dialog", pageId });
      if (this.persistent) { this.emit("state", this.snapshot()); return; }
      void this.activatePage(pageId).catch((error) => {
        const message = error instanceof Error ? error.message : String(error);
        this.record.resource_transition_error = `激活浏览器对话框标签页失败: page_id=${pageId}, error=${message}`;
        logger.error(`[browser-session] ${this.record.resource_transition_error}`, error);
        return this.manager.persist();
      });
    });
    page.on("filechooser", (fileChooser) => {
      entry.pendingFileChooser = fileChooser;
      this.emit("browser-modal", { kind: "filechooser", pageId });
      if (this.persistent) { this.emit("state", this.snapshot()); return; }
      void this.activatePage(pageId).catch((error) => {
        const message = error instanceof Error ? error.message : String(error);
        this.record.resource_transition_error = `激活文件选择器标签页失败: page_id=${pageId}, error=${message}`;
        logger.error(`[browser-session] ${this.record.resource_transition_error}`, error);
        return this.manager.persist();
      });
    });
    page.on("download", (download) => {
      if (!this.browser || this.pageEntries.get(pageId) !== entry) return;
      void this.handleDownload(download);
    });
    page.on("close", () => {
      // 替代页激活及失败记录写盘都属于原close事件，资源关闭须等待完整结算。
      void this.operationQueue.track(this.handlePageClosed(pageId, page).catch((error) => {
        const message = error instanceof Error ? error.message : String(error);
        this.record.resource_transition_error = `处理标签页关闭事件失败: page_id=${pageId}, error=${message}`;
        logger.error(`[browser-session] ${this.record.resource_transition_error}`, error);
        return this.manager.persist();
      }));
    });
    if (activate) {
      await this.activatePage(pageId);
    } else if (this.persistent && this.record.status === "running") {
      await this.syncAndEmitState({ entry, persist: false });
    }
    return entry;
  }

  async activatePage(pageId) {
    const entry = this.pageEntries.get(pageId);
    if (!entry) {
      throw new Error(`浏览器标签页不存在: ${pageId}`);
    }
    if (this.activePageId === pageId) {
      return this.snapshot();
    }
    if (!this.persistent) await this.finishRecording({ reason: "page_changed" });
    if (this.streaming && this.cdpSession) {
      await this.stopScreencast();
    }
    try {
      await this.pointerController.reset();
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "reset_pointer", cause });
    }
    if (!this.browser || this.pageEntries.get(pageId) !== entry) {
      throw new Error("浏览器标签页已释放，不能完成迟到激活");
    }
    this.activePageId = pageId;
    this.record.preview_reopen = entry.reopenHtml || null;
    this.page = entry.page;
    this.cdpSession = entry.cdpSession;
    this.refSelectors = entry.refSelectors;
    this.documentRevision = entry.documentRevision;
    this.lastFrame = entry.lastFrame;
    this.record.page_id = pageId;
    this.record.document_revision = this.documentRevision;
    if (!this.persistent && this.record.status === "running") {
      await this.startScreencast();
    }
    if (this.record.status === "running") {
      const state = await this.syncAndEmitState();
      await this.captureCurrentPageFrame(entry);
      return state;
    }
    return this.snapshot();
  }

  async handlePageClosed(pageId, closedPage = null) {
    const entry = this.pageEntries.get(pageId);
    if (!entry) {
      return;
    }
    if (closedPage && entry.page !== closedPage) {
      return;
    }
    this.pageEntries.delete(pageId);
    if (this.persistent && this.isWebPage(entry.page) && !this.closingRequested) this.noteNativePageChange(entry, "page_closed");
    await this.clearHtmlPreview(entry);
    if (this.recording?.pageId === pageId) await this.finishRecording({ reason: "page_closed" });
    if (this.closingRequested) {
      return;
    }
    if (this.activePageId !== pageId) {
      this.emit("state", this.snapshot());
      return;
    }
    this.streaming = false;
    entry.streaming = false;
    const replacement = this.persistent ? this.presentationEntry()?.pageId : [...this.pageEntries.keys()].at(-1);
    if (replacement) {
      this.activePageId = null;
      await this.activatePage(replacement);
      return;
    }
    if (this.persistent) {
      this.activePageId = null;
      this.page = null;
      this.cdpSession = null;
      this.emit("state", this.snapshot());
      return; // 没有可控网页不等于原生窗口和资料已停止。
    }
    if (this.record.status === "running" || this.record.status === "created") {
      this.record.status = "closed";
      this.record.ended_at = this.record.ended_at || nowIso();
      this.record.updated_at = nowIso();
      await this.manager.persist();
      this.emit("state", this.snapshot());
    }
  }

  async createPage(url = "about:blank") {
    this.assertRunning({ requirePage: !this.persistent });
    const page = await this.createRuntimePage();
    const registration = this.pageRegistrationPromises.get(page);
    const entry = registration
      ? await registration
      : await this.registerPage(page, { activate: true });
    if (this.persistent && !this.activePageId) await this.activatePage(entry.pageId);
    if (url && url !== "about:blank") await this.goto(url, this.persistent ? entry : undefined);
    return { ...(await this.syncAndEmitState({ entry: this.persistent ? entry : undefined })), created_page_id: entry.pageId };
  }

  async closePage(pageId) {
    this.assertRunning({ requirePage: !this.persistent });
    const entry = this.pageEntries.get(pageId);
    if (!entry) {
      throw new Error(`浏览器标签页不存在: ${pageId}`);
    }
    if (!this.persistent && ![...this.pageEntries.values()].some(other =>
      other !== entry && !other.retiring && !other.page.isClosed())) {
      throw Object.assign(new Error("未关闭标签：这是普通浏览器的最后一页；如确需结束整个实例，请使用 closeBrowser 或请用户停止"), {
        code: "browser_last_tab_requires_stop", statusCode: 409,
      });
    }
    try {
      await this.drainScreencastFrames([entry]);
    } catch (cause) {
      const error = browserRuntimeFailure({ browserId: this.id, pageId, stage: "drain_screencast_frames", cause });
      this.record.reconciliation_status = "unknown";
      await this.exposeResourceTransitionFailure(error);
      throw error;
    }
    try {
      await entry.page.close();
    } catch (cause) {
      entry.retiring = false;
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "close_page", cause });
    }
    return this.snapshot();
  }

  async handleDownload(download) {
    // 下载由页面事件接纳；保存及原结果写盘均结束后，关闭才能确认排空。
    return await this.operationQueue.track((async () => {
      this.activeDownloads += 1;
      try {
        const record = await this.manager.writeDownload(this.id, download);
        const downloads = [record, ...(this.record.downloads || [])];
        this.record.downloads = downloads.slice(0, 50);
        this.record.updated_at = nowIso();
        await this.manager.persist();
        // 先发布列表，再删除已不可访问的文件；崩溃残留由下次启动按权威列表清理。
        await this.manager.stateStore.deleteDownloads(this.id, downloads.slice(50));
        this.emit("state", this.snapshot());
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        this.record.download_error = message;
        this.record.updated_at = nowIso();
        await this.manager.persist();
        this.emit("state", this.snapshot());
        logger.error("[browser-session] 保存下载失败:", message);
      } finally {
        this.activeDownloads = Math.max(0, this.activeDownloads - 1);
      }
    })());
  }

  download(downloadId) {
    const record = (this.record.downloads || []).find((item) => item.download_id === downloadId);
    if (!record) {
      throw new Error(`浏览器下载不存在: ${downloadId}`);
    }
    return record;
  }

  requireTab(pageId, generation) {
    const entry = this.pageEntries.get(pageId);
    if (generation !== this.chromiumInstanceGeneration || !entry || entry.retiring || entry.page.isClosed()
      || (this.persistent && !this.isWebPage(entry.page))) {
      const error = new Error("浏览器标签页不存在、已关闭或运行代次已变化；请从标签列表重新选择");
      error.code = "browser_tab_stale";
      error.statusCode = 409;
      throw error;
    }
    return entry;
  }

  isWebPage(page) {
    return /^(?:about:blank$|https?:|data:|file:|blob:)/.test(page.url());
  }

  assertRunning({ requirePage = true } = {}) {
    if (!this.browser || !this.context || (requirePage && (!this.page || !this.cdpSession))) {
      throw new Error(`浏览器页面尚未启动: ${this.id}`);
    }
    if (this.record.status !== "running") {
      throw new Error(`浏览器页面当前不可操作: browser_id=${this.id}, status=${this.record.status}`);
    }
  }

  /** 保存本资源的恢复事实；展示配置、连接和实时统计只由snapshot临时组装。 */
  toRecord() {
    const navigationError = this.record.navigation_error;
    return {
      active_operation: this.record.active_operation,
      actual_url: PREVIEW_ORIGINS.test(this.record.actual_url) ? "about:blank" : this.record.actual_url,
      agent_access_locked: this.record.agent_access_locked,
      agent_lock_expires_at: this.record.agent_lock_expires_at,
      agent_lock_owner_id: this.record.agent_lock_owner_id,
      agent_lock_updated_at: this.record.agent_lock_updated_at,
      browser_id: this.record.browser_id,
      ...(this.network && { network: this.network }),
      ...(this.persistent ? { persistent: true, recent_activity: this.record.recent_activity } : {}),
      checkpoint: this.record.checkpoint,
      created_at: this.record.created_at,
      device_orientation: this.record.device_orientation,
      device_presets: this.record.device_presets,
      device_profile: this.record.device_profile,
      device_scale_factor: this.record.device_scale_factor,
      device_scale_factor_override: this.record.device_scale_factor_override,
      discarded_at: this.record.discarded_at,
      discarded_pages: this.record.discarded_pages,
      document_revision: this.documentRevision,
      download_error: this.record.download_error,
      downloads: this.record.downloads,
      ended_at: this.record.ended_at,
      error_message: this.record.error_message,
      frozen_at: this.record.frozen_at,
      last_agent_operation_at: this.record.last_agent_operation_at,
      last_attach_at: this.record.last_attach_at,
      last_attach_first_frame_ms: this.record.last_attach_first_frame_ms,
      last_detach_at: this.record.last_detach_at,
      last_network_activity_at: this.record.last_network_activity_at,
      last_operation: this.record.last_operation,
      last_user_interaction_at: this.record.last_user_interaction_at,
      last_wake_at: this.record.last_wake_at,
      last_websocket_activity_at: this.record.last_websocket_activity_at,
      navigation_error: PREVIEW_ORIGINS.test(navigationError?.requested_url) || PREVIEW_ORIGINS.test(navigationError?.actual_url)
        ? null : navigationError,
      network_profile_id: this.record.network_profile_id,
      operation_revision: this.operationQueue.operationRevision,
      page_id: this.record.page_id,
      reconciliation_status: this.record.status === "lost" ? "unknown" : this.record.reconciliation_status,
      release_reason: this.record.release_reason,
      resource_policy: this.record.resource_policy,
      resource_state: this.record.resource_state,
      resource_transition_error: this.record.resource_transition_error,
      resource_transition_reason: this.record.resource_transition_reason,
      runtime_generation: this.chromiumInstanceGeneration ?? this.record.runtime_generation ?? null,
      sequence: this.record.sequence,
      started_at: this.record.started_at,
      status: this.record.status,
      stream_error: this.record.stream_error,
      title: this.record.title,
      touch_simulation_enabled: this.record.touch_simulation_enabled,
      touch_simulation_override: this.record.touch_simulation_override,
      transport_owner_revision: this.transportOwnerRevision,
      updated_at: this.record.updated_at,
      preview_reopen: this.pageEntries.get(this.activePageId)?.htmlPreview?.entry || this.record.preview_reopen,
      url: PREVIEW_ORIGINS.test(this.record.url) ? "about:blank" : this.record.url,
      user_agent_override: this.record.user_agent_override,
      viewport: this.record.viewport,
      viewport_override: this.record.viewport_override,
      workspace_id: this.record.workspace_id,
    };
  }

  noteNativePageChange(entry, action) {
    const occurredAt = nowIso();
    this.record.recent_activity = [
      ...this.record.recent_activity.slice(-199),
      { operation_id: `observation_${randomUUID()}`, action, source: { kind: "unknown" },
        page_id: entry.pageId, runtime_generation: this.chromiumInstanceGeneration,
        occurred_at: occurredAt, completed_at: occurredAt, status: "observed" },
    ];
    this.manager.schedulePersist();
    this.manager.notifyWorkspaceChange(this.id);
  }

  confirmPageCreation(pageId, source) {
    const entry = this.pageEntries.get(pageId);
    if (!entry) return;
    entry.createdSource = source;
    // 回执已经证明同一个 Page 的创建归属，收敛为一个操作，不另记未知来源。
    this.record.recent_activity = this.record.recent_activity.filter(item =>
      item.page_id !== pageId || item.action !== "page_opened" || item.status !== "observed");
    this.emit("state", this.snapshot());
  }

  presentationEntry() {
    const active = this.pageEntries.get(this.activePageId);
    if (active && this.isWebPage(active.page)) return active;
    return [...this.pageEntries.values()].find(entry => this.isWebPage(entry.page));
  }

  viewSnapshot(state, selectedPageId, generation = this.chromiumInstanceGeneration) {
    if (!this.persistent) return state;
    const entry = this.pageEntries.get(selectedPageId);
    const available = generation === this.chromiumInstanceGeneration && entry && !entry.retiring && this.isWebPage(entry.page);
    const selected = available ? entry : null;
    const dialog = selected?.pendingDialog;
    return {
      ...state, page_id: selectedPageId, active_page_id: selectedPageId,
      pages: state.pages.map(page => ({ ...page, active: page.page_id === selectedPageId })),
      url: selected?.url ?? "",
      title: selected?.title ?? "",
      document_revision: selected?.documentRevision ?? null,
      navigation_error: selected?.navigationError ?? null,
      preview_file: selected?.htmlPreview?.entry ?? null,
      preview_reopen: null,
      pending_dialog: dialog ? { type: dialog.type, message: dialog.message, defaultValue: dialog.defaultValue } : null,
      pending_file_chooser: Boolean(selected?.pendingFileChooser),
      selected_tab_available: Boolean(selected),
    };
  }

  snapshot() {
    const active = this.pageEntries.get(this.activePageId);
    const agentLock = this.activeAgentLock();
    const frozen = this.record.resource_state === "frozen";
    const hardProtectionReasons = [...new Set([
      ...(frozen ? this.cachedHardProtectionReasons : this.activeInspectionFailureReasons()),
      ...this.synchronousHardProtectionReasons(),
    ])];
    const softProtectionReasons = [...new Set([
      ...(frozen ? this.validCachedSoftProtectionReasons() : []),
      ...this.synchronousSoftProtectionReasons(),
    ])];
    const deviceState = this.effectiveDeviceState();
    return {
      ...this.record,
      ...(this.network && { network_binding: {
        version: this.network.version, profile: this.network.profile, revision: this.network.revision,
      } }),
      follow_window: this.followWindow,
      stream_quality: this.streamQuality,
      ...(this.recording && { recording: this.recording.snapshot() }),
      preview_file: this.pageEntries.get(this.activePageId)?.htmlPreview?.entry || null,
      device_emulation: {
        profile_id: deviceState.id,
        label: deviceState.label,
        orientation: deviceState.orientation,
        angle: deviceState.angle,
        viewport: { ...deviceState.viewport },
        base_viewport: { ...deviceState.baseViewport },
        viewport_override: this.record.viewport_override
          ? { ...this.record.viewport_override }
          : null,
        pixel_ratio: deviceState.deviceScaleFactor,
        base_pixel_ratio: deviceState.baseDeviceScaleFactor,
        touch_simulation: deviceState.hasTouch,
        touch_simulation_override: this.record.touch_simulation_override,
        user_agent: deviceState.userAgent,
        user_agent_override: this.record.user_agent_override,
        network_profile_id: this.record.network_profile_id,
      },
      device_profiles: listBrowserDeviceProfiles(),
      network_profiles: listBrowserNetworkProfiles(),
      device_presets: this.record.device_presets,
      agent_access_locked: agentLock !== null,
      agent_lock_owner_id: agentLock?.ownerId ?? null,
      agent_lock_expires_at: agentLock?.expiresAt ?? null,
      transport_owner_revision: this.transportOwnerRevision,
      reconciliation_status: this.creationCancellationPending || this.record.status === "lost"
        ? "unknown" : this.record.reconciliation_status,
      client_count: this.clients.size,
      document_revision: this.documentRevision,
      operation_revision: this.operationQueue.operationRevision,
      resource_state: this.record.resource_state,
      resource_policy: this.record.resource_policy,
      resource_hard_protection_reasons: hardProtectionReasons,
      resource_soft_protection_reasons: softProtectionReasons,
      resource_protections: this.protectionEntries(hardProtectionReasons, softProtectionReasons),
      resource_protection_reasons: [...new Set([...hardProtectionReasons, ...softProtectionReasons])],
      active_operation_count: this.inFlightOperations,
      stream_metrics: summarizeBrowserStreamMetrics({
        observations: this.frameObservations,
        deliveryClients: [...this.clients].map((client) => client.frameFlowSnapshot?.()).filter(Boolean),
        profile: this.streamProfile,
        lastAttachFirstFrameMs: this.record.last_attach_first_frame_ms,
      }),
      runtime_generation: this.chromiumInstanceGeneration ?? this.record.runtime_generation ?? null,
      active_page_id: this.persistent
        ? this.presentationEntry()?.pageId ?? null
        : this.pageEntries.has(this.activePageId) ? this.activePageId : null,
      pages: [...this.pageEntries.values()].filter(entry => !entry.retiring && !entry.page.isClosed()
        && (!this.persistent || this.isWebPage(entry.page))).map((entry) => ({
        page_id: entry.pageId,
        title: entry.title || "无标题",
        url: entry.url || "about:blank",
        actual_url: entry.actualUrl || entry.url || "about:blank",
        navigation_error: entry.navigationError,
        active: entry.pageId === this.activePageId,
        created_at: entry.createdAt,
        ...(this.persistent ? { created_source: entry.createdSource ?? { kind: "unknown" } } : {}),
          })),
      participants: [...this.clients].map((client) => ({
        participant_id: client.participantId || "unknown_user",
        kind: client.kind || "user",
        connected_at: client.connectedAt || null,
      })),
      pending_dialog: active?.pendingDialog
        ? {
            type: active.pendingDialog.type,
            message: active.pendingDialog.message,
            defaultValue: active.pendingDialog.defaultValue,
          }
        : null,
      pending_file_chooser: Boolean(active?.pendingFileChooser),
    };
  }

  hasAgentLockConnection(ownerId) {
    for (const client of this.clients) {
      if (client.participantId === ownerId && this.transportAuthorized(client)) return true;
    }
    return false;
  }

  activeAgentLock() {
    if (!this.record.agent_access_locked) return null;
    const ownerId = this.record.agent_lock_owner_id;
    if (this.hasAgentLockConnection(ownerId)) return { ownerId, expiresAt: null };
    const expiresAt = this.record.agent_lock_expires_at;
    return Date.parse(expiresAt) > Date.now() ? { ownerId, expiresAt } : null;
  }

  clearExpiredAgentLock() {
    if (!this.record.agent_access_locked || this.activeAgentLock()) return false;
    this.record.agent_access_locked = false;
    this.record.agent_lock_owner_id = null;
    this.record.agent_lock_expires_at = null;
    this.record.updated_at = nowIso();
    return true;
  }

  assertAgentAccessAllowed() {
    this.assertPublicAccess();
    if (this.clearExpiredAgentLock()) {
      void this.manager.persist();
      this.emit("state", this.snapshot());
    }
    if (this.activeAgentLock()) {
      const error = new Error(`用户锁定了浏览器，你暂时不能操作这个页面: browser_id=${this.id}`);
      error.code = "browser_agent_access_locked";
      throw error;
    }
  }

  async setAgentAccessLocked(locked, ownerId) {
    if (typeof locked !== "boolean") {
      throw new Error("agent lock 的 locked 必须是 boolean");
    }
    if (typeof ownerId !== "string" || !/^user_[a-zA-Z0-9_-]{8,80}$/.test(ownerId)) {
      throw new Error("agent lock 的 owner_id 格式非法");
    }
    this.assertAgentAccessAllowedForOwner(ownerId);
    this.record.agent_access_locked = locked;
    this.record.agent_lock_owner_id = locked ? ownerId : null;
    this.record.agent_lock_expires_at = locked
      ? new Date(Date.now() + AGENT_LOCK_LEASE_MS).toISOString()
      : null;
    this.record.agent_lock_updated_at = nowIso();
    this.record.updated_at = this.record.agent_lock_updated_at;
    await this.manager.persist();
    const state = this.snapshot();
    this.emit("state", state);
    return state;
  }

  async setResourcePolicy(policy) {
    if (!["automatic", "keep_alive"].includes(policy)) {
      throw new Error(`未知浏览器资源策略: ${policy}`);
    }
    return await this.runResourceTransition(async () => {
      this.assertReconciled();
      if (this.persistent || this.status !== "running" || this.closingRequested) {
        throw Object.assign(new Error("只能设置运行中的普通浏览器策略"), {
          code: "browser_resource_policy_unavailable", statusCode: 409,
        });
      }
      if (this.record.resource_policy === policy) return this.snapshot();
      this.record.resource_policy = policy;
      this.record.updated_at = nowIso();
      try {
        await this.manager.persist();
      } catch (error) {
        this.record.reconciliation_status = "unknown";
        this.manager.notifyWorkspaceChange(this.id);
        throw error;
      }
      const state = this.snapshot();
      this.manager.notifyWorkspaceChange(this.id);
      this.emit("state", state);
      return state;
    });
  }

  assertAgentAccessAllowedForOwner(ownerId) {
    const lock = this.activeAgentLock();
    if (lock && lock.ownerId !== ownerId) {
      const error = new Error("另一位用户锁定了 AI 操作；只有锁所有者可以续期或解锁。");
      error.code = "browser_agent_lock_owned_by_another_user";
      throw error;
    }
  }

  assertCanDelete() {
    // 撤权本身会结束录制，必须在变更版本或关闭传输之前拒绝。
    if (this.persistent && this.recording && !["saved", "failed"].includes(this.recording.phase)) {
      throw Object.assign(new Error("工作区 Chromium 正在录制，请先停止并保存录制再删除"), {
        code: "browser_recording_blocks_delete", statusCode: 409, operationOutcome: "not_dispatched",
        browser: this.snapshot(),
      });
    }
  }

  async syncOwnerRevision(transportOwnerRevision) {
    if (!Number.isSafeInteger(transportOwnerRevision) || transportOwnerRevision < this.transportOwnerRevision) {
      throw new Error("Browser 传输 owner revision 过期或无效");
    }
    if (transportOwnerRevision !== this.transportOwnerRevision) {
      this.transportOwnerRevision = transportOwnerRevision;
      this.record.transport_owner_revision = transportOwnerRevision;
      for (const client of this.transports.keys()) client.close(4009, "browser owner changed");
      this.transports.clear();
      this.record.updated_at = nowIso();
      await this.finishRecording({ reason: "authorization_changed" });
      for (const entry of this.pageEntries.values()) {
        const preview = entry.htmlPreview;
        if (!preview) continue;
        await this.clearHtmlPreview(entry);
        // 撤权也清掉已经渲染的文档，不能只取消后续文件读取。
        entry.reopenHtml = preview.entry;
        if (entry.pageId === this.activePageId) this.record.preview_reopen = preview.entry;
        if (!entry.page.isClosed() && PREVIEW_ORIGINS.test(entry.page.url())) await entry.page.goto("about:blank");
      }
    }
  }

  transportAuthorized(client) {
    return (!this.privateViewer || this.privateViewer === client)
      && this.transports.get(client)?.transportOwnerRevision === this.transportOwnerRevision;
  }

  viewportController() {
    if (this.persistent) return null;
    for (const client of this.clients) {
      if (!client.frameDeliveryPaused && this.transportAuthorized(client)) return client;
    }
    return null;
  }

  assertReconciled() {
    if (this.record.reconciliation_status !== "verified") {
      const error = new Error(`Browser 外部状态尚未核实: browser_id=${this.id}`);
      error.code = "browser_resource_unknown";
      throw error;
    }
  }

  assertTransport(client) {
    if (!this.transportAuthorized(client)) {
      const error = new Error("Browser 连接授权已过期");
      error.code = "browser_transport_revoked";
      throw error;
    }
    this.assertReconciled();
  }

  async enqueueOperation({ actor, action, visible = true, activity, transportOwnerRevision = this.transportOwnerRevision, transportGrant }, callback) {
    return await this.operationQueue.enqueue({ actor, action, visible, activity, transportOwnerRevision, transportGrant }, callback);
  }

  async runInteractiveOperation({ actor, action, activity, transportOwnerRevision = this.transportOwnerRevision, transportGrant }, callback) {
    return await this.operationQueue.runConcurrent(
      { actor, action, activity, transportOwnerRevision, transportGrant, visible: false, interactive: true }, callback,
    );
  }

  async syncPageState({ persist = true, entry } = {}) {
    this.assertRunning({ requirePage: !entry });
    const page = entry?.page ?? this.page;
    const activeEntry = entry ?? this.pageEntries.get(this.activePageId);
    const pageId = entry?.pageId ?? this.activePageId;
    const documentRevision = entry?.documentRevision ?? this.documentRevision;
    let actualUrl;
    let title;
    try {
      actualUrl = page.url();
      title = await page.title();
    } catch (cause) {
      if (entry && this.pageEntries.get(pageId) !== entry) return;
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "sync_page", cause });
    }
    if (entry && (this.pageEntries.get(pageId) !== entry || entry.documentRevision !== documentRevision)) return;
    if (!entry && (this.page !== page || this.documentRevision !== documentRevision)) return;
    const url = visiblePageUrl(activeEntry, actualUrl);
    if (pageId === this.activePageId) {
      this.record.url = url;
      this.record.actual_url = actualUrl;
      this.record.navigation_error = activeEntry?.navigationError || null;
      this.record.title = title;
    }
    if (activeEntry) {
      activeEntry.url = url;
      activeEntry.actualUrl = actualUrl;
      activeEntry.title = title;
    }
    this.record.client_count = this.clients.size;
    this.record.updated_at = nowIso();
    this.record.sequence = Number(this.record.sequence || 0) + 1;
    if (persist) {
      await this.manager.persist();
    }
  }

  async syncAndEmitState(options = {}) {
    await this.syncPageState(options);
    const state = this.snapshot();
    this.emit("state", state);
    return state;
  }

  async goto(rawUrl, entry) {
    this.assertRunning({ requirePage: !entry });
    const url = normalizeBrowserUrl(rawUrl);
    const page = entry?.page ?? this.page;
    const pageId = entry?.pageId ?? this.activePageId;
    const activeEntry = entry ?? this.pageEntries.get(pageId);
    if (url !== activeEntry?.htmlPreview?.url) {
      await this.clearHtmlPreview(activeEntry);
      if (activeEntry) activeEntry.reopenHtml = null;
      if (pageId === this.activePageId) this.record.preview_reopen = null;
    }
    if (activeEntry) {
      activeEntry.requestedUrl = url;
      activeEntry.navigationError = null;
    }
    if (pageId === this.activePageId) {
      this.record.url = url;
      this.record.navigation_error = null;
    }
    try {
      if (url === "about:blank") {
        await page.goto(url);
      } else {
        const response = await page.goto(url, {
          waitUntil: "domcontentloaded",
          timeout: NAVIGATION_TIMEOUT_MS,
        });
        if (activeEntry?.htmlPreview?.url === url && !response?.ok()) {
          throw Object.assign(new Error("工作区 HTML 预览文件无法读取"), { code: "browser_html_unavailable" });
        }
      }
    } catch (cause) {
      await this.failNavigation({ pageId, page, entry: activeEntry, stage: "page.goto", requestedUrl: url, cause });
    }
    if (activeEntry) {
      activeEntry.navigationError = null;
    }
    return await this.syncAndEmitState({ entry });
  }

  async clearHtmlPreview(entry) {
    const preview = entry?.htmlPreview;
    if (!preview) return;
    entry.htmlPreview = null;
    await preview.close();
  }

  async openHtml(payload, target) {
    await this.wake({ reason: "open_html", replaceActivePage: !target });
    this.assertRunning({ requirePage: !target });
    const entry = target ?? this.pageEntries.get(this.activePageId);
    await this.clearHtmlPreview(entry);
    entry.reopenHtml = null;
    if (entry.pageId === this.activePageId) this.record.preview_reopen = null;
    entry.htmlPreview = await installHtmlPreview(entry.page, payload);
    try {
      await this.goto(entry.htmlPreview.url, target);
      return { preview_file: entry.htmlPreview?.entry };
    } catch (error) {
      await this.clearHtmlPreview(entry);
      throw error;
    }
  }

  async failNavigation({ pageId, page, entry, stage, requestedUrl, cause }) {
    const failure = navigationFailure({
      browserId: this.id, pageId, requestedUrl,
      actualUrl: null, stage, error: cause,
    });
    const error = browserRuntimeFailure({ browserId: this.id, pageId, stage, cause });
    error.message = failure.message;
    let reportingStage = "read_navigation_url";
    try {
      failure.actual_url = page.url();
      if (entry) entry.navigationError = failure;
      if (this.activePageId === pageId) this.record.navigation_error = failure;
      reportingStage = "sync_navigation_state";
      await this.syncAndEmitState({ entry: this.persistent ? entry : undefined });
      if (entry) {
        reportingStage = "capture_navigation_frame";
        await this.captureCurrentPageFrame(entry);
      }
    } catch (reportingCause) {
      const reportingError = reportingStage === "read_navigation_url"
        ? browserRuntimeFailure({ browserId: this.id, pageId, stage: reportingStage, cause: reportingCause })
        : reportingCause;
      const combined = new AggregateError([error, reportingError],
        `${error.message}；发布导航失败状态时发生错误: ${reportingError.message}`, { cause: error });
      combined.code = error.code;
      combined.statusCode = error.statusCode;
      throw combined;
    }
    throw error;
  }

  async navigate(type = "url", url = null, target) {
    this.assertRunning({ requirePage: !target });
    await this.runPageActionWithModalDetection(async () => {
      if (["reload", "back", "forward"].includes(type)) {
        const method = { reload: "reload", back: "goBack", forward: "goForward" }[type];
        const page = target?.page ?? this.page;
        const pageId = target?.pageId ?? this.activePageId;
        const entry = target ?? this.pageEntries.get(pageId);
        try {
          await page[method]({ waitUntil: "domcontentloaded", timeout: NAVIGATION_TIMEOUT_MS });
        } catch (cause) {
          await this.failNavigation({ pageId, page, entry, stage: `page.${method}`, requestedUrl: entry?.requestedUrl || this.record.url, cause });
        }
      } else if (type === "url") {
        if (!url) {
          throw new Error("navigate type=url 需要 url");
        }
        await this.goto(url, target);
      } else {
        throw new Error(`未知 navigate type: ${type}`);
      }
    }, target);
    return await this.syncAndEmitState({ entry: target });
  }

  async stopLoading(entry) {
    this.assertRunning({ requirePage: !entry });
    await this.sendResourceCommand(entry ?? { pageId: this.activePageId, cdpSession: this.cdpSession }, "Page.stopLoading");
    return await this.syncAndEmitState({ entry });
  }

  async close({ status = "closed", reason = "browser_closed", agentOwnerRevision,
    operationDrainTimeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS } = {}) {
    if (agentOwnerRevision !== undefined) {
      this.assertReconciled();
      if (this.persistent || this.transportOwnerRevision !== agentOwnerRevision || !["running", "closed"].includes(this.status)) {
        throw Object.assign(new Error("未停止：浏览器目标、版本或状态已变化；请查询原资源"), {
          code: "browser_agent_stop_unavailable", statusCode: 409,
        });
      }
      const reasons = this.synchronousHardProtectionReasons();
      if (this.operationQueue.acceptedOperationExecutions.size > 0) reasons.push("operation_accepted");
      if (reasons.length > 0) {
        throw Object.assign(new Error("未停止：用户正在连接或有受保护的操作；请等待或与用户协调"), {
          code: "browser_agent_stop_protected", statusCode: 409,
        });
      }
      // 正常整实例停止已结清；自然关闭最后一个标签只反映页面终态，仍可能有 context。
      if (this.status === "closed" && !this.browser && !this.context && !this.record.checkpoint) return this.snapshot();
      if (this.closingRequested) {
        throw Object.assign(new Error("未停止：浏览器正在关闭，请查询原资源"), {
          code: "browser_agent_stop_unavailable", statusCode: 409,
        });
      }
      // 本分支无 await；检查与下方关闭准入是同一次运行时裁决，拒绝不会撤销连接。
    }
    if (this.record.status === "created") {
      // TODO（5.2）：无原context身份的旧代创建须经运行时owner接管，拒绝不能关闭原创建的操作准入。
      const error = new Error(`Browser创建尚未核实，不能关闭: browser_id=${this.id}`);
      error.code = "browser_creation_unverified";
      error.statusCode = 409;
      throw error;
    }
    this.closingRequested = true;
    return await this.runResourceTransition(async () => {
      if (this.record.status === "deleted" && this.record.reconciliation_status === "verified") return this.snapshot();
      try {
        if (this.streaming && this.browser && this.cdpSession && this.record.status === "running") {
          await this.stopScreencast();
        }
        for (const client of this.transports.keys()) client.close(4009, "browser stopped");
        this.transports.clear();
        await this.releaseRuntime();
        if (!await this.operationQueue.drain(operationDrainTimeoutMs)) {
          const error = new Error(`Browser context已关闭，但原执行尚未结束: browser_id=${this.id}, pending=${this.operationQueue.acceptedOperationExecutions.size}`);
          error.code = "browser_close_operation_drain_timeout";
          error.statusCode = 408;
          throw error;
        }
        if (this.persistent) await this.manager.settlePersistentProfile(this.id, status === "deleted");
        this.record.status = status;
        this.record.reconciliation_status = "verified";
        this.record.release_reason = reason;
        this.record.ended_at = this.record.ended_at || nowIso();
        this.record.updated_at = nowIso();
        this.clients.clear();
        if (!this.persistent) await this.manager.stateStore.deleteCheckpoint(this.id);
        this.record.checkpoint = null;
        this.record.discarded_pages = null;
        await this.manager.persist();
        return this.snapshot();
      } catch (error) {
        this.record.reconciliation_status = "unknown";
        this.record.updated_at = nowIso();
        try {
          await this.manager.persist();
        } catch (persistError) {
          const failure = new AggregateError([error, persistError],
            `浏览器关闭失败且未知状态持久化失败: browser_id=${this.id}`, { cause: error });
          failure.code = error.code;
          failure.statusCode = error.statusCode;
          throw failure;
        }
        throw error;
      }
    });
  }

  async failStartup(message, { reason = "browser_initial_navigation_failed" } = {}) {
    this.record.status = "failed";
    this.record.error_message = message;
    const snapshot = await this.close({ status: "failed", reason });
    this.emit("state", snapshot);
    return snapshot;
  }

  async attachClient(client, requestedPageId, generation) {
    this.assertTransport(client);
    if (this.closingRequested) {
      const error = new Error(`浏览器正在关闭，不能 attach: browser_id=${this.id}`);
      error.code = "browser_closing";
      throw error;
    }
    this.attachRequestedAtMonotonicMs = Math.floor(performance.now());
    this.pendingAttachRequests += 1;
    let clearedExpiredLock = false;
    try {
      this.assertTransport(client);
      await this.wake({ reason: "user_attach" });
      this.assertTransport(client);
      this.assertRunning({ requirePage: !this.persistent });
      clearedExpiredLock = this.clearExpiredAgentLock();
      if (this.persistent) {
        // 重连保留旧选择，即使它已经失效；只有首次进入可以取得当前默认标签。
        client.pageId = requestedPageId ?? this.presentationEntry()?.pageId ?? null;
        client.runtimeGeneration = requestedPageId ? generation : this.chromiumInstanceGeneration;
      }
      this.clients.add(client);
    } finally {
      this.pendingAttachRequests = Math.max(0, this.pendingAttachRequests - 1);
    }
    this.record.resource_state = "active";
    this.record.last_attach_at = nowIso();
    this.record.last_user_interaction_at = this.record.last_attach_at;
    if (this.persistent) {
      await this.refreshPageStreams();
      this.assertTransport(client);
      this.emit("state", this.snapshot());
      return this.snapshot();
    }
    if (!this.streaming) {
      this.assertTransport(client);
      await this.startScreencast("interactive");
      this.assertTransport(client);
    }
    this.assertTransport(client);
    this.boostScreencast();
    const state = await this.syncAndEmitState({ persist: clearedExpiredLock });
    this.assertTransport(client);
    return state;
  }

  async sendCurrentFrame(client) {
    this.assertTransport(client);
    const entry = this.pageEntries.get(this.persistent ? client.pageId : this.activePageId);
    if (!entry || (this.persistent && !this.clientTargetsEntry(client, entry))) return;
    if (entry.lastFrame) client.sendFrame(entry.lastFrame);
    else await this.captureCurrentPageFrame(entry, client);
  }

  async detachClient(client) {
    const heldAgentLock = this.record.agent_access_locked && this.record.agent_lock_owner_id === client.participantId
      && this.clients.has(client) && this.transportAuthorized(client);
    this.transports.delete(client);
    this.clients.delete(client);
    const startLockGrace = heldAgentLock && !this.hasAgentLockConnection(client.participantId);
    if (startLockGrace) {
      // 连接在时直接保有锁，最后一个获准查看退出才开始原有的短暂重连宽限。
      this.record.agent_lock_expires_at = new Date(Date.now() + AGENT_LOCK_LEASE_MS).toISOString();
    }
    if (this.persistent) {
      if (this.clients.size === 0 && this.record.status === "running") {
        this.record.resource_state = "background";
        this.record.last_detach_at = nowIso();
      }
      await this.refreshPageStreams();
      if (startLockGrace) await this.manager.persist();
      const state = this.snapshot();
      this.emit("state", state);
      return state;
    }
    if (this.record.status !== "running" || !this.browser || !this.cdpSession) {
      this.streaming = false;
      this.record.client_count = this.clients.size;
      this.record.updated_at = nowIso();
      await this.manager.persist();
      return this.snapshot();
    }
    if (!this.hasFrameConsumers() && this.streaming) {
      await this.stopScreencast();
    }
    if (this.clients.size === 0 && this.record.resource_state === "active") {
      this.record.resource_state = "background";
      this.record.last_detach_at = nowIso();
    }
    return await this.syncAndEmitState({ persist: startLockGrace });
  }

  clientTargetsEntry(client, entry) {
    return client.pageId === entry.pageId && client.runtimeGeneration === this.chromiumInstanceGeneration
      && !entry.retiring && !entry.page.isClosed() && this.isWebPage(entry.page);
  }

  async selectClientPage(client, pageId, generation) {
    this.assertTransport(client);
    const entry = this.requireTab(pageId, generation);
    client.pageId = entry.pageId;
    client.runtimeGeneration = generation;
    client.resetFrameFlow();
    await this.refreshPageStreams();
    this.assertTransport(client);
    this.emit("state", this.snapshot());
    await this.sendCurrentFrame(client);
    return this.snapshot();
  }

  async refreshPageStreams() {
    const execution = this.streamTransition.then(async () => {
      if (!this.browser || this.closingRequested || this.record.status !== "running") return;
      for (const entry of this.pageEntries.values()) {
        if (entry.retiring || entry.page.isClosed()) continue;
        const shouldStream = this.isWebPage(entry.page) && this.hasFrameConsumers(entry);
        if (shouldStream && !entry.streaming) await this.startScreencast("interactive", this.streamQuality, entry);
        else if (!shouldStream && entry.streaming) await this.stopScreencast(entry);
      }
    });
    this.streamTransition = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  hasFrameConsumers(entry) {
    const scoped = this.persistent && entry;
    return (this.recording?.phase === "recording" && (!scoped || this.recording.pageId === entry.pageId))
      || [...this.clients].some(client => this.transportAuthorized(client) && !client.frameDeliveryPaused
        && (!scoped || this.clientTargetsEntry(client, entry)));
  }

  async controlRecording(command, maxBytes, target) {
    const entry = target ?? this.pageEntries.get(this.persistent ? this.recording?.pageId : this.activePageId);
    if (command === "start") {
      if (this.recording && !["saved", "failed"].includes(this.recording.phase)) throw new Error("当前 Browser 已有录制");
      await this.wake({ reason: "recording_start" });
      this.assertRunning({ requirePage: !target });
      if (!Number.isSafeInteger(maxBytes) || maxBytes < 262_144) throw new Error("浏览器录制的字节上限无效");
      const recording = new BrowserRecording({
        pool: this.manager.runtimePool, store: this.manager.stateStore, pageId: entry?.pageId ?? this.activePageId,
        ...(target ? await this.nativeFrameViewport(target) : this.record.viewport), maxBytes, onStop: outcome => {
          void this.finishRecording(outcome).catch(error => logger.error("浏览器录制结束后无法更新帧源", { browser_id: this.id }, error));
        },
      });
      if (this.closingRequested || this.status !== "running") throw new Error("浏览器正在关闭，不能开始录制");
      this.recording = recording;
      this.emit("state", this.snapshot());
      try {
        await recording.start();
        if (recording.phase !== "recording") throw new Error("录制启动在运行时释放前未完成");
        if (this.persistent) await this.refreshPageStreams();
        else if (!this.streaming) await this.startScreencast();
        await this.captureCurrentPageFrame(entry);
      } catch (failure) {
        await this.finishRecording({ failure });
        throw failure;
      }
    } else if (command === "pause" && this.recording?.phase === "recording") {
      this.recording.pause();
      if (this.persistent) await this.refreshPageStreams();
      else if (!this.hasFrameConsumers() && this.streaming) await this.stopScreencast();
    } else if (command === "resume" && this.recording?.phase === "paused" && this.recording.pageId === (entry?.pageId ?? this.activePageId)) {
      this.recording.resume();
      if (this.persistent) await this.refreshPageStreams();
      else if (!this.streaming) await this.startScreencast();
      await this.captureCurrentPageFrame(entry);
    } else if (command === "stop" && this.recording && ["recording", "paused"].includes(this.recording.phase)) {
      await this.finishRecording();
      if (this.recording.failure) throw this.recording.failure;
    } else {
      throw new Error("当前录制状态不允许该操作");
    }
    this.emit("state", this.snapshot());
    return { recording: this.recording.snapshot() };
  }

  finishRecording(outcome) {
    const recording = this.recording;
    if (!recording) return Promise.resolve();
    return recording.completion ??= this.settleRecording(recording, outcome);
  }

  async settleRecording(recording, outcome) {
    const finishing = recording.stop(outcome);
    this.emit("state", this.snapshot());
    try {
      await finishing;
    } catch (error) {
      logger.error("浏览器录制未发布", { browser_id: this.id, page_id: recording.pageId }, error);
    } finally {
      if (this.persistent) await this.refreshPageStreams();
      else if (!this.hasFrameConsumers() && this.streaming && this.browser) await this.stopScreencast();
      this.emit("state", this.snapshot());
    }
  }

  async setClientFrameDelivery(client, enabled) {
    this.assertTransport(client);
    // 仅停止画面；连接仍承担资源保护，用户锁和页面执行均保持原状态。
    const priorController = this.viewportController();
    client.setFrameDeliveryPaused(!enabled);
    if (this.persistent) {
      await this.refreshPageStreams();
      if (enabled && !client.frameDeliveryPaused) await this.sendCurrentFrame(client);
      return;
    }
    if (priorController !== this.viewportController()) this.emit("state", this.snapshot());
    const execution = this.streamTransition.then(async () => {
      this.assertTransport(client);
      if (!this.hasFrameConsumers()) {
        if (this.streaming) await this.stopScreencast();
      } else if (!this.streaming) {
        await this.startScreencast("interactive");
      }
      if (enabled && !client.frameDeliveryPaused) {
        this.assertTransport(client);
        const entry = this.pageEntries.get(this.activePageId);
        if (entry) await this.captureCurrentPageFrame(entry, client);
      }
    });
    this.streamTransition = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  async startScreencast(profile = "interactive", quality = this.streamQuality, target) {
    this.assertRunning({ requirePage: !target });
    if (!this.hasFrameConsumers(target)) return;
    const settings = this.streamSettings(profile, quality);
    const size = limitFrameSize(target ? await this.nativeFrameViewport(target) : this.frameViewport(), settings.pixels);
    await this.sendResourceCommand(target ?? { pageId: this.activePageId, cdpSession: this.cdpSession }, "Page.startScreencast", {
      format: "jpeg",
      quality: settings.quality,
      everyNthFrame: 1, // 静态页可能只重绘一次；只在现有连接流控中替换待发帧。
      maxWidth: size.width,
      maxHeight: size.height,
    });
    if (target) { target.streaming = true; return; }
    this.streaming = true;
    this.streamProfile = profile;
    this.streamQuality = quality;
    this.record.stream_error = null;
    const entry = this.pageEntries.get(this.activePageId);
    if (entry) {
      entry.streaming = true;
    }
    // 启动回执前可能已隐藏；保持最后一次订阅意图，不留下无人消费的流。
    if (!this.hasFrameConsumers()) await this.stopScreencast();
  }

  streamSettings(profile = this.streamProfile || "interactive", quality = this.streamQuality) {
    const base = STREAM_PROFILES[profile];
    if (!base) throw new Error(`未知浏览器流配置: ${profile}`);
    const preset = browserStreamQuality(quality);
    return {
      pixels: preset.pixels,
      quality: base.quality + preset.quality,
      intervalMs: Math.round(base.intervalMs / preset.delivery),
      bytesPerSecond: Math.round(base.bytesPerSecond * preset.delivery),
    };
  }

  async stopScreencast(target) {
    this.assertRunning({ requirePage: !target });
    await this.sendResourceCommand(target ?? { pageId: this.activePageId, cdpSession: this.cdpSession }, "Page.stopScreencast");
    if (target) { target.streaming = false; return; }
    this.streaming = false;
    this.streamProfile = null;
    const entry = this.pageEntries.get(this.activePageId);
    if (entry) {
      entry.streaming = false;
    }
  }

  async restartScreencast(profile) {
    if (!this.streaming || this.streamProfile === profile) return;
    await this.stopScreencast();
    await this.startScreencast(profile);
  }

  async queueScreencastProfile(profile) {
    if (!STREAM_PROFILES[profile]) {
      throw new Error(`未知浏览器流配置: ${profile}`);
    }
    if (this.streamRequestedProfile === null
      && (this.streamTransitionActiveProfile === profile
        || (this.streamTransitionActiveProfile === null && this.streamProfile === profile))) {
      return await this.streamTransition;
    }
    this.streamRequestedProfile = profile;
    const execution = this.streamTransition.then(async () => {
      while (this.streaming && this.streamRequestedProfile !== null) {
        const requestedProfile = this.streamRequestedProfile;
        this.streamRequestedProfile = null;
        this.streamTransitionActiveProfile = requestedProfile;
        try {
          await this.restartScreencast(requestedProfile);
        } finally {
          this.streamTransitionActiveProfile = null;
        }
      }
    });
    this.streamTransition = execution.then(() => undefined, () => undefined);
    return await execution;
  }

  /**
   * 只在观察到帧时更新窗口，保留距最新样本约五秒内的记录；静默期间不会刷新。
   * 首帧耗时止于 Node 观察，不等待连接流控、客户端解码或绘制 ACK。
   */
  recordFrameObservation(jpegPayloadBytes) {
    const observedAtMonotonicMs = Math.floor(performance.now());
    this.frameObservations.push({ observedAtMonotonicMs, jpegPayloadBytes });
    const observationCutoffMonotonicMs = observedAtMonotonicMs - 5_000;
    while (this.frameObservations[0]?.observedAtMonotonicMs < observationCutoffMonotonicMs) this.frameObservations.shift();
    if (this.attachRequestedAtMonotonicMs !== null) {
      this.record.last_attach_first_frame_ms = observedAtMonotonicMs - this.attachRequestedAtMonotonicMs;
      this.attachRequestedAtMonotonicMs = null;
    }
  }

  async captureCurrentPageFrame(entry, client = null, { navigation = false } = {}) {
    if (!entry || entry.retiring || this.pageEntries.get(entry.pageId) !== entry
      || !this.hasFrameConsumers(entry) || entry.page.isClosed()
      || (!this.persistent && entry.pageId !== this.activePageId)) {
      return;
    }
    const documentRevision = entry.documentRevision;
    const ownerRevision = this.transportOwnerRevision;
    const frameViewport = this.persistent ? await this.nativeFrameViewport(entry) : this.frameViewport();
    const quality = this.streamSettings().quality;
    const screenshot = navigation
      ? await this.captureNavigationFrame(entry, quality, frameViewport)
      : await this.captureFrameScreenshot(entry, quality, frameViewport);
    if (entry.retiring || this.pageEntries.get(entry.pageId) !== entry
      || (!this.persistent && entry.pageId !== this.activePageId)
      || entry.documentRevision !== documentRevision || this.transportOwnerRevision !== ownerRevision
      || (navigation && (entry.lastFrame || !this.hasFrameConsumers(entry)))) return;
    const frame = {
      frameId: ++this.frameSequence,
      browserId: this.id,
      pageId: entry.pageId,
      documentRevision,
      jpeg: screenshot.jpeg,
      width: frameViewport.width,
      height: frameViewport.height,
      pixelWidth: screenshot.pixelWidth,
      pixelHeight: screenshot.pixelHeight,
      pageScaleFactor: 1,
      // 手动截图使用 Node 观察时刻，线格式单位为 Unix 秒。
      timestamp: Date.now() / 1000,
    };
    if (client) {
      if (this.persistent && !this.clientTargetsEntry(client, entry)) return;
      this.recordFrameObservation(frame.jpeg.byteLength);
      client.sendFrame(frame);
      return;
    }
    this.publishFrame(entry, frame);
  }

  async captureNavigationFrame(entry, quality, viewport) {
    // 临时 CDP 会话可以解除超时截图的等待，不中断正在进行的 screencast 与输入。
    const context = this.context;
    const cdpSession = await context.newCDPSession(entry.page);
    try {
      return await withTimeout(this.captureFrameScreenshot({ ...entry, cdpSession }, quality, viewport),
        TOOL_TIMEOUT_MS, "浏览器导航补帧");
    } finally {
      if (this.context === context && !entry.page.isClosed()) await cdpSession.detach();
    }
  }

  publishFrame(entry, frame) {
    const last = this.persistent ? entry.lastFrame : this.lastFrame;
    const newDocument = last?.pageId !== frame.pageId || last.documentRevision !== frame.documentRevision
      || last.width !== frame.width || last.height !== frame.height;
    entry.lastFrame = frame;
    if (!this.persistent) this.lastFrame = frame;
    this.recordFrameObservation(frame.jpeg.byteLength);
    // 同一传输上先交付页面身份，再交付新文档首帧；静态页面不靠下一次重绘恢复。
    if (newDocument) this.emit("state", this.snapshot());
    this.recording?.offer(frame);
    this.emit("frame", { ...frame, delivery: this.streamSettings() });
  }

  receiveScreencastFrame(event, entry) {
    if (entry.retiring || this.pageEntries.get(entry.pageId) !== entry) return;
    const execution = this.handleScreencastFrame(event, entry);
    this.screencastFrames.set(execution, entry);
    void execution.then(() => this.screencastFrames.delete(execution), (cause) => {
      this.screencastFrames.delete(execution);
      const error = browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: "screencast_frame", cause });
      if (this.pageEntries.get(entry.pageId) === entry) {
        this.record.stream_error = error.message;
        this.emit("state", this.snapshot());
      }
    });
  }

  async drainScreencastFrames(entries, timeoutMs = DEFAULT_OPERATION_DRAIN_TIMEOUT_MS) {
    // Page.stopScreencast 的回执不代表此前帧的截图和 ACK 已经完成。
    const retiring = new Set(entries);
    for (const entry of retiring) entry.retiring = true;
    let timer;
    let results;
    try {
      results = await Promise.race([
        Promise.allSettled([...this.screencastFrames]
          .filter(([, entry]) => retiring.has(entry)).map(([execution]) => execution)),
        new Promise((_, reject) => {
          timer = setTimeout(() => {
            const error = new Error(`浏览器帧回调排空超时: browser_id=${this.id}, timeout_ms=${timeoutMs}`);
            error.code = "browser_frame_drain_timeout";
            reject(error);
          }, timeoutMs);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
    const failures = results.flatMap((result) => result.status === "rejected" ? [result.reason] : []);
    if (failures.length > 0) {
      throw new AggregateError(failures, `浏览器帧回调排空失败: browser_id=${this.id}`, { cause: failures[0] });
    }
  }

  async handleScreencastFrame(event, entry = this.pageEntries.get(this.activePageId)) {
    if (!entry || entry.page.isClosed()) {
      return;
    }
    const documentRevision = entry.documentRevision;
    const frameViewport = this.persistent
      ? { width: event.metadata.deviceWidth, height: event.metadata.deviceHeight, pixelRatio: 1 }
      : this.frameViewport();
    const settings = this.streamSettings();
    const capped = limitFrameSize(frameViewport, settings.pixels);
    const jpeg = frameViewport.pixelRatio === 1 ? Buffer.from(event.data, "base64") : null;
    const screenshot = jpeg ? {
      jpeg, ...(this.persistent || capped.scale < 1 ? jpegFrameSize(jpeg) : {
        pixelWidth: frameViewport.width, pixelHeight: frameViewport.height,
      }),
    } : await this.captureFrameScreenshot(entry, settings.quality);
    if ((this.persistent ? this.clientOrRecordingCanSee(entry) : entry.pageId === this.activePageId)
      && entry.documentRevision === documentRevision) this.publishFrame(entry, {
      frameId: ++this.frameSequence,
      browserId: this.id,
      pageId: entry.pageId,
      documentRevision,
      jpeg: screenshot.jpeg,
      width: frameViewport.width,
      height: frameViewport.height,
      pixelWidth: screenshot.pixelWidth,
      pixelHeight: screenshot.pixelHeight,
      pageScaleFactor: event.metadata.pageScaleFactor || 1,
      // CDP 给出的是帧交换时刻（Unix 秒）；缺失时才使用 Node 观察时刻。
      timestamp: event.metadata.timestamp || Date.now() / 1000,
    });
    await this.sendResourceCommand(entry, "Page.screencastFrameAck", {
      sessionId: event.sessionId,
    });
  }

  clientOrRecordingCanSee(entry) {
    return this.pageEntries.get(entry.pageId) === entry && this.isWebPage(entry.page) && this.hasFrameConsumers(entry);
  }

  async nativeFrameViewport(entry) {
    const { cssVisualViewport } = await this.sendResourceCommand(entry, "Page.getLayoutMetrics");
    return { width: Math.round(cssVisualViewport.clientWidth), height: Math.round(cssVisualViewport.clientHeight), pixelRatio: 1 };
  }

  frameViewport() {
    const deviceState = this.effectiveDeviceState();
    const width = deviceState.viewport.width || DEFAULT_VIEWPORT.width;
    const height = deviceState.viewport.height || DEFAULT_VIEWPORT.height;
    return {
      width,
      height,
      pixelRatio: deviceState.deviceScaleFactor,
    };
  }

  async captureFrameScreenshot(entry, quality, frameViewport = this.frameViewport()) {
    const { width, height, pixelRatio } = frameViewport;
    const size = limitFrameSize(frameViewport, this.streamSettings().pixels);
    const capped = size.scale < pixelRatio;
    // 截图会四舍五入；用已取整的传输尺寸限制两个轴，避免超过像素上限。
    const clipScale = Math.min(size.width / width, size.height / height) / pixelRatio;
    const screenshot = await this.sendResourceCommand(entry, "Page.captureScreenshot", {
      format: "jpeg",
      quality,
      fromSurface: true,
      ...(capped ? { clip: { x: 0, y: 0, width, height, scale: clipScale } } : {}),
    });
    const jpeg = Buffer.from(screenshot.data, "base64");
    return {
      jpeg, ...(this.persistent || capped ? jpegFrameSize(jpeg) : {
        pixelWidth: Math.round(width * pixelRatio), pixelHeight: Math.round(height * pixelRatio),
      }),
    };
  }

  async applyDeviceEmulation(entry) {
    const deviceState = this.effectiveDeviceState();
    const emulation = browserDeviceEmulationOptions(
      this.record.device_profile,
      this.record.device_orientation,
      {
        fallbackUserAgent: this.baseUserAgent,
        fallbackPlatform: this.basePlatform,
        viewport: deviceState.viewport,
        deviceScaleFactor: deviceState.deviceScaleFactor,
        touchEnabled: deviceState.hasTouch,
        ...(this.record.user_agent_override
          ? { userAgent: this.record.user_agent_override }
          : {}),
      },
    );
    try {
      await entry.page.setViewportSize({ width: emulation.width, height: emulation.height });
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: "set_viewport", cause });
    }
    await this.sendResourceCommand(entry, "Emulation.setDeviceMetricsOverride", {
      width: emulation.width,
      height: emulation.height,
      deviceScaleFactor: emulation.deviceScaleFactor,
      mobile: emulation.mobile,
      screenWidth: emulation.screenWidth,
      screenHeight: emulation.screenHeight,
      screenOrientation: emulation.screenOrientation,
    });
    await this.sendResourceCommand(entry, "Emulation.setTouchEmulationEnabled", {
      enabled: emulation.touchEnabled,
      ...(emulation.touchEnabled ? { maxTouchPoints: emulation.maxTouchPoints } : {}),
    });
    await this.sendResourceCommand(entry, "Emulation.setEmitTouchEventsForMouse", {
      enabled: emulation.touchEnabled,
      configuration: emulation.touchEnabled ? "mobile" : "desktop",
    });
    await this.sendResourceCommand(entry, "Emulation.setUserAgentOverride", {
      userAgent: emulation.userAgent,
      platform: emulation.platform,
    });
    const network = getBrowserNetworkProfile(this.record.network_profile_id);
    await this.sendResourceCommand(entry, "Network.emulateNetworkConditions", {
      offline: network.offline,
      latency: network.latency,
      downloadThroughput: network.downloadThroughput,
      uploadThroughput: network.uploadThroughput,
      connectionType: network.offline ? "none" : "wifi",
    });
  }

  async setViewport(width, height, client) {
    return await this.setDeviceSettings({ width, height }, { client });
  }

  async setDeviceProfile(profileId, orientation = DEFAULT_BROWSER_DEVICE_ORIENTATION, client) {
    return await this.setDeviceSettings({
      profileId,
      orientation,
      resetProfileSettings: true,
    }, { client });
  }

  async reloadDevicePage(entry) {
    const targetUrl = entry.actualUrl || entry.url || this.record.url || "about:blank";
    const restorations = [];
    let failure;
    try {
      // TODO: 动态切换 UA 后 Chromium 可能复用桌面文档缓存，仍需强制重新获取页面。
      // 命令抛错也可能已生效；先登记恢复，失败后仍尝试其余恢复。
      restorations.unshift(["Network.setCacheDisabled", { cacheDisabled: false }]);
      await this.sendResourceCommand(entry, "Network.setCacheDisabled", { cacheDisabled: true });
      restorations.unshift(["Network.setBypassServiceWorker", { bypass: false }]);
      await this.sendResourceCommand(entry, "Network.setBypassServiceWorker", { bypass: true });
      const navigationUrl = targetUrl === "about:blank" ? targetUrl : (() => {
        const url = new URL(targetUrl);
        url.searchParams.set("__backyard_device_profile",
          `${this.record.device_profile}-${this.record.device_orientation}-${Date.now()}`);
        return url.toString();
      })();
      for (let attempt = 0; attempt < 2; attempt += 1) {
        try {
          await entry.page.goto(navigationUrl, { timeout: NAVIGATION_TIMEOUT_MS, waitUntil: "domcontentloaded" });
          break;
        } catch (cause) {
          if (attempt === 1 || !String(cause?.message ?? cause).includes("ERR_NETWORK_CHANGED")) {
            throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: "device_profile_goto", cause });
          }
          await new Promise((resolve) => setTimeout(resolve, 250));
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
      if (navigationUrl !== targetUrl) {
        try {
          await entry.page.evaluate((url) => window.history.replaceState(null, document.title, url), targetUrl);
        } catch (cause) {
          throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage: "restore_device_page_url", cause });
        }
      }
    } catch (error) {
      failure = error;
    }
    const cleanupErrors = [];
    for (const [method, params] of restorations) {
      try {
        await this.sendResourceCommand(entry, method, params);
      } catch (error) {
        cleanupErrors.push(error);
      }
    }
    if (cleanupErrors.length > 0) {
      this.record.reconciliation_status = "unknown";
      const errors = failure ? [failure, ...cleanupErrors] : cleanupErrors;
      if (errors.length === 1) throw errors[0];
      const [primary] = errors;
      const combined = new AggregateError(errors,
        `浏览器设备页面恢复未核实: ${errors.map((item) => item.message).join("; ")}`, { cause: primary });
      combined.code = primary.code;
      combined.statusCode = primary.statusCode;
      throw combined;
    }
    if (failure) throw failure;
  }

  assertViewportController(client) {
    if (this.viewportController() !== client) throw new Error("当前窗口只观看画面，不能调整共享视口或画质");
  }

  async changeViewportPresentation(client, { action, width, height, quality }) {
    this.assertViewportController(client);
    if (action === "quality") {
      if (quality === this.streamQuality) return;
      await this.streamTransition;
      this.assertViewportController(client);
      const profile = this.streamProfile || "interactive";
      const previous = this.streamQuality;
      if (this.streaming) await this.stopScreencast();
      try {
        await this.startScreencast(profile, quality);
        await this.captureCurrentPageFrame(this.pageEntries.get(this.activePageId));
      } catch (error) {
        this.streamQuality = previous;
        if (this.streaming) await this.stopScreencast();
        await this.startScreencast(profile);
        throw error;
      }
      this.emit("state", this.snapshot());
      return;
    }
    if ((action === "initialize" && this.followWindow !== null)
      || (action === "resize" && this.followWindow !== true)) return;
    if (action === "fixed") {
      this.followWindow = false;
    } else {
      if (this.record.device_profile !== DEFAULT_BROWSER_DEVICE_PROFILE) {
        throw new Error("请先切回桌面设备，再开启跟随窗口");
      }
      const current = this.frameViewport();
      if (current.width !== width || current.height !== height) {
        return await this.setDeviceSettings({ width, height }, { followWindow: true, client });
      }
      this.followWindow = true;
    }
    this.emit("state", this.snapshot());
  }

  async setDeviceSettings(settings = {}, { followWindow, client } = {}) {
    if (this.persistent) throw new Error("完整 Chromium 使用原生窗口视口，不支持设备仿真");
    this.assertRunning();
    if (!settings || typeof settings !== "object" || Array.isArray(settings)) {
      throw new Error("浏览器设备设置必须是 object");
    }
    if (settings.deviceScaleFactor !== undefined && settings.deviceScaleFactor !== null
      && (!Number.isFinite(settings.deviceScaleFactor)
        || settings.deviceScaleFactor < 0.1
        || settings.deviceScaleFactor > 8)) {
      throw new Error("deviceScaleFactor 必须在 0.1 到 8 之间");
    }
    if (settings.userAgent !== undefined && settings.userAgent !== null
      && (typeof settings.userAgent !== "string" || settings.userAgent.length > 2000)) {
      throw new Error("userAgent 必须是长度不超过 2000 的字符串");
    }
    if (settings.touchSimulation !== undefined && settings.touchSimulation !== null
      && typeof settings.touchSimulation !== "boolean") {
      throw new Error("touchSimulation 必须是 boolean");
    }
    const profileId = settings.profileId ?? this.record.device_profile;
    const orientation = settings.orientation ?? this.record.device_orientation;
    if (typeof profileId !== "string" || !profileId.trim()) {
      throw new Error("浏览器设备配置不能为空");
    }
    const nextBaseState = resolveBrowserDeviceState(profileId, orientation);
    const previousSettings = {
      device_profile: this.record.device_profile,
      device_orientation: this.record.device_orientation,
      viewport_override: this.record.viewport_override
        ? { ...this.record.viewport_override }
        : null,
      device_scale_factor_override: this.record.device_scale_factor_override,
      user_agent_override: this.record.user_agent_override,
      touch_simulation_override: this.record.touch_simulation_override,
      network_profile_id: this.record.network_profile_id,
    };
    const profileChanged = previousSettings.device_profile !== nextBaseState.id;
    const orientationChanged = previousSettings.device_orientation !== nextBaseState.orientation;
    const resetProfileSettings = settings.resetProfileSettings === true;
    const resetAll = settings.reset === true;
    const previousFollowWindow = this.followWindow;
    const nextNetworkProfileId = resetAll || resetProfileSettings
      ? DEFAULT_BROWSER_NETWORK_PROFILE
      : (settings.networkProfileId ?? (profileChanged
        ? DEFAULT_BROWSER_NETWORK_PROFILE
        : previousSettings.network_profile_id));
    getBrowserNetworkProfile(nextNetworkProfileId);

    let viewportOverride = previousSettings.viewport_override;
    if (resetAll || resetProfileSettings || profileChanged) {
      viewportOverride = null;
    }
    if (orientationChanged && viewportOverride && settings.width === undefined && settings.height === undefined) {
      viewportOverride = {
        width: viewportOverride.height,
        height: viewportOverride.width,
      };
    }
    if (settings.width !== undefined || settings.height !== undefined) {
      const currentViewport = viewportOverride || nextBaseState.viewport;
      const width = settings.width ?? currentViewport.width;
      const height = settings.height ?? currentViewport.height;
      if (!Number.isInteger(width) || width <= 0 || width > 4096
        || !Number.isInteger(height) || height <= 0 || height > 4096) {
        throw new Error(`非法 viewport: ${width}x${height}`);
      }
      viewportOverride = {
        width,
        height,
      };
    }
    await this.streamTransition;
    if (client) this.assertViewportController(client);
    this.record.device_profile = nextBaseState.id;
    this.record.device_orientation = nextBaseState.orientation;
    this.record.viewport_override = viewportOverride;
    this.record.device_scale_factor_override = resetAll || resetProfileSettings
      ? null
      : (settings.deviceScaleFactor === undefined
        ? profileChanged ? null : previousSettings.device_scale_factor_override
        : settings.deviceScaleFactor);
    this.record.user_agent_override = resetAll || resetProfileSettings
      ? null
      : (settings.userAgent === undefined
        ? profileChanged ? null : previousSettings.user_agent_override
        : settings.userAgent || null);
    this.record.touch_simulation_override = resetAll || resetProfileSettings
      ? null
      : (settings.touchSimulation === undefined
        ? profileChanged ? null : previousSettings.touch_simulation_override
        : settings.touchSimulation);
    this.record.network_profile_id = nextNetworkProfileId;
    this.syncDeviceStateRecord();

    const previousEffectiveState = resolveBrowserDeviceState(
      previousSettings.device_profile,
      previousSettings.device_orientation,
      {
        ...(previousSettings.viewport_override
          ? { viewport: previousSettings.viewport_override }
          : {}),
        ...(previousSettings.device_scale_factor_override !== null
          ? { deviceScaleFactor: previousSettings.device_scale_factor_override }
          : {}),
        ...(previousSettings.touch_simulation_override !== null
          ? { touchEnabled: previousSettings.touch_simulation_override }
          : {}),
        ...(previousSettings.user_agent_override
          ? { userAgent: previousSettings.user_agent_override }
          : {}),
      },
    );
    const shouldStream = this.hasFrameConsumers();
    const previousStreamProfile = this.streamProfile || "interactive";
    try {
      if (this.streaming) {
        await this.stopScreencast();
      }
      for (const entry of this.pageEntries.values()) {
        await this.applyDeviceEmulation(entry);
      }
      const deviceEmulationChanged = profileChanged
        || orientationChanged
        || previousEffectiveState.userAgent !== this.effectiveDeviceState().userAgent
        || previousEffectiveState.hasTouch !== this.effectiveDeviceState().hasTouch;
      if (deviceEmulationChanged) {
        for (const entry of this.pageEntries.values()) {
          await this.reloadDevicePage(entry);
        }
      }
      if (shouldStream) await this.startScreencast(previousStreamProfile);
      if (followWindow !== undefined) this.followWindow = followWindow;
      else if (settings.width !== undefined || settings.height !== undefined || settings.profileId !== undefined
        || settings.orientation !== undefined || resetAll || resetProfileSettings) this.followWindow = false;
      if (shouldStream) {
        const activeEntry = this.pageEntries.get(this.activePageId);
        if (activeEntry) {
          await this.captureCurrentPageFrame(activeEntry);
        }
      }
      return await this.syncAndEmitState();
    } catch (error) {
      Object.assign(this.record, previousSettings);
      this.followWindow = previousFollowWindow;
      this.syncDeviceStateRecord();
      const rollbackErrors = [];
      for (const entry of this.pageEntries.values()) {
        try {
          await this.applyDeviceEmulation(entry);
        } catch (rollbackError) {
          rollbackErrors.push(rollbackError);
        }
      }
      if (shouldStream) {
        try {
          await this.startScreencast(previousStreamProfile);
        } catch (rollbackError) {
          rollbackErrors.push(rollbackError);
        }
      }
      if (rollbackErrors.length === 0) throw error;
      this.record.reconciliation_status = "unknown";
      const failure = new AggregateError([error, ...rollbackErrors],
        `浏览器设备设置失败且回滚未核实: ${[error, ...rollbackErrors].map((item) => item.message).join("; ")}`, { cause: error });
      failure.code = error.code;
      failure.statusCode = error.statusCode;
      throw failure;
    }
  }

  async saveDevicePreset(name) {
    this.assertRunning();
    if (typeof name !== "string" || !name.trim()) {
      throw new Error("设备预设名称不能为空");
    }
    const preset = {
      // 非 canonical 身份：Node 进程生成的 preset_/* 本地 id 允许继续使用 v4。
      id: `preset_${randomUUID().replaceAll("-", "")}`,
      name: name.trim().slice(0, 80),
      profile_id: this.record.device_profile,
      orientation: this.record.device_orientation,
      viewport: { ...this.effectiveDeviceState().viewport },
      device_scale_factor: this.effectiveDeviceState().deviceScaleFactor,
      user_agent: this.record.user_agent_override,
      touch_simulation: this.effectiveDeviceState().hasTouch,
      network_profile_id: this.record.network_profile_id,
      created_at: nowIso(),
    };
    this.record.device_presets = [
      ...this.record.device_presets.filter((item) => item.name !== preset.name),
      preset,
    ].slice(-20);
    return await this.syncAndEmitState();
  }

  async dispatchPointer(message, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(
      () => (entry?.pointerController ?? this.pointerController).dispatch((entry?.cdpSession ?? this.cdpSession), message), entry);
  }

  async dispatchKey(message, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(() => dispatchKey((entry?.cdpSession ?? this.cdpSession), message), entry);
  }

  async insertText(text, entry) {
    this.assertRunning({ requirePage: !entry });
    await insertText((entry?.cdpSession ?? this.cdpSession), text);
  }

  async readClipboardText(entry) {
    this.assertRunning({ requirePage: !entry });
    const pageId = (entry?.pageId ?? this.activePageId);
    try {
      return await (entry?.page ?? this.page).evaluate(() => {
        const active = document.activeElement;
        if (active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement) {
          const start = active.selectionStart;
          const end = active.selectionEnd;
          if (typeof start === "number" && typeof end === "number" && end > start) {
            return active.value.slice(start, end);
          }
        }
        return window.getSelection()?.toString() || "";
      });
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "read_clipboard", cause });
    }
  }

  async findText(query, backwards = false, entry) {
    this.assertRunning({ requirePage: !entry });
    const pageId = (entry?.pageId ?? this.activePageId);
    let found;
    try {
      // TODO: window.find 是 Chromium 集成浏览器的兼容接口，未来替换为可返回匹配计数的查找实现。
      found = await (entry?.page ?? this.page).evaluate(
        ({ text, searchBackwards }) => window.find(text, false, searchBackwards, true, false, false, false),
        { text: query, searchBackwards: backwards },
      );
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId, stage: "find_text", cause });
    }
    return { ...this.snapshot(), find_found: found, find_query: query };
  }

  async inspectElement(point, entry) {
    this.assertRunning({ requirePage: !entry });
    return await inspectPageElement((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), point, (entry?.documentRevision ?? this.documentRevision));
  }

  async readSummary({ timeoutMs = TOOL_TIMEOUT_MS } = {}, entry) {
    this.assertRunning({ requirePage: !entry });
    const execution = {
      page: entry?.page ?? this.page,
      pageId: entry?.pageId ?? this.activePageId,
      recovery: null,
    };
    let result;
    try {
      result = await withTimeout(
        readBrowserSummary(execution.page, entry?.refSelectors ?? this.refSelectors, entry?.documentRevision ?? this.documentRevision),
        timeoutMs,
        "浏览器页面读取",
        {
          onTimeout: () => this.recoverAfterPlaywrightTimeout(execution),
        },
      );
    } catch (cause) {
      // 超时已有重置与重试合同；采集失败按当前页面身份发布，原生原因只进入诊断。
      if (cause instanceof BrowserToolTimeoutError) throw cause;
      throw browserRuntimeFailure({ browserId: this.id, pageId: execution.pageId, stage: "read_summary", cause });
    }
    if (!entry || entry.pageId === this.activePageId) {
      this.record.url = result.url;
      this.record.title = result.title;
    }
    const activeEntry = entry ?? this.pageEntries.get(this.activePageId);
    if (activeEntry) {
      activeEntry.url = result.url;
      activeEntry.title = result.title;
    }
    const state = this.viewSnapshot(this.snapshot(), entry?.pageId);
    return {
      ...result,
      ...(entry ? { runtime_generation: this.chromiumInstanceGeneration } : {}),
      active_page_id: state.active_page_id,
      pages: state.pages,
    };
  }

  async runPageActionWithModalDetection(action, entry) {
    const modal = entry ?? this.pageEntries.get(this.activePageId);
    if (modal?.pendingDialog || modal?.pendingFileChooser) {
      throw new Error("当前页面已有待处理浏览器对话框，请先调用 handleDialog。");
    }

    let onModal = null;
    let timer = null;
    const modalPromise = new Promise((resolve) => {
      onModal = (event) => {
        if (modal?.pageId === event.pageId) resolve({ source: "modal", kind: event.kind });
      };
      this.on("browser-modal", onModal);
      timer = setTimeout(
        () => resolve({ source: "timeout", kind: null }),
        BROWSER_MODAL_DETECTION_MS,
      );
    });
    const actionPromise = Promise.resolve().then(action);
    try {
      const winner = await Promise.race([
        actionPromise.then(() => ({ source: "action", kind: null })),
        modalPromise,
      ]);
      if (winner.source === "modal") {
        actionPromise.catch(() => undefined);
        await this.syncAndEmitState({ entry });
        return winner.kind;
      }
      await actionPromise;
      return null;
    } finally {
      if (onModal) {
        this.off("browser-modal", onModal);
      }
      if (timer) {
        clearTimeout(timer);
      }
    }

  }

  async click(args, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(() => runWithStaleSelectorRecovery(
      (entry?.page ?? this.page),
      (entry?.refSelectors ?? this.refSelectors),
      args,
      () => clickElement((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), args),
      () => this.readSummary(undefined, entry),
    ), entry);
    return await this.syncAndEmitState({ entry });
  }

  async hover(args, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(() => runWithStaleSelectorRecovery(
      (entry?.page ?? this.page),
      (entry?.refSelectors ?? this.refSelectors),
      args,
      () => hoverElement((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), args),
      () => this.readSummary(undefined, entry),
    ), entry);
    return await this.syncAndEmitState({ entry });
  }

  async typeInPage(args, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(() => runWithStaleSelectorRecovery(
      (entry?.page ?? this.page),
      (entry?.refSelectors ?? this.refSelectors),
      args,
      () => typeInPage((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), args),
      () => this.readSummary(undefined, entry),
    ), entry);
    return await this.syncAndEmitState({ entry });
  }

  async drag(args, entry) {
    this.assertRunning({ requirePage: !entry });
    await this.runPageActionWithModalDetection(() => runWithStaleSelectorRecovery(
      (entry?.page ?? this.page),
      (entry?.refSelectors ?? this.refSelectors),
      args,
      () => dragElement((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), args),
      () => this.readSummary(undefined, entry),
    ), entry);
    return await this.syncAndEmitState({ entry });
  }

  async handleDialog(args, entry) {
    this.assertRunning({ requirePage: !entry });
    const target = entry ?? this.pageEntries.get(this.activePageId);
    if (!target) throw new Error("原对话框标签页已失效");
    const result = await handleDialog(this, args, target);
    return { ...result, state: await this.syncAndEmitState({ entry }) };
  }

  async screenshot(args, { timeoutMs = TOOL_TIMEOUT_MS } = {}, entry) {
    this.assertRunning({ requirePage: !entry });
    const execution = {
      page: (entry?.page ?? this.page),
      pageId: (entry?.pageId ?? this.activePageId),
      recovery: null,
    };
    const buffer = await withTimeout(
      runWithStaleSelectorRecovery(
        (entry?.page ?? this.page),
        (entry?.refSelectors ?? this.refSelectors),
        args,
        () => screenshotPage((entry?.page ?? this.page), (entry?.refSelectors ?? this.refSelectors), args),
        () => this.readSummary(undefined, entry),
      ),
      timeoutMs,
      "浏览器截图",
      {
        onTimeout: () => this.recoverAfterPlaywrightTimeout(execution),
      },
    );
    const written = await this.manager.writeScreenshot(this.id, buffer);
    // 工具截图由可见串行队列结算，页面观察随同一操作终态保存和发布。
    await this.syncPageState({ entry, persist: false });
    return {
      screenshot_id: written.screenshot_id,
      screenshot_url: `/api/browsers/${this.id}/screenshots/${written.screenshot_id}`,
      mime_type: "image/png",
      byte_length: buffer.byteLength,
    };
  }

  async saveDisplayScreenshot(frame, entry) {
    this.assertRunning({ requirePage: !entry });
    if (!frame || frame.pageId !== (entry?.pageId ?? this.activePageId) || frame.documentRevision !== (entry?.documentRevision ?? this.documentRevision)) {
      throw new Error("画面已切换或未确认，截图未保存");
    }
    return await this.manager.stateStore.saveDisplayScreenshot(frame);
  }

  async debugSnapshot(entry) {
    this.assertRunning({ requirePage: !entry });
    entry ??= this.pageEntries.get(this.activePageId);
    if (!entry) {
      throw new Error(`当前没有活动浏览器标签页: browser_id=${this.id}`);
    }
    let elements;
    let sources;
    let title;
    let stage = "debug_dom";
    try {
      elements = await entry.page.evaluate(() => {
        const maxDepth = 5;
        const maxChildren = 80;
        const summarize = (node, path, depth) => {
          if (!(node instanceof Element) || depth > maxDepth) return null;
          const attributes = {};
          const nodeAttributes = node.attributes;
          const attributeCount = Math.min(nodeAttributes.length, 20);
          for (let index = 0; index < attributeCount; index += 1) {
            const attribute = nodeAttributes[index];
            attributes[attribute.name] = attribute.value.slice(0, 300);
          }
          let text = "";
          const childNodes = node.childNodes;
          for (let index = 0; index < childNodes.length && text.length < 240; index += 1) {
            const child = childNodes[index];
            if (child.nodeType !== Node.TEXT_NODE) continue;
            // 单次词段也限制为240字符；超长单词不必先完整匹配再截断。
            for (const [word] of (child.textContent || "").matchAll(/\S{1,240}/g)) {
              text = (text ? `${text} ${word}` : word).slice(0, 240);
              if (text.length === 240) break;
            }
          }
          const children = [];
          if (depth < maxDepth) {
            const childElements = node.children;
            const childCount = Math.min(childElements.length, maxChildren);
            for (let index = 0; index < childCount; index += 1) {
              children.push(summarize(childElements[index], `${path}.${index}`, depth + 1));
            }
          }
          return {
            node_id: path,
            tag: node.tagName.toLowerCase(),
            attributes,
            text,
            children,
          };
        };
        return summarize(document.documentElement, "0", 0);
      });
      stage = "debug_sources";
      sources = await entry.page.evaluate(() => {
        const sourceTypes = new Set(["script", "stylesheet", "link", "css", "fetch", "xmlhttprequest"]);
        const seen = new Set();
        const sources = [];
        for (const resource of performance.getEntriesByType("resource")) {
          const url = resource.name;
          if (!url || seen.has(url)
            || !(sourceTypes.has(resource.initiatorType) || /\.(?:js|css|map)(?:$|\?)/i.test(url))) continue;
          seen.add(url);
          sources.push({
            url,
            type: resource.initiatorType || "resource",
            duration_ms: Math.round(resource.duration),
          });
          // 保留前200个有效且唯一的来源，不为丢弃的后缀组装记录。
          if (sources.length === 200) break;
        }
        return sources;
      });
      stage = "debug_title";
      title = entry.title || await entry.page.title();
    } catch (cause) {
      throw browserRuntimeFailure({ browserId: this.id, pageId: entry.pageId, stage, cause });
    }
    return {
      page_id: entry.pageId,
      title,
      url: entry.url || entry.page.url(),
      elements,
      sources,
      ...entry.diagnostics.snapshot(),
      captured_at: nowIso(),
    };
  }

  async clearNetworkRequests(entry) {
    this.assertRunning({ requirePage: !entry });
    const activeEntry = entry ?? this.pageEntries.get(this.activePageId);
    if (activeEntry) {
      activeEntry.diagnostics.clearNetworkRequests();
    }
    return await this.syncAndEmitState({ persist: false, entry });
  }

  async runPlaywrightCode(args, entry) {
    // 脚本与插件共用 Node 进程；不能证明脚本结束后没有遗留监听，因此本进程内互斥。
    for (const session of this.manager.browsersById?.values() ?? []) session.assertPublicAccess();
    this.manager.scriptUsed = true;
    this.assertRunning({ requirePage: !entry });
    const execution = {
      page: (entry?.page ?? this.page),
      pageId: (entry?.pageId ?? this.activePageId),
      recovery: null,
    };
    let result = null;
    const modalKind = await this.runPageActionWithModalDetection(async () => {
      try {
        result = await runPlaywrightCode(
          { page: (entry?.page ?? this.page), context: this.context, browser: this.browserHandle,
            trackExecution: (promise) => this.operationQueue.track(promise) },
          args,
          {
            onTimeout: () => this.recoverAfterPlaywrightTimeout(execution),
          },
        );
      } catch (cause) {
        // Node模块加载等原生错误没有errno/syscall，仍会在正文暴露宿主位置。
        // 按Node保留错误码识别，不检查正文；用户业务code、脚本语法和工具超时沿原合同。
        const nodeCode = cause?.code;
        const nodeFailure = typeof nodeCode === "string"
          && (nodeCode.startsWith("ERR_") || nodeCode === "MODULE_NOT_FOUND");
        if (!nodeFailure && (typeof cause?.errno !== "number" || typeof cause?.syscall !== "string")) throw cause;
        throw browserRuntimeFailure({ browserId: this.id, pageId: execution.pageId, stage: "run_code", cause });
      }
    }, entry);
    await this.syncAndEmitState({ entry });
    if (modalKind) {
      return {
        result: null,
        summary: `${modalKind === "dialog" ? "Playwright 代码触发了浏览器对话框" : "Playwright 代码触发了文件选择对话框"}，请调用 handleDialog 继续。`,
        state: this.snapshot(),
      };
    }
    return result;
  }

  async recoverAfterPlaywrightTimeout(execution) {
    if (execution.recovery) return await execution.recovery;
    execution.recovery = this.operationQueue.track((async () => {
      if (this.persistent) {
        // 超时脚本可能仍持有旧页面，不按地址或焦点把它重定向到另一个标签。
        if (this.pageEntries.get(execution.pageId)?.page === execution.page && !execution.page.isClosed()) {
          await execution.page.close();
        }
        return;
      }
      if (this.page !== execution.page || this.record.status !== "running") {
        return;
      }
      const entry = this.pageEntries.get(execution.pageId);
      if (!entry || !this.context || !this.browser) {
        throw new Error(`超时后的浏览器页面无法重置: browser_id=${this.id}`);
      }
      const recoveryUrl = entry.requestedUrl || this.record.url || "about:blank";
      this.recoveringTimedOutPageIds.add(execution.pageId);
      try {
        if (typeof execution.page.isClosed === "function" && execution.page.isClosed()) {
          throw new Error(`超时恢复前页面已关闭: page_id=${execution.pageId}`);
        }

        // 超时只会取消工具暴露的 signal，用户脚本本身可能仍在 Playwright
        // 调用中。必须先隔离出新 Page，再关闭旧 Page，避免恢复导航与旧脚本
        // 并发操作同一个页面，导致下一次短调用继续卡住或收到旧错误。
        const replacementPage = await this.createRuntimePage();
        const registration = this.pageRegistrationPromises.get(replacementPage);
        const replacementEntry = registration
          ? await registration
          : await this.registerPage(replacementPage, { activate: true });
        if (this.activePageId !== replacementEntry.pageId) {
          await this.activatePage(replacementEntry.pageId);
        }
        await execution.page.close();
        if (recoveryUrl !== "about:blank") {
          await this.goto(recoveryUrl);
        } else {
          await this.syncAndEmitState();
        }
        this.record.resource_transition_error = null;
        this.record.error_message = null;
      } finally {
        this.recoveringTimedOutPageIds.delete(execution.pageId);
      }
    })().catch((cause) => {
      // 后续操作也等待同一屏障；不能让原生异常从这条链重新进入普通响应。
      throw new Error(`浏览器页面恢复失败: browser_id=${this.id}, page_id=${execution.pageId}, stage=reset_page`, { cause });
    }));
    this.timeoutRecovery = execution.recovery;
    await execution.recovery;
  }
}
