import { runtimeResourceUri } from "./resourceUri.js";
import { attachServiceUrl, bindAttachRun, createAttachGateway } from "./serviceAddress.js";
import { bindBrowserInputEvents } from "./browserInputEvents.js";
import { receiveResourceAppearance } from "./shared/resourceAppearance.js";
import { decodeBrowserBinaryFrame, encodeBrowserClientMessage } from "@backyard/plugin-sdk/browser-protocol";
import { bindBrowserToolbarEvents } from "./browserToolbarEvents.js";
import { createBrowserModalUi, bindWebsiteFill } from "./browserModalUi.js";
import { createBrowserCollaborationUi } from "./browserCollaborationUi.js";
import { createBrowserShortcuts } from "./browserShortcuts.js";
import { renderDebugElementTree } from "./browserDebugElementTree.js";
import {
  createOpaqueId,
  shortUrlLabel,
  statusLabel,
} from "./browserClientUtils.js";
import {
  formatBrowserElementBasicClipboard,
  formatBrowserElementClipboard,
} from "./browserElementContext.js";

import { createBrowserViewportPresentation } from "./browserViewportPresentation.js";
import { attachNativeWindow } from "./browserNativeWindow.js";

const params = new URLSearchParams(window.location.search);
const browserId = params.get("browserId");
const announceAppearance = receiveResourceAppearance("browser", browserId);
const workspaceId = params.get("workspaceId");
const targetGatewayId = params.get("target_gateway_id");
const gatewayConnectionId = params.get("gateway_connection_id");
const ownerApiBase = window.location.origin;
let ownerResource = null;
let attachRequest = null;
let browserDownloadService = null;
const participantStorageKey = `backyard-browser-participant:${workspaceId || "local"}:${browserId || "unknown"}`;
let participantId = window.sessionStorage.getItem(participantStorageKey);
if (!participantId) {
  participantId = createOpaqueId("user");
  window.sessionStorage.setItem(participantStorageKey, participantId);
}
const gateway = createAttachGateway({ workspaceId, targetGatewayId, gatewayConnectionId });
const confirmRun = bindAttachRun("browser");
document.documentElement.classList.toggle("embedded-browser", params.get("embedded") === "1");

const browserShell = document.querySelector(".browser-shell");
const statusLine = document.querySelector("#status-line");
const browserTools = document.querySelector("#browser-tools");
const copyTabButton = document.querySelector("#copy-tab-uri");
const copyCurrentTab = document.querySelector("#copy-current-tab-uri");
const copyCurrentUrl = document.querySelector("#copy-current-url");
const copyInstance = document.querySelector("#copy-browser-uri");
const resourceOwner = { gatewayId: targetGatewayId, workspaceId };
let requestedPageId = params.get("pageId");
let livePages = new Set();
let committedUrl = null;
const browserToolsSummary = browserTools.querySelector("summary");
const browserPages = document.querySelector("#browser-pages");
const elementSelection = document.querySelector("#element-selection");
const elementSelectionLabel = document.querySelector("#element-selection-label");
const attachToggle = document.querySelector("#attach-toggle");
const attachToggleLabel = attachToggle.querySelector(".sr-only");
const refreshStateButton = document.querySelector("#refresh-state");
const debugToggle = document.querySelector("#debug-toggle");
const agentLockToggle = document.querySelector("#agent-lock-toggle");
const agentLockToggleLabel = agentLockToggle.querySelector(".sr-only");
const elementPickerToggle = document.querySelector("#element-picker-toggle");
const copyBrowserLogsButton = document.querySelector("#copy-browser-logs");
const backButton = document.querySelector("#back-button");
const forwardButton = document.querySelector("#forward-button");
const reloadButton = document.querySelector("#reload-button");
const urlForm = document.querySelector("#url-form");
const addressInput = document.querySelector("#address-input");
const goButton = document.querySelector("#go-button");
const deviceProfileSelect = document.querySelector("#device-profile-select");
const deviceWidthInput = document.querySelector("#device-width-input");
const deviceHeightInput = document.querySelector("#device-height-input");
const deviceSizeApplyButton = document.querySelector("#device-size-apply");
const deviceDprSelect = document.querySelector("#device-dpr-select");
const deviceFitButton = document.querySelector("#device-fit-button");
const deviceRotateButton = document.querySelector("#device-rotate-button");
const deviceNetworkSelect = document.querySelector("#device-network-select");
const deviceSaveMenu = document.querySelector("#device-save-menu");
const devicePresetName = document.querySelector("#device-preset-name");
const deviceSavePresetButton = document.querySelector("#device-save-preset");
const deviceSettingsMenu = document.querySelector("#device-settings-menu");
const deviceUaInput = document.querySelector("#device-ua-input");
const deviceTouchInput = document.querySelector("#device-touch-input");
const deviceScreenshotButton = document.querySelector("#device-screenshot-button");
const savedCaptureButton = document.querySelector("#saved-browser-capture");
const recordingControl = document.querySelector("#browser-recording");
const recordingStatus = document.querySelector("#browser-recording-status");
const recordingButtons = [...document.querySelectorAll("[data-recording-action]")];
const savedRecordingButton = document.querySelector("#saved-browser-recording");
const deviceResetButton = document.querySelector("#device-reset-button");
const browserTabList = document.querySelector("#browser-tab-list");
const newTabButton = document.querySelector("#new-tab-button");
const downloadShelf = document.querySelector("#download-shelf");
const downloadSummary = document.querySelector("#download-summary");
const downloadList = document.querySelector("#download-list");
const screenStage = document.querySelector("#screen-stage");
const nativeToggle = document.querySelector("#native-browser-toggle");
const nativeScreen = document.querySelector("#native-browser-screen");
const screenScroll = document.querySelector("#screen-scroll");
const screenContent = document.querySelector("#screen-content");
const canvas = document.querySelector("#screen-canvas");
const keyboardTarget = document.querySelector("#browser-input-proxy");
const overlay = document.querySelector("#screen-overlay");
const elementHighlight = document.querySelector("#element-highlight");
const elementHighlightLabel = document.querySelector("#element-highlight-label");
const participantCursors = document.querySelector("#participant-cursors");
const browserModal = document.querySelector("#browser-modal");
const browserModalForm = document.querySelector("#browser-modal-form");
const browserModalTitle = document.querySelector("#browser-modal-title");
const browserModalMessage = document.querySelector("#browser-modal-message");
const browserModalPrompt = document.querySelector("#browser-modal-prompt");
const browserModalFiles = document.querySelector("#browser-modal-files");
const browserModalCancel = document.querySelector("#browser-modal-cancel");
const browserModalAccept = document.querySelector("#browser-modal-accept");
const browserContextMenu = document.querySelector("#browser-context-menu");
const findBar = document.querySelector("#find-bar");
const findInput = document.querySelector("#find-input");
const findPrevious = document.querySelector("#find-previous");
const findClose = document.querySelector("#find-close");
const debugPanel = document.querySelector("#debug-panel");
const debugBannerClose = document.querySelector("#debug-banner-close");
const debugRefresh = document.querySelector("#debug-refresh");
const debugClose = document.querySelector("#debug-close");
const debugClear = document.querySelector("#debug-clear");
const debugPageLabel = document.querySelector("#debug-page-label");
const debugElementsTree = document.querySelector("#debug-elements-tree");
const debugConsoleList = document.querySelector("#debug-console-list");
const debugSourcesList = document.querySelector("#debug-sources-list");
const debugNetworkList = document.querySelector("#debug-network-list");
const debugDrawerSummary = document.querySelector("#debug-drawer-summary");
const debugDrawerToggle = document.querySelector("#debug-drawer-toggle");
const debugTabs = [...document.querySelectorAll("[data-debug-tab]")];
const debugContents = [...document.querySelectorAll("[data-debug-content]")];
const context = canvas.getContext("2d", { alpha: false });

let socket = null;
let attached = false;
let deleted = false;
let manualDetach = false;
let reconnectTimer = null;
let reconnectAttempt = 0;
let currentStatus = null;
let visible = false;
let nativeMode = false;
let persistentBrowser = false;
let runtimeGeneration = null;
let retainedTab = null;
let selectedTabAvailable = true;
let nativeConnection = null;
// 当前 attach 页面的解码序号；切页也递增以废弃旧结果，不是后端 frameId。
let frameDecodeSequence = 0;
let pendingFrame = null;
let renderingFrame = false;
let pickingElement = false;
let selectedElement = null;
let pendingElementSelection = null;
let displayedFrame = null;
let savedCapture = null;
let recording = null;
let recordingRequestInFlight = false;
let capturePending = false;
let browserToolLogs = [];
let inspectTimer = null;
let pendingInspectPoint = null;
let agentAccessLocked = false;
let agentLockOwnerId = null;
let agentLockExpiryTimer;
let clientOperationSequence = 0;
let pendingNavigationUrl = null;
let browserModalUi = null;
let collaborationUi = null;
let handleBrowserShortcut = null;
let currentActivePageId = null;
let currentDocumentRevision = null;
let currentPreviewFile = null;
let selectingHtml = false;
let waitingForFramePageId = null;
let currentBlockingMessage = "";
/** @type {{width: number, height: number}} 远端页面的 CSS 视口，不是 JPEG 或画布后备像素尺寸。 */
let remoteViewport = { width: 1280, height: 800 };
let remoteViewportInitialized = false;
let viewportInputsDirty = false;
let fitViewportToWindow = true;
let autoFitSuppressed = false;
let viewportZoom = 1;
let viewportDrag = null;
/** @type {{x: number, y: number}|null} 画面在本地 screenScroll 内容区内的显示偏移，单位为 CSS 像素。 */
let viewportDisplayPosition = null;
let currentDeviceSnapshot = null;
let debugSnapshotData = null;

function clampViewportDisplayPosition(displayPosition) {
  const visibleMarginCssPx = 12;
  const contentDisplayRect = screenContent.getBoundingClientRect();
  return {
    x: Math.max(visibleMarginCssPx - contentDisplayRect.width, Math.min(screenScroll.clientWidth - visibleMarginCssPx, displayPosition.x)),
    y: Math.max(visibleMarginCssPx - contentDisplayRect.height, Math.min(screenScroll.clientHeight - visibleMarginCssPx, displayPosition.y)),
  };
}

function layoutScreen() {
  const containerWidth = screenScroll.clientWidth;
  const containerHeight = screenScroll.clientHeight;
  const viewport = remoteViewport;
  if (containerWidth <= 0 || containerHeight <= 0 || viewport.width <= 0 || viewport.height <= 0) {
    return;
  }
  const autoFit = browserShell.classList.contains("debug-open")
    && currentDeviceProfile?.is_mobile === true
    && !autoFitSuppressed;
  const scale = autoFit || fitViewportToWindow
    ? Math.min(
      containerWidth / viewport.width,
      containerHeight / viewport.height,
    )
    : viewportZoom;
  screenScroll.classList.toggle("fit-screen", autoFit || fitViewportToWindow);
  deviceFitButton.setAttribute("aria-pressed", String(autoFit || fitViewportToWindow));
  deviceFitButton.title = autoFit || fitViewportToWindow
    ? "适应窗口"
    : `实际尺寸 (1:1) · 缩放 ${Math.round(viewportZoom * 100)}%`;
  const contentWidth = Math.max(1, Math.floor(viewport.width * Math.max(0.05, scale)));
  const contentHeight = Math.max(1, Math.floor(viewport.height * Math.max(0.05, scale)));
  screenContent.style.width = `${contentWidth}px`;
  screenContent.style.height = `${contentHeight}px`;
  if (viewportDrag === null && viewportDisplayPosition === null) {
    const canCenter = contentWidth <= containerWidth && contentHeight <= containerHeight;
    screenContent.style.left = canCenter ? "50%" : "0";
    screenContent.style.top = canCenter ? "50%" : "0";
    screenContent.style.transform = canCenter ? "translate(-50%, -50%)" : "none";
  } else if (viewportDisplayPosition) {
    screenContent.style.left = `${viewportDisplayPosition.x}px`;
    screenContent.style.top = `${viewportDisplayPosition.y}px`;
    screenContent.style.transform = "none";
  }
}

function setDebugVisibility(open) {
  debugPanel.hidden = !open;
  debugToggle.hidden = open;
  browserShell.classList.toggle("debug-open", open);
  if (open) {
    autoFitSuppressed = false;
  }
  layoutScreen();
}

function setStatus(message, error = false) {
  statusLine.textContent = message;
  statusLine.hidden = !message;
  browserToolsSummary.classList.toggle("has-error", error);
  statusLine.dataset.status = message;
  statusLine.classList.toggle("error", error);
}

function setRemoteViewport(viewport) {
  const viewportChanged = remoteViewport.width !== viewport.width || remoteViewport.height !== viewport.height;
  remoteViewport = {
    width: viewport.width,
    height: viewport.height,
  };
  remoteViewportInitialized = true;
  if (viewportChanged) {
    clearCanvas();
    if (attached && currentStatus === "running") {
      waitingForFramePageId = currentActivePageId;
      overlay.hidden = false;
      overlay.textContent = currentBlockingMessage || "正在加载浏览器画面…";
    }
  }
  layoutScreen();
}

const viewportPresentation = createBrowserViewportPresentation({
  screen: screenScroll, send: sendIfAttached, initialize: window.location.hash === "#follow-window",
});
const screenResizeObserver = new ResizeObserver(() => {
  layoutScreen();
  viewportPresentation.resize();
});
screenResizeObserver.observe(screenScroll);
window.addEventListener("resize", layoutScreen);

canvas.width = 1280;
canvas.height = 800;
clearCanvas();

function addBrowserToolLog(level, message) {
  const entry = { level, message, time: new Date() };
  browserToolLogs = [...browserToolLogs, entry].slice(-100);
  const logger = console[level] || console.log;
  logger.call(console, `[Backyard Browser] ${message}`);
}

function formatBrowserToolLogs() {
  return browserToolLogs.map((entry) => {
    const time = entry.time.toLocaleTimeString();
    return `[${time}] ${entry.level}: ${entry.message}`;
  }).join("\n");
}

async function copyBrowserLogs() {
  if (browserToolLogs.length === 0) {
    setStatus("当前没有可复制的日志", true);
    return;
  }
  await collaborationUi.copyText(formatBrowserToolLogs());
  const message = `已复制 ${browserToolLogs.length} 条日志到本地剪贴板`;
  setStatus(message);
  addBrowserToolLog("info", message);
}


function backendWsUrl(service) {
  return attachServiceUrl(service, { workspaceId, targetGatewayId, gatewayConnectionId }, {
    pluginId: "browser", serviceId: "socket", path: "browser", socketToken: gateway.token,
  }).href;
}

function setAttachButtonMode(mode) {
  if (mode !== "attached") viewportPresentation.disconnect();
  const labels = {
    detached: "连接浏览器",
    attaching: "正在连接浏览器",
    attached: "断开浏览器",
  };
  const label = labels[mode] || labels.detached;
  attachToggle.classList.toggle("is-attached", mode === "attached");
  attachToggle.dataset.mode = mode;
  attachToggle.title = label;
  attachToggle.setAttribute("aria-label", label);
  attachToggleLabel.textContent = label;
}

function updateControls() {
  const hasBrowserId = Boolean(browserId);
  const running = currentStatus === "running" && ownerResource?.reconciliation_status === "verified";
  const addressAvailable = (!persistentBrowser || selectedTabAvailable) && !nativeMode && hasBrowserId
    && !deleted
    && !["closed", "failed", "lost", "deleted", "invalid"].includes(currentStatus);
  attachToggle.disabled = !hasBrowserId || deleted;
  copyInstance.disabled = !ownerResource || deleted;
  copyTabButton.disabled = copyCurrentTab.disabled = !attached || !running || !selectedTabAvailable || !livePages.has(currentActivePageId);
  copyCurrentUrl.disabled = copyTabButton.disabled || !committedUrl;
  document.documentElement.dataset.activePageId = copyTabButton.disabled ? "" : currentActivePageId;
  refreshStateButton.disabled = !hasBrowserId || deleted;
  backButton.disabled = forwardButton.disabled = reloadButton.disabled = !attached || !addressAvailable || !running;
  addressInput.disabled = !addressAvailable;
  goButton.disabled = !addressAvailable || !addressInput.value.trim();
  const deviceUnavailable = !viewportPresentation.canControl || !attached || !running;
  document.querySelector(".device-toolbar").hidden = persistentBrowser;
  attachToggle.disabled ||= nativeMode;
  deviceProfileSelect.disabled = deviceUnavailable;
  deviceWidthInput.disabled = deviceUnavailable;
  deviceHeightInput.disabled = deviceUnavailable;
  deviceDprSelect.disabled = deviceUnavailable;
  deviceFitButton.disabled = !hasBrowserId || deleted;
  deviceNetworkSelect.disabled = deviceUnavailable;
  devicePresetName.disabled = !hasBrowserId || !attached || deleted || !running;
  deviceSavePresetButton.disabled = !hasBrowserId || !attached || deleted || !running;
  deviceUaInput.disabled = deviceUnavailable;
  deviceTouchInput.disabled = deviceUnavailable;
  deviceScreenshotButton.disabled = !attached || !running || !selectedTabAvailable;
  for (const button of recordingButtons) button.disabled = !attached || !running || recordingRequestInFlight
    || (button.dataset.recordingAction === "start" && !selectedTabAvailable);
  deviceResetButton.disabled = deviceUnavailable;
  deviceRotateButton.disabled = deviceUnavailable || currentDeviceProfile?.is_mobile !== true;
  elementPickerToggle.disabled = !hasBrowserId || !attached || deleted || !running || !selectedTabAvailable;
  copyBrowserLogsButton.disabled = !hasBrowserId || deleted;
  agentLockToggle.disabled = !hasBrowserId
    || deleted
    || !running
    || (agentAccessLocked && agentLockOwnerId !== participantId);
  newTabButton.disabled = !hasBrowserId || !attached || deleted || !running;
  canvas.classList.toggle("is-disabled", !hasBrowserId || deleted || !running || !selectedTabAvailable);
  deviceSizeApplyButton.disabled = deviceUnavailable;
}

let currentDeviceProfile = null;
let currentDeviceOrientation = "portrait";

function renderDeviceState(snapshot) {
  const profiles = Array.isArray(snapshot.device_profiles) ? snapshot.device_profiles : [];
  const presets = Array.isArray(snapshot.device_presets) ? snapshot.device_presets : [];
  const profileOptionsKey = profiles.map((profile) => `${profile.id}:${profile.label}`).join("|")
    + `::${presets.map((preset) => `${preset.id}:${preset.name}`).join("|")}`;
  if (deviceProfileSelect.dataset.optionsKey !== profileOptionsKey && profiles.length > 0) {
    const profileOptions = profiles.map((profile) => {
      const option = document.createElement("option");
      option.value = profile.id;
      option.textContent = profile.label;
      return option;
    });
    if (presets.length > 0) {
      const presetGroup = document.createElement("optgroup");
      presetGroup.label = "已保存预设";
      for (const preset of presets) {
        const option = document.createElement("option");
        option.value = `preset:${preset.id}`;
        option.textContent = preset.name;
        presetGroup.append(option);
      }
      profileOptions.push(presetGroup);
    }
    deviceProfileSelect.replaceChildren(...profileOptions);
    deviceProfileSelect.dataset.optionsKey = profileOptionsKey;
  }
  const profileId = snapshot.device_profile || snapshot.device_emulation?.profile_id || "desktop";
  const profile = profiles.find((candidate) => candidate.id === profileId) || null;
  currentDeviceProfile = profile;
  if (deviceProfileSelect.querySelector(`option[value="${CSS.escape(profileId)}"]`)) {
    deviceProfileSelect.value = profileId;
  }
  const orientation = snapshot.device_orientation
    || snapshot.device_emulation?.orientation
    || "portrait";
  currentDeviceOrientation = orientation;
  const viewport = snapshot.viewport || snapshot.device_emulation?.viewport || { width: 1280, height: 800 };
  setRemoteViewport(viewport);
  currentDeviceSnapshot = snapshot;
  if (viewport.width === Number(deviceWidthInput.value) && viewport.height === Number(deviceHeightInput.value)) {
    viewportInputsDirty = false;
  }
  if (!viewportInputsDirty) {
    if (document.activeElement !== deviceWidthInput) deviceWidthInput.value = String(viewport.width);
    if (document.activeElement !== deviceHeightInput) deviceHeightInput.value = String(viewport.height);
  }
  if (document.activeElement !== deviceDprSelect) {
    const dprOverride = snapshot.device_scale_factor_override;
    deviceDprSelect.value = dprOverride === null || dprOverride === undefined
      ? "auto"
      : String(dprOverride);
  }
  const networkProfiles = Array.isArray(snapshot.network_profiles) ? snapshot.network_profiles : [];
  const networkOptionsKey = networkProfiles.map((network) => `${network.id}:${network.label}`).join("|");
  if (deviceNetworkSelect.dataset.optionsKey !== networkOptionsKey) {
    deviceNetworkSelect.replaceChildren(...networkProfiles.map((network) => {
      const option = document.createElement("option");
      option.value = network.id;
      option.textContent = network.label;
      return option;
    }));
    deviceNetworkSelect.dataset.optionsKey = networkOptionsKey;
  }
  deviceNetworkSelect.value = snapshot.network_profile_id
    || snapshot.device_emulation?.network_profile_id
    || "none";
  if (document.activeElement !== deviceUaInput) {
    deviceUaInput.value = snapshot.user_agent_override
      || snapshot.device_emulation?.user_agent_override
      || "";
  }
  deviceTouchInput.checked = snapshot.touch_simulation_override
    ?? snapshot.device_emulation?.touch_simulation
    ?? false;
  const touch = snapshot.touch_simulation_enabled
    ?? snapshot.device_emulation?.touch_simulation
    ?? false;
  deviceRotateButton.title = orientation === "landscape" ? "切换为纵向" : "切换为横向";
  deviceRotateButton.setAttribute("aria-label", deviceRotateButton.title);
  debugPageLabel.textContent = `${snapshot.title || "无标题"} · ${shortUrlLabel(snapshot.url || "about:blank")}`;
}

function activeDebugPanel() {
  return debugTabs.find((tab) => tab.classList.contains("is-active"))?.dataset.debugTab || "elements";
}

function setDebugPanel(panel) {
  for (const tab of debugTabs) {
    const active = tab.dataset.debugTab === panel;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", String(active));
  }
  for (const content of debugContents) {
    content.classList.toggle("is-active", content.dataset.debugContent === panel);
  }
}

function renderDebugConsole(messages) {
  debugConsoleList.replaceChildren();
  if (!messages?.length) {
    debugConsoleList.innerHTML = '<span class="debug-empty">暂无控制台消息</span>';
    return;
  }
  for (const message of messages) {
    const row = document.createElement("div");
    row.className = `debug-console-row ${message.level === "error" ? "error" : message.level === "warning" ? "warn" : ""}`;
    const level = document.createElement("span");
    level.className = "debug-console-level";
    level.textContent = message.level || "log";
    const text = document.createElement("span");
    text.textContent = message.text || "";
    row.append(level, text);
    debugConsoleList.append(row);
  }
}

function renderDebugNetwork(requests) {
  debugNetworkList.replaceChildren();
  if (!requests?.length) {
    debugNetworkList.innerHTML = '<span class="debug-empty">暂无网络请求</span>';
    return;
  }
  for (const request of requests) {
    const row = document.createElement("div");
    row.className = "debug-network-row";
    const url = document.createElement("span");
    url.textContent = `${request.method || "GET"} ${request.url || ""}`;
    url.title = request.url || "";
    const status = document.createElement("span");
    status.className = request.failed ? "failed" : request.status ? "ok" : "";
    status.textContent = request.failed ? "失败" : String(request.status || "等待");
    const type = document.createElement("span");
    type.textContent = request.resource_type || "other";
    row.append(url, status, type);
    debugNetworkList.append(row);
  }
}

function renderDebugSources(sources) {
  debugSourcesList.replaceChildren();
  if (!sources?.length) {
    debugSourcesList.innerHTML = '<span class="debug-empty">暂无源代码资源</span>';
    return;
  }
  for (const source of sources) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "debug-source-row";
    row.title = source.url || "";
    const type = document.createElement("span");
    type.className = "debug-source-type";
    type.textContent = source.type || "resource";
    const url = document.createElement("span");
    url.textContent = source.url || "about:blank";
    row.append(type, url);
    debugSourcesList.append(row);
  }
}

function renderDebugSnapshot(snapshot) {
  debugSnapshotData = snapshot;
  renderDebugElementTree(debugElementsTree, snapshot?.elements);
  renderDebugConsole(snapshot?.console || []);
  renderDebugSources(snapshot?.sources || []);
  renderDebugNetwork(snapshot?.network || []);
  const consoleCount = snapshot?.console?.length || 0;
  const networkCount = snapshot?.network?.length || 0;
  debugDrawerSummary.textContent = `${consoleCount} 条控制台消息 · ${networkCount} 条网络请求`;
  if (snapshot?.title || snapshot?.url) {
    debugPageLabel.textContent = `${snapshot.title || "无标题"} · ${shortUrlLabel(snapshot.url || "about:blank")}`;
  }
}

function setAgentAccessLocked(locked, ownerId = null, expiresAt = null) {
  window.clearTimeout(agentLockExpiryTimer);
  const remaining = expiresAt ? Date.parse(expiresAt) - Date.now() : null;
  agentAccessLocked = locked === true && (remaining === null || remaining > 0);
  const ownedByCurrentUser = agentAccessLocked && ownerId === participantId;
  agentLockOwnerId = agentAccessLocked ? ownerId : null;
  const label = agentAccessLocked
    ? ownedByCurrentUser ? "允许 AI 操作" : "另一位用户已锁定 AI"
    : "锁定 AI 操作";
  agentLockToggle.classList.toggle("is-locked", agentAccessLocked);
  agentLockToggle.setAttribute("aria-pressed", String(agentAccessLocked));
  agentLockToggle.setAttribute("aria-label", label);
  agentLockToggle.title = agentAccessLocked
    ? ownedByCurrentUser
      ? "你已锁定 AI 操作；点击允许 AI 操作"
      : "另一位用户已锁定 AI 操作"
    : "当前用户和 AI 均可操作；点击锁定 AI";
  agentLockToggleLabel.textContent = label;
  if (agentAccessLocked && remaining !== null) {
    // 只按 owner 通知的截止时间更新展示；任何新操作仍由 owner 核验。
    agentLockExpiryTimer = window.setTimeout(() => {
      setAgentAccessLocked(false);
      updateControls();
    }, remaining);
  }
}

function clearElementHighlight() {
  elementHighlight.hidden = true;
  elementHighlightLabel.textContent = "";
}

function clearSelectedElement() {
  selectedElement = null;
  pendingElementSelection = null;
  elementSelection.hidden = true;
  elementSelection.open = false;
  clearElementHighlight();
}

function setPickingElement(active) {
  pickingElement = active;
  elementPickerToggle.classList.toggle("is-active", active);
  elementPickerToggle.setAttribute("aria-pressed", String(active));
  elementPickerToggle.title = active ? "退出元素选择 (Esc)" : "选择页面元素";
  canvas.classList.toggle("is-picking", active);
  if (!active) pendingElementSelection = null;
  if (active || !selectedElement) clearSelectedElement();
}

function drawElementHighlight(element) {
  if ((!pickingElement && !selectedElement) || !element?.bounds) {
    if (!selectedElement) clearElementHighlight();
    return;
  }
  const { x, y, width, height } = element.bounds;
  elementHighlight.style.left = `${x / remoteViewport.width * 100}%`;
  elementHighlight.style.top = `${y / remoteViewport.height * 100}%`;
  elementHighlight.style.width = `${width / remoteViewport.width * 100}%`;
  elementHighlight.style.height = `${height / remoteViewport.height * 100}%`;
  elementHighlightLabel.textContent = `${element.tag}${element.text ? ` · ${element.text}` : ""}`;
  elementHighlight.hidden = false;
}

function announceSelectedElement(element) {
  if (!pickingElement) return;
  if (!element) {
    setStatus("该位置没有可选择的页面元素", true);
    return;
  }
  selectedElement = element;
  setPickingElement(false);
  drawElementHighlight(element);
  elementSelectionLabel.textContent = elementHighlightLabel.textContent;
  elementSelection.hidden = false;
}

async function copySelectedElement(details) {
  if (!selectedElement) return;
  try {
    await collaborationUi.copyText(details
      ? formatBrowserElementClipboard([selectedElement])
      : formatBrowserElementBasicClipboard(selectedElement));
    elementSelection.open = false;
    elementSelectionLabel.focus({ preventScroll: true });
    setStatus("已复制选中元素");
  } catch (error) {
    setStatus(`复制失败：${error instanceof Error ? error.message : String(error)}`, true);
  }
}

function clearCanvas() {
  displayedFrame = null;
  context.fillStyle = "#11161d";
  context.fillRect(0, 0, canvas.width, canvas.height);
}

function describeSnapshot(snapshot) {
  if (snapshot.navigation_error?.message) {
    return snapshot.navigation_error.message;
  }
  const operation = snapshot.active_operation;
  const operationLabel = operation?.actor?.startsWith("agent")
    ? ` · AI 正在执行 ${operation.action}`
    : operation?.actor?.startsWith("user:") && operation.actor !== `user:${participantId}`
      ? ` · 另一位用户正在执行 ${operation.action}`
      : "";
  return operationLabel || (snapshot.status !== "running" ? statusLabel(snapshot.status) : "");
}

function overlayLabelForSnapshot(snapshot) {
  if (currentBlockingMessage) return currentBlockingMessage;
  if (attached && snapshot.status === "running" && waitingForFramePageId) {
    return "正在加载浏览器画面…";
  }
  if (attached && snapshot.status === "running") {
    return "";
  }
  if (snapshot.status === "running") {
    if (socket?.readyState === WebSocket.CONNECTING) {
      return "正在连接浏览器…";
    }
    return "已断开连接，浏览器页面仍在后台运行";
  }
  return statusLabel(snapshot.status);
}

function applyState(snapshot) {
  persistentBrowser = snapshot.persistent === true;
  runtimeGeneration = snapshot.runtime_generation ?? null;
  selectedTabAvailable = !persistentBrowser || snapshot.selected_tab_available === true;
  if (attached && persistentBrowser && selectedTabAvailable) {
    retainedTab = { tabId: snapshot.active_page_id, runtimeGeneration };
  }
  currentStatus = snapshot.status;
  currentBlockingMessage = (attached && !selectedTabAvailable ? "当前标签已失效或未选择，请从标签列表打开现有网页" : "")
    || snapshot.navigation_error?.message
    || (snapshot.preview_reopen && !snapshot.preview_file ? `请重新打开 HTML：${snapshot.preview_reopen}` : "");
  const nextActivePageId = persistentBrowser ? snapshot.active_page_id : snapshot.active_page_id || snapshot.page_id || null;
  const pageChanged = currentActivePageId !== null
    && (nextActivePageId !== currentActivePageId
      || (currentDocumentRevision !== null && snapshot.document_revision !== currentDocumentRevision));
  if (pageChanged || nextActivePageId !== currentActivePageId) {
    const hadActivePage = currentActivePageId !== null;
    currentActivePageId = nextActivePageId;
    clearSelectedElement();
    setPickingElement(false);
    capturePending = false;
    if (hadActivePage && pageChanged) {
      addBrowserToolLog("info", "页面已变化，工具已就绪");
    }
    waitingForFramePageId = nextActivePageId;
    pendingFrame = null;
    frameDecodeSequence += 1;
    clearCanvas();
  }
  currentDocumentRevision = snapshot.document_revision ?? null;
  currentPreviewFile = snapshot.preview_file || null;
  setAgentAccessLocked(snapshot.agent_access_locked, snapshot.agent_lock_owner_id, snapshot.agent_lock_expires_at);
  livePages = new Set((snapshot.pages ?? []).map(page => page.page_id));
  committedUrl = null;
  if (!currentPreviewFile && !snapshot.preview_reopen && URL.canParse(snapshot.url)) {
    const url = new URL(snapshot.url);
    if (["https:", "http:"].includes(url.protocol) && !url.username && !url.password) committedUrl = snapshot.url;
  }
  renderBrowserTabs(snapshot);
  renderDownloads(snapshot);
  if (attached) renderRecording(snapshot.recording ?? null);
  if (document.activeElement !== addressInput) {
    addressInput.value = currentPreviewFile || (snapshot.preview_reopen ? "" : snapshot.url || "");
    addressInput.placeholder = snapshot.preview_reopen ? "请重新打开工作区 HTML 文件" : "";
  }
  overlay.hidden = attached
    && snapshot.status === "running"
    && !waitingForFramePageId
    && !currentBlockingMessage;
  overlay.textContent = overlayLabelForSnapshot(snapshot);
  setStatus(
    describeSnapshot(snapshot),
    ["failed", "lost"].includes(snapshot.status) || Boolean(snapshot.navigation_error),
  );
  if (snapshot.recording?.phase === "failed") setStatus(`录制失败：${snapshot.recording.message}`, true);
  else if (snapshot.preview_reopen && !snapshot.preview_file) setStatus(`请重新打开 HTML：${snapshot.preview_reopen}`);
  renderDeviceState(snapshot);
  if (attached && !persistentBrowser) viewportPresentation.sync(snapshot);
  browserModalUi.sync(snapshot);
  updateControls();
}

function renderDownloads(snapshot) {
  const downloads = snapshot.downloads || [];
  downloadShelf.hidden = downloads.length === 0 && !snapshot.download_error;
  downloadSummary.textContent = snapshot.download_error
    ? `下载失败 · ${snapshot.download_error}`
    : `下载 · ${downloads.length}`;
  downloadList.replaceChildren();
  for (const download of downloads) {
    const row = document.createElement("div");
    row.className = "download-item";
    const name = document.createElement("span");
    name.className = "download-item-name";
    name.textContent = download.filename;
    name.title = download.filename;
    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "保存到设备";
    save.addEventListener("click", () => {
      void saveDownloadToDevice(download).catch((error) => {
        setStatus(error instanceof Error ? error.message : String(error), true);
      });
    });
    row.append(name, save);
    downloadList.append(row);
  }
}

async function saveDownloadToDevice(download) {
  const response = await gateway.request(
    attachServiceUrl(browserDownloadService, { workspaceId, targetGatewayId, gatewayConnectionId }, {
      pluginId: "browser", serviceId: "http",
      path: `api/browsers/${encodeURIComponent(browserId)}/downloads/${encodeURIComponent(download.download_id)}`,
    }),
  );
  if (!response.ok) {
    throw new Error(`读取下载文件失败: ${response.status}`);
  }
  const blobUrl = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = blobUrl;
  link.download = download.filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(blobUrl), 30_000);
}

let menuPageId = null;
let menuUrl = null;
browserTools.addEventListener("toggle", () => {
  menuPageId = browserTools.open ? currentActivePageId : null;
  menuUrl = browserTools.open ? committedUrl : null;
});

async function copyBrowserTarget(target, pageId = currentActivePageId) {
  try {
    if (copyInstance.disabled || target !== "browser" && (!attached || !livePages.has(pageId))) throw new Error("该浏览器或标签页已失效");
    if (target === "url" && (pageId !== currentActivePageId || menuUrl !== committedUrl)) throw new Error("网页地址已变化，请重新打开菜单");
    const text = target === "url" ? menuUrl : runtimeResourceUri(resourceOwner, "browser", browserId, target === "tab" ? pageId : undefined);
    if (!text) throw new Error("当前页面没有可复制的网页地址");
    await collaborationUi.copyText(text);
    if (browserTools.open) {
      browserTools.open = false;
      browserToolsSummary.focus();
    }
  } catch (error) {
    setStatus(error instanceof Error ? error.message : String(error), true);
  }
}

copyTabButton.addEventListener("click", () => void copyBrowserTarget("tab"));
copyCurrentTab.addEventListener("click", () => void copyBrowserTarget("tab", menuPageId));
copyInstance.addEventListener("click", () => void copyBrowserTarget("browser"));
copyCurrentUrl.addEventListener("click", () => void copyBrowserTarget("url", menuPageId));

function renderBrowserTabs(snapshot) {
  browserTabList.replaceChildren();
  for (const page of snapshot.pages || []) {
    const tab = document.createElement("div");
    tab.className = `browser-tab${page.active ? " is-active" : ""}`;
    tab.title = page.url || "about:blank";
    tab.addEventListener("contextmenu", event => {
      event.preventDefault();
      void copyBrowserTarget("tab", page.page_id);
    });

    const activate = document.createElement("button");
    activate.type = "button";
    activate.className = "browser-tab-label";
    activate.textContent = page.title || "新标签页";
    activate.disabled = page.active;
    activate.addEventListener("click", () => {
      browserPages.open = false;
      command("activatePage", { pageId: page.page_id });
    });

    const close = document.createElement("button");
    close.type = "button";
    close.className = "browser-tab-close";
    close.disabled = !persistentBrowser && livePages.size <= 1;
    close.title = close.disabled ? "请使用实例菜单停止最后一页" : "关闭标签页";
    close.setAttribute("aria-label", `关闭 ${page.title || "标签页"}`);
    close.innerHTML = '<span class="codicon codicon-close" aria-hidden="true"></span>';
    close.addEventListener("click", () => {
      command("closePage", { pageId: page.page_id });
    });

    tab.append(activate, close);
    browserTabList.append(tab);
  }
}

function markDeleted(message = "浏览器页面已删除或不存在", snapshot = null) {
  deleted = true;
  attached = false;
  pendingNavigationUrl = null;
  currentStatus = "deleted";
  setAgentAccessLocked(false);
  socket?.close();
  socket = null;
  cancelReconnect();
  setAttachButtonMode("detached");
  overlay.hidden = false;
  overlay.textContent = "已删除";
  setStatus(message);
  if (snapshot) {
    addressInput.value = snapshot.url || "";
  }
  updateControls();
}

function send(message) {
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    throw new Error("WebSocket 尚未连接");
  }
  socket.send(encodeBrowserClientMessage(message));
}

function sendIfAttached(message) {
  if (!attached || !browserId) {
    return;
  }
  const needsAck = message.type !== "inspectElement"
    && !(message.type === "pointer" && message.action === "move");
  const clientOperationId = needsAck ? `${participantId}:${++clientOperationSequence}` : undefined;
  const tab = persistentBrowser ? {
    targetTabId: message.pageId ?? currentActivePageId,
    runtimeGeneration: message.pageId ? runtimeGeneration : retainedTab?.runtimeGeneration,
  } : {};
  send({ browserId, ...tab, ...message, ...(clientOperationId ? { clientOperationId } : {}) });
  return clientOperationId;
}

function acknowledgeFrame(message, { decodeMs = 0, drawMs = 0, displayed = false } = {}) {
  if (!socket || socket.readyState !== WebSocket.OPEN || !browserId) {
    return;
  }
  if (!Number.isInteger(message.frameId) || message.frameId <= 0) {
    return;
  }
  send({
    type: "frameAck",
    browserId,
    frameId: message.frameId,
    displayed,
    decodeMs: Number(Math.max(0, decodeMs).toFixed(2)),
    drawMs: Number(Math.max(0, drawMs).toFixed(2)),
  });
}

async function ownerRequest(suffix = "", body = undefined, signal = undefined) {
  const timeout = AbortSignal.timeout(15000);
  signal = signal ? AbortSignal.any([signal, timeout]) : timeout;
  const response = await gateway.request(`${ownerApiBase}/api/v1/resources/${encodeURIComponent(browserId)}${suffix}`, {
    method: body === undefined ? "GET" : "POST", cache: "no-store", signal,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  }).catch(error => { throw Object.assign(error, { retryable: !signal.aborted || timeout.aborted }); });
  const payload = await response.json();
  if (!response.ok) throw Object.assign(new Error(`Browser owner 请求失败 ${response.status}: ${JSON.stringify(payload.detail ?? payload.error ?? payload)}`),
    { retryable: response.status >= 500 || response.status === 409 || response.status === 429 });
  if (!payload.data) throw new Error("Browser owner 响应缺少完整 data");
  if (suffix === "/transport-grant") {
    confirmRun(payload.data);
    const { service, download_service: download } = payload.data;
    if (!service || !download || download.service_id !== "http"
        || ["gateway_id", "workspace_id", "package_id", "plugin_id", "package_version", "instance_id"]
          .some(key => service[key] !== download[key])) {
      throw new Error("Browser 附加回执不兼容：缺少同一实例的 HTTP 下载服务");
    }
  }
  return payload.data;
}

function acceptOwnerResource(resource) {
  if (resource.resource_id !== browserId || resource.kind !== "browser"
    || (!resource.source_thread && resource.retention_scope !== "workspace")
    || !Number.isInteger(resource.owner_revision)) {
    throw new Error("Browser owner 完整投影格式错误");
  }
  ownerResource = resource;
  persistentBrowser = resource.metadata?.persistent === true;
  nativeToggle.hidden = !persistentBrowser;
  browserHostActions.viewActivity.hidden = !persistentBrowser || !canViewActivity;
  const snapshot = { ...resource.metadata, ...resource, browser_id: resource.resource_id };
  if (resource.status === "deleted") markDeleted("浏览器页面已删除", snapshot);
  // 连接期间画面、文档代次和录制仅消费专用传输；HTTP 读只更新权限版本。
  else if (!attached || snapshot.status !== "running") applyState(snapshot);
  return snapshot;
}


async function refreshAfterFailure(error) {
  let message = error instanceof Error ? error.message : String(error);
  try { await loadSnapshot(); }
  catch (refreshError) { message += `；刷新失败: ${refreshError.message}`; }
  setStatus(message, true);
}

async function loadSnapshot() {
  if (!browserId) throw new Error("URL 缺少 browserId 参数");
  return acceptOwnerResource(await ownerRequest());
}

async function syncBrowserState() {
  if (!browserId || deleted || !visible) {
    return;
  }
  const snapshot = await loadSnapshot();
  if (!snapshot) {
    return;
  }
  if ((snapshot.status !== "running" || snapshot.reconciliation_status !== "verified") && attached) {
    attached = false;
    socket?.close();
    socket = null;
    setAttachButtonMode("detached");
  }
}

function cancelReconnect() {
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

function scheduleReconnect(reason) {
  if (nativeMode || !visible || manualDetach || deleted || currentStatus !== "running" || reconnectTimer !== null) {
    return;
  }
  if (reconnectAttempt >= 6) {
    manualDetach = true;
    setAttachButtonMode("detached");
    overlay.hidden = false;
    overlay.textContent = reason + "；自动重连已停止，请手动重试";
    setStatus(overlay.textContent, true);
    return;
  }
  const delay = Math.min(500 * (2 ** reconnectAttempt), 5000);
  reconnectAttempt += 1;
  overlay.hidden = false;
  overlay.textContent = `连接中断，正在重连…`;
  setAttachButtonMode("attaching");
  setStatus(`${reason}；${delay}ms 后自动重连`, true);
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null;
    attach();
  }, delay);
}

function detach(explicit = true) {
  capturePending = false;
  frameDecodeSequence += 1;
  pendingFrame = null;
  clearCanvas();
  if (explicit) manualDetach = true;
  attachRequest?.abort();
  attachRequest = null;
  cancelReconnect();
  clearSelectedElement();
  setPickingElement(false);
  if (socket && socket.readyState === WebSocket.OPEN && browserId) {
    send({ type: "detach", browserId });
  }
  socket?.close();
  socket = null;
  attached = false;
  setAttachButtonMode("detached");
  overlay.hidden = false;
  overlay.textContent = "已断开";
  setStatus("已断开连接，浏览器页面仍在后台运行");
  updateControls();
}

function drawFrame(message) {
  if (!visible || message.pageId !== currentActivePageId || message.documentRevision !== currentDocumentRevision) {
    acknowledgeFrame(message);
    return;
  }
  pendingFrame = message;
  if (renderingFrame) {
    return;
  }
  renderingFrame = true;
  void renderLatestFrame();
}

async function renderLatestFrame() {
  try {
    while (pendingFrame) {
      const message = pendingFrame;
      pendingFrame = null;
      const decodeSequence = ++frameDecodeSequence;
      const decodeStartedAtPerformanceMs = performance.now();
      let bitmap;
      try {
        bitmap = await createImageBitmap(message.jpeg);
      } catch (error) {
        acknowledgeFrame(message, { decodeMs: performance.now() - decodeStartedAtPerformanceMs });
        throw error;
      }
      const decodeMs = performance.now() - decodeStartedAtPerformanceMs;
      if (pendingFrame
        || decodeSequence !== frameDecodeSequence
        || message.pageId !== currentActivePageId || message.documentRevision !== currentDocumentRevision) {
        bitmap.close();
        acknowledgeFrame(message, { decodeMs });
        continue;
      }
      // 设备与文档身份吻合即可显示静态帧；亮度或后续重绘不是就绪信号。
      if (!persistentBrowser && remoteViewportInitialized && (message.width !== remoteViewport.width
        || message.height !== remoteViewport.height)) {
        bitmap.close();
        acknowledgeFrame(message, { decodeMs });
        continue;
      }
      if (persistentBrowser || !remoteViewportInitialized) {
        setRemoteViewport({ width: message.width, height: message.height });
      }
      if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
      if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
      viewportPresentation.showFrame(bitmap.width, bitmap.height);
      layoutScreen();
      const drawStartedAtPerformanceMs = performance.now();
      context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const drawMs = performance.now() - drawStartedAtPerformanceMs;
      bitmap.close();
      waitingForFramePageId = null;
      if (attached && currentStatus === "running" && !currentBlockingMessage) {
        overlay.hidden = true;
        displayedFrame = { frameId: message.frameId, pageId: message.pageId };
      }
      acknowledgeFrame(message, { decodeMs, drawMs, displayed: displayedFrame?.frameId === message.frameId });
    }
  } catch (error) {
    setStatus(`浏览器画面解码失败: ${error}`, true);
  } finally {
    renderingFrame = false;
    if (pendingFrame) {
      drawFrame(pendingFrame);
    }
  }
}

async function attach() {
  if (nativeMode) return;
  if (!browserId) {
    setStatus("URL 缺少 browserId 参数", true);
    return;
  }
  if (attached) {
    return;
  }
  if (manualDetach) reconnectAttempt = 0;
  manualDetach = false;
  cancelReconnect();
  if (!visible) return;
  if (socket && socket.readyState !== WebSocket.CLOSED) {
    setStatus("正在连接浏览器...");
    return;
  }
  if (attachRequest) return;
  const controller = new AbortController();
  attachRequest = controller;
  let grant, url;
  try {
    const resource = await ownerRequest("", undefined, controller.signal);
    if (attachRequest !== controller) return;
    acceptOwnerResource(resource);
    if (resource.status !== "running" || resource.reconciliation_status !== "verified") {
      setAttachButtonMode("detached");
      return;
    }
    grant = await ownerRequest("/transport-grant", {
      expected_revision: resource.owner_revision,
    }, controller.signal);
    if (attachRequest !== controller) return;
    url = new URL(backendWsUrl(grant.service));
    browserDownloadService = grant.download_service;
    acceptOwnerResource(grant.resource);
  } catch (error) {
    if (controller.signal.aborted) return;
    setStatus(error instanceof Error ? error.message : String(error), true);
    setAttachButtonMode("detached");
    overlay.hidden = false;
    const failure = document.createElement("span");
    failure.className = "screen-failure";
    failure.textContent = "无法连接浏览器；请从浏览器操作菜单重试";
    overlay.replaceChildren(failure);
    if (error.retryable) scheduleReconnect(error.message);
    return;
  } finally {
    if (attachRequest === controller) attachRequest = null;
  }
  if (manualDetach || !visible || nativeMode) return;
  if (persistentBrowser && retainedTab) {
    url.searchParams.set("tab_id", retainedTab.tabId);
    url.searchParams.set("runtime_generation", retainedTab.runtimeGeneration);
  }
  const currentSocket = new WebSocket(url);
  socket = currentSocket;
  socket.binaryType = "arraybuffer";
  setAttachButtonMode("attaching");
  setStatus("正在连接浏览器...");

  currentSocket.addEventListener("open", () => {
    if (socket !== currentSocket) return;
    send({ type: "attach", browserId, participantId, grantToken: grant.grant_token });
  });

  currentSocket.addEventListener("message", (event) => {
    if (socket !== currentSocket) return;
    if (event.data instanceof ArrayBuffer) {
      let frame;
      try {
        frame = decodeBrowserBinaryFrame(new Uint8Array(event.data));
      } catch (error) {
        setStatus(error instanceof Error ? error.message : String(error), true);
        return;
      }
      viewportPresentation.receiveBytes(event.data.byteLength);
      drawFrame({ ...frame, jpeg: new Blob([frame.jpeg], { type: "image/jpeg" }) });
      return;
    }
    const message = JSON.parse(event.data);
    if (message.type === "attached") {
      reconnectAttempt = 0;
      attached = true;
      setAttachButtonMode("attached");
      applyState(message.state);
      if (requestedPageId) {
        const pageId = requestedPageId;
        requestedPageId = null;
        if (!livePages.has(pageId)) setStatus("目标标签页已失效，请重新选择", true);
        else if (pageId !== currentActivePageId) command("activatePage", { pageId });
      }
      // 连接完成前用户可能已经转去搜索、菜单或另一编辑器，迟到回执不能抢焦点。
      const focusOnAttach = document.hasFocus() && document.activeElement === document.body;
      if (pendingNavigationUrl) {
        const targetUrl = pendingNavigationUrl;
        pendingNavigationUrl = null;
        addressInput.value = targetUrl;
        command("goto", { url: targetUrl });
        setStatus(`正在打开 ${shortUrlLabel(targetUrl)}`);
        if (focusOnAttach) addressInput.focus({ preventScroll: true });
      } else if (focusOnAttach && message.state.url === "about:blank") {
        addressInput.focus({ preventScroll: true });
        addressInput.select();
      } else if (focusOnAttach) {
        keyboardTarget.focus({ preventScroll: true });
      }
      return;
    }
    if (message.type === "detached") {
      attached = false;
      setAttachButtonMode("detached");
      applyState(message.state);
      socket?.close();
      return;
    }
    if (message.type === "frame") {
      drawFrame(message);
      return;
    }
    if (message.type === "state") {
      applyState(message.state);
      return;
    }
    if (message.type === "commandResult") {
      // 命令回执可能晚于新文档的状态和画面，不能用回执快照清除当前画面。
      if (!debugPanel.hidden) {
        window.setTimeout(requestDebugSnapshot, 120);
      }
      setStatus(message.state.find_found === false ? "未找到匹配文字" : "浏览器命令已完成");
      return;
    }
    if (message.type === "debugSnapshot") {
      renderDebugSnapshot(message.data);
      setStatus("调试面板已刷新");
      return;
    }
    if (message.type === "screenshotResult") {
      capturePending = false;
      savedCapture = message.capture;
      savedCaptureButton.hidden = false;
      savedCaptureButton.textContent = "下载已保存的截图";
      setStatus("截图已保存到目标工作区");
      return;
    }
    if (message.type === "elementHovered") {
      if (pickingElement) drawElementHighlight(message.element);
      return;
    }
    if (message.type === "elementSelected") {
      if (pendingElementSelection !== null && pendingElementSelection === message.clientOperationId) announceSelectedElement(message.element);
      return;
    }
    if (message.type === "operationAck") {
      viewportPresentation.complete(message.clientOperationId);
      document.documentElement.dataset.browserOperationRevision = String(
        message.operation?.operation_revision || "",
      );
      return;
    }
    if (message.type === "clipboardText") {
      void collaborationUi.copyText(message.text).catch((error) => {
        setStatus(error instanceof Error ? error.message : String(error), true);
      });
      return;
    }
    if (message.type === "participantPointer") {
      collaborationUi.showParticipantPointer(message.pointer);
      return;
    }
    if (message.type === "error") {
      if (message.requestType === "captureScreenshot") capturePending = false;
      if (message.requestType === "selectElement") pendingElementSelection = null;
      setStatus(message.message, true);
      if (message.requestType === "viewportPresentation") {
        viewportPresentation.complete(message.clientOperationId, true);
        return;
      }
      void syncBrowserState().catch((error) => {
        setStatus(error instanceof Error ? error.message : String(error), true);
      });
      return;
    }
    throw new Error(`未知服务端消息类型: ${message.type}`);
  });

  currentSocket.addEventListener("close", event => {
    if (socket !== currentSocket) return;
    socket = null;
    attached = false;
    frameDecodeSequence += 1;
    pendingFrame = null;
    clearCanvas();
    waitingForFramePageId = currentActivePageId;
    setAttachButtonMode("detached");
    if ([1008, 4009].includes(event.code)) {
      manualDetach = true;
      overlay.hidden = false;
      overlay.textContent = event.reason || "浏览器授权或运行已失效，请重新核实";
      setStatus(overlay.textContent, true);
    } else if (!deleted && currentStatus === "running") {
      overlay.hidden = false;
      overlay.textContent = "已断开连接，浏览器页面仍在后台运行";
      setStatus("已断开连接，浏览器页面仍在后台运行");
      scheduleReconnect("浏览器连接已断开");
    }
    updateControls();
  });

  currentSocket.addEventListener("error", () => {
    if (socket !== currentSocket) return;
    setStatus("WebSocket 连接失败", true);
  });
}

function command(name, extra = {}) {
  sendIfAttached({ type: "command", name, ...extra });
}

function changeDeviceProfile(profileId, orientation) {
  viewportInputsDirty = false;
  if (profileId.startsWith("preset:")) {
    const presetId = profileId.slice("preset:".length);
    const preset = (currentDeviceSnapshot?.device_presets || []).find((item) => item.id === presetId);
    if (!preset) {
      setStatus("设备预设不存在，已重新读取状态", true);
      void syncBrowserState();
      return;
    }
    changeDeviceSettings({
      profileId: preset.profile_id,
      orientation: preset.orientation,
      width: preset.viewport.width,
      height: preset.viewport.height,
      deviceScaleFactor: preset.device_scale_factor,
      userAgent: preset.user_agent,
      touchSimulation: preset.touch_simulation,
      networkProfileId: preset.network_profile_id,
    });
    return;
  }
  sendIfAttached({
    type: "deviceProfile",
    profileId,
    orientation,
  });
  setStatus("正在切换浏览器设备模拟…");
}

function changeDeviceSettings(settings) {
  if (settings.width === undefined && settings.height === undefined) viewportInputsDirty = false;
  sendIfAttached({ type: "deviceSettings", settings });
  setStatus("正在应用设备模拟设置…");
}

function requestDebugSnapshot() {
  if (!attached) {
    setStatus("请先连接浏览器，再读取调试面板", true);
    return;
  }
  sendIfAttached({ type: "debugSnapshot", panel: "all" });
  setStatus("正在刷新 Elements、Console、Network…");
}

function captureScreenshot() {
  if (capturePending) return;
  if (!attached || !displayedFrame || !overlay.hidden) {
    setStatus("没有可截图的当前画面", true);
    return;
  }
  capturePending = true;
  sendIfAttached({ type: "captureScreenshot", ...displayedFrame });
}

async function downloadSavedCapture(capture) {
  const binding = new URL("/api/gateway/files/download-binding", window.location.origin);
  binding.searchParams.set("uri", capture.uri);
  const response = await gateway.request(binding);
  const payload = await response.json();
  if (!response.ok || typeof payload.data?.url !== "string") throw new Error("无法下载已保存的浏览器画面");
  const link = document.createElement("a");
  link.href = payload.data.url;
  link.download = "";
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
  }
}

function renderRecording(snapshot) {
  recording = snapshot;
  const phase = snapshot?.phase;
  const stateLabels = { starting: "正在启动录制", recording: "正在录制", paused: "录制已暂停", finishing: "正在保存录制" };
  const activeLabel = stateLabels[phase];
  recordingControl.hidden = !activeLabel;
  recordingControl.dataset.phase = phase ?? "idle";
  if (!activeLabel) recordingControl.open = false;
  recordingControl.querySelector("summary").setAttribute("aria-label", activeLabel ?? "管理录制");
  const icon = recordingControl.querySelector(".codicon");
  icon.classList.toggle("codicon-record", phase !== "paused");
  icon.classList.toggle("codicon-debug-pause", phase === "paused");
  recordingStatus.textContent = activeLabel ?? "";
  for (const button of recordingButtons) {
    const action = button.dataset.recordingAction;
    button.hidden = action === "start" ? Boolean(activeLabel)
      : action === "stop" ? phase !== "paused" && phase !== "recording"
      : action === "pause" ? phase !== "recording" : phase !== "paused";
  }
  savedRecordingButton.hidden = !snapshot?.capture;
}

function browserTabTarget() {
  return persistentBrowser ? { tab_id: currentActivePageId, runtime_generation: retainedTab?.runtimeGeneration } : {};
}

async function requestRecording(button) {
  if (!attached || !ownerResource || recordingRequestInFlight) return;
  recordingRequestInFlight = true;
  updateControls();
  try {
    const result = await ownerRequest("/browser-operation", {
      expected_revision: ownerResource.owner_revision,
      action: "recording", payload: {
        command: button.dataset.recordingAction,
        ...browserTabTarget(),
      },
    });
    if (button.dataset.recordingAction === "start") browserTools.open = false;
    if (result.recording?.phase === "saved") setStatus("录制已保存到目标工作区");
  } catch (error) {
    await refreshAfterFailure(error);
  } finally {
    recordingRequestInFlight = false;
    updateControls();
  }
}

function navigate(targetUrl) {
  if (currentPreviewFile && targetUrl === currentPreviewFile) {
    command("reload");
    return;
  }
  addressInput.value = targetUrl;
  if (attached) {
    command("goto", { url: targetUrl });
    return;
  }
  pendingNavigationUrl = targetUrl;
  setStatus("浏览器正在连接，将在连接后打开该地址");
  if (currentStatus === "running") {
    attach();
  }
  updateControls();
}

browserModalUi = createBrowserModalUi({
  modal: browserModal,
  form: browserModalForm,
  title: browserModalTitle,
  message: browserModalMessage,
  prompt: browserModalPrompt,
  files: browserModalFiles,
  cancelButton: browserModalCancel,
  acceptButton: browserModalAccept,
  isAttached: () => attached,
  sendIfAttached,
  setStatus,
});

collaborationUi = createBrowserCollaborationUi({
  canvas,
  keyboardTarget,
  cursorLayer: participantCursors,
  contextMenu: browserContextMenu,
  command,
  sendIfAttached,
  setStatus,
  getRemoteViewport: () => remoteViewport,
});
addBrowserToolLog("info", "工具已就绪");

handleBrowserShortcut = createBrowserShortcuts({
  addressInput,
  findBar,
  findInput,
  findPrevious,
  findClose,
  activePageId: () => currentActivePageId,
  captureScreenshot,
  command,
});

bindBrowserToolbarEvents({
  attachToggle,
  refreshStateButton,
  backButton,
  forwardButton,
  reloadButton,
  addressInput,
  urlForm,
  isAttached: () => attached,
  attach,
  detach,
  loadSnapshot,
  command,
  navigate,
  updateControls,
  setStatus,
});

deviceProfileSelect.addEventListener("change", () => {
  const selectedPreset = deviceProfileSelect.value.startsWith("preset:");
  changeDeviceProfile(
    deviceProfileSelect.value,
    selectedPreset ? currentDeviceOrientation : "portrait",
  );
});

function commitViewportInputs() {
  const width = Number(deviceWidthInput.value);
  const height = Number(deviceHeightInput.value);
  if (!Number.isInteger(width) || width <= 0 || width > 4096
    || !Number.isInteger(height) || height <= 0 || height > 4096) {
    setStatus("宽度和高度必须是 1 到 4096 的整数", true);
    return;
  }
  viewportInputsDirty = true;
  changeDeviceSettings({ width, height });
}

deviceSizeApplyButton.addEventListener("click", commitViewportInputs);
deviceWidthInput.addEventListener("input", () => { viewportInputsDirty = true; });
deviceHeightInput.addEventListener("input", () => { viewportInputsDirty = true; });
deviceWidthInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    commitViewportInputs();
  }
});
deviceHeightInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    commitViewportInputs();
  }
});

deviceDprSelect.addEventListener("change", () => {
  changeDeviceSettings({
    deviceScaleFactor: deviceDprSelect.value === "auto" ? null : Number(deviceDprSelect.value),
  });
});

deviceNetworkSelect.addEventListener("change", () => {
  changeDeviceSettings({ networkProfileId: deviceNetworkSelect.value });
});

deviceUaInput.addEventListener("change", () => {
  changeDeviceSettings({ userAgent: deviceUaInput.value.trim() || null });
});

deviceTouchInput.addEventListener("change", () => {
  changeDeviceSettings({ touchSimulation: deviceTouchInput.checked });
});

deviceFitButton.addEventListener("click", () => {
  fitViewportToWindow = !fitViewportToWindow;
  viewportDisplayPosition = null;
  deviceFitButton.setAttribute("aria-pressed", String(fitViewportToWindow));
  deviceFitButton.title = fitViewportToWindow ? "适应窗口" : "实际尺寸 (1:1)";
  layoutScreen();
});

deviceSavePresetButton.addEventListener("click", () => {
  const name = devicePresetName.value.trim();
  if (!name) {
    setStatus("请输入设备预设名称", true);
    devicePresetName.focus();
    return;
  }
  sendIfAttached({ type: "saveDevicePreset", name });
  devicePresetName.value = "";
  deviceSaveMenu.open = false;
  setStatus("正在保存设备预设…");
});

deviceScreenshotButton.addEventListener("click", () => {
  browserTools.open = false;
  captureScreenshot();
});

deviceResetButton.addEventListener("click", () => {
  changeDeviceSettings({ reset: true });
  deviceSettingsMenu.open = false;
});

deviceRotateButton.addEventListener("click", () => {
  const settings = {
    orientation: currentDeviceOrientation === "landscape" ? "portrait" : "landscape",
  };
  if (currentDeviceSnapshot?.device_emulation?.viewport_override) {
    settings.width = Number(deviceHeightInput.value);
    settings.height = Number(deviceWidthInput.value);
  }
  changeDeviceSettings(settings);
});

screenScroll.addEventListener("wheel", (event) => {
  if (!event.ctrlKey) {
    return;
  }
  event.preventDefault();
  event.stopPropagation();
  const direction = event.deltaY < 0 ? 1 : -1;
  viewportZoom = Math.max(0.25, Math.min(4, viewportZoom * (direction > 0 ? 1.1 : 0.9)));
  fitViewportToWindow = false;
  autoFitSuppressed = true;
  viewportDisplayPosition = null;
  deviceFitButton.setAttribute("aria-pressed", "false");
  deviceFitButton.title = `实际尺寸 · 缩放 ${Math.round(viewportZoom * 100)}%`;
  layoutScreen();
}, { capture: true, passive: false });

screenScroll.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || event.target === canvas) {
    return;
  }
  const workspaceRect = screenScroll.getBoundingClientRect();
  const contentRect = screenContent.getBoundingClientRect();
  viewportDisplayPosition = {
    x: contentRect.left - workspaceRect.left + screenScroll.scrollLeft,
    y: contentRect.top - workspaceRect.top + screenScroll.scrollTop,
  };
  viewportDrag = {
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    originX: viewportDisplayPosition.x,
    originY: viewportDisplayPosition.y,
  };
  screenScroll.setPointerCapture(event.pointerId);
  screenContent.style.transform = "none";
  event.preventDefault();
});

screenScroll.addEventListener("pointermove", (event) => {
  if (!viewportDrag || viewportDrag.pointerId !== event.pointerId) return;
  viewportDisplayPosition = {
    x: viewportDrag.originX + event.clientX - viewportDrag.startX,
    y: viewportDrag.originY + event.clientY - viewportDrag.startY,
  };
  viewportDisplayPosition = clampViewportDisplayPosition(viewportDisplayPosition);
  layoutScreen();
});

function finishViewportDrag(event) {
  if (!viewportDrag || viewportDrag.pointerId !== event.pointerId) return;
  viewportDrag = null;
  if (screenScroll.hasPointerCapture(event.pointerId)) screenScroll.releasePointerCapture(event.pointerId);
  layoutScreen();
}

screenScroll.addEventListener("pointerup", finishViewportDrag);
screenScroll.addEventListener("pointercancel", finishViewportDrag);

for (const tab of debugTabs) {
  tab.addEventListener("click", () => setDebugPanel(tab.dataset.debugTab));
}
debugRefresh.addEventListener("click", requestDebugSnapshot);
debugBannerClose.addEventListener("click", () => {
  debugBannerClose.closest(".debug-info-banner").hidden = true;
});
debugClose.addEventListener("click", () => {
  setDebugVisibility(false);
});
debugToggle.addEventListener("click", () => {
  setDebugVisibility(true);
  requestDebugSnapshot();
});
debugClear.addEventListener("click", () => {
  const panel = activeDebugPanel();
  if (panel === "elements") renderDebugElementTree(debugElementsTree, null);
  if (panel === "console") {
    renderDebugConsole([]);
    if (debugSnapshotData) {
      debugSnapshotData = { ...debugSnapshotData, console: [] };
    }
  }
  if (panel === "sources") renderDebugSources([]);
  if (panel === "network") {
    renderDebugNetwork([]);
    if (attached) {
      command("clearNetwork");
      setStatus("正在清空网络记录…");
    }
  }
  debugDrawerSummary.textContent = "当前面板已清空";
});
debugDrawerToggle.addEventListener("click", () => {
  setDebugPanel("console");
});
document.querySelector("#debug-add-panel").addEventListener("click", () => {
  setStatus("更多开发者工具面板暂未启用");
});

const browserHostActions = {
  maximize: document.querySelector("#maximize-browser"),
  openEditor: document.querySelector("#open-browser-editor"),
  chooseHtml: document.querySelector("#choose-browser-html"),
  browseCaptures: document.querySelector("#browse-browser-captures"),
  viewActivity: document.querySelector("#view-browser-activity"),
};
let canViewActivity = false;
let pendingHtmlTarget;
function postPresentationAction(action, fields) {
  window.parent.postMessage({ type: "backyard.browser.presentation.action", browserId, action, ...fields }, window.location.origin);
}
for (const [action, button] of Object.entries(browserHostActions)) {
  button.addEventListener("click", () => {
    if (action === "chooseHtml") {
      if (selectingHtml || !attached) return;
      selectingHtml = true;
      pendingHtmlTarget = browserTabTarget();
    }
    if (action !== "maximize") browserTools.open = false;
    postPresentationAction(action);
  });
}
const resourceSwitch = document.querySelector("#session-resource-switch");
const resourceSwitchTrigger = resourceSwitch.querySelector("summary");
const resourceSwitchItems = resourceSwitch.querySelector(".browser-popover");
let resourceMenu;
resourceSwitch.addEventListener("toggle", () => {
  if (!resourceSwitch.open) return;
  resourceSwitchItems.replaceChildren(...resourceMenu.tabs.map(({ tab, label, icon }) => {
    const button = document.createElement("button");
    button.type = "button";
    const glyph = document.createElement("span");
    glyph.className = `codicon ${icon}`;
    glyph.setAttribute("aria-hidden", "true");
    button.append(glyph, label);
    button.addEventListener("click", () => {
      resourceSwitch.open = false;
      postPresentationAction("selectResourceTab", { resourceTab: tab });
    });
    return button;
  }));
});
window.addEventListener("message", (event) => {
  if (window.parent === window || event.source !== window.parent || event.origin !== window.location.origin) return;
  const presentation = event.data;
  if (presentation?.browserId !== browserId) return;
  if (presentation.type === "backyard.browser.html.selection" && selectingHtml) {
    selectingHtml = false;
    if (presentation.error) setStatus(presentation.error, true);
    else if (typeof presentation.uri === "string" && attached && ownerResource) {
      void ownerRequest("/browser-operation", {
        expected_revision: ownerResource.owner_revision,
        action: "open-html", payload: { uri: presentation.uri, ...pendingHtmlTarget },
      }).catch(refreshAfterFailure);
    }
    return;
  }
  if (presentation.type !== "backyard.browser.presentation") return;
  resourceMenu = presentation.resourceMenu;
  resourceSwitch.hidden = !resourceMenu;
  if (resourceMenu) resourceSwitchTrigger.setAttribute("aria-label", resourceMenu.label);
  else resourceSwitch.open = false;
  browserHostActions.maximize.hidden = !resourceMenu;
  browserHostActions.maximize.setAttribute("aria-pressed", String(presentation.maximized));
  const label = presentation.maximized ? "恢复浏览器大小" : "放大浏览器";
  browserHostActions.maximize.setAttribute("aria-label", label);
  browserHostActions.maximize.title = label;
  browserHostActions.openEditor.hidden = presentation.canOpenEditor !== true;
  browserHostActions.chooseHtml.hidden = presentation.canOpenHtml !== true;
  browserHostActions.browseCaptures.hidden = presentation.canBrowseCaptures !== true;
  canViewActivity = presentation.canViewActivity === true;
  browserHostActions.viewActivity.hidden = !persistentBrowser || !canViewActivity;
});

const narrowToolbar = window.matchMedia("(max-width: 400px)");
function arrangeNavigation() {
  const navigation = [backButton, forwardButton, reloadButton];
  if (narrowToolbar.matches) document.querySelector("#compact-browser-navigation").append(...navigation);
  else document.querySelector("#browser-navigation-anchor").after(...navigation);
}
narrowToolbar.addEventListener("change", arrangeNavigation);
arrangeNavigation();
const toolbarPopovers = [resourceSwitch, browserPages, browserTools, elementSelection, recordingControl];
document.addEventListener("pointerdown", (event) => {
  for (const popover of toolbarPopovers) {
    if (popover.open && !popover.contains(event.target)) popover.open = false;
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const open = toolbarPopovers.find((popover) => popover.open && popover.contains(document.activeElement));
  if (!open) return;
  open.open = false;
  open.querySelector("summary").focus();
  event.preventDefault();
});
document.querySelector("#open-browser-find").addEventListener("click", () => {
  browserTools.open = false;
  findBar.hidden = false;
  findInput.focus();
  findInput.select();
});

window.BACKYARD_BROWSER_CLIENT_READY = true;
const earlyNavigationUrl = typeof window.BACKYARD_BROWSER_EARLY_URL === "string"
  ? window.BACKYARD_BROWSER_EARLY_URL.trim()
  : "";
window.BACKYARD_BROWSER_EARLY_URL = null;
if (earlyNavigationUrl) {
  navigate(earlyNavigationUrl);
}

bindBrowserInputEvents({
  canvas,
  keyboardTarget,
  isAttached: () => attached,
  isPicking: () => pickingElement,
  onPickMove: (point) => {
    pendingInspectPoint = point;
    if (inspectTimer !== null) {
      return;
    }
    inspectTimer = window.setTimeout(() => {
      inspectTimer = null;
      if (pendingInspectPoint) {
        sendIfAttached({ type: "inspectElement", ...pendingInspectPoint });
        pendingInspectPoint = null;
      }
    }, 45);
  },
  onPickSelect: (point) => {
    if (pendingElementSelection) return;
    pendingElementSelection = sendIfAttached({ type: "selectElement", mode: "rich", ...point });
  },
  onCancelPick: () => {
    if (pickingElement) {
      setPickingElement(false);
      addBrowserToolLog("info", "已退出元素选择");
    }
  },
  onContextMenu: collaborationUi.showContextMenu,
  onBrowserShortcut: handleBrowserShortcut,
  sendIfAttached,
  getRemoteViewport: () => remoteViewport,
});

elementPickerToggle.addEventListener("click", () => {
  if (!attached) return;
  setPickingElement(!pickingElement);
  keyboardTarget.focus({ preventScroll: true });
});
savedCaptureButton.addEventListener("click", () => {
  void downloadSavedCapture(savedCapture).catch(error => setStatus(String(error), true));
});
savedRecordingButton.addEventListener("click", () => {
  void downloadSavedCapture(recording.capture).catch(error => setStatus(String(error), true));
});
for (const button of recordingButtons) button.addEventListener("click", () => void requestRecording(button));
document.querySelector("#copy-element-content").addEventListener("click", () => void copySelectedElement(false));
document.querySelector("#copy-element-details").addEventListener("click", () => void copySelectedElement(true));
document.querySelector("#clear-element-selection").addEventListener("click", () => {
  clearSelectedElement();
  keyboardTarget.focus({ preventScroll: true });
});
copyBrowserLogsButton.addEventListener("click", () => {
  void copyBrowserLogs().catch((error) => {
    const message = `复制失败：${error instanceof Error ? error.message : String(error)}`;
    setStatus(message, true);
    addBrowserToolLog("error", message);
  });
});

async function requestAgentLock(locked) {
  if (!browserId || deleted || currentStatus !== "running") {
    return;
  }
  agentLockToggle.disabled = true;
  try {
    await loadSnapshot();
    const result = await ownerRequest("/browser-operation", {
      expected_revision: ownerResource.owner_revision,
      action: "agent-lock", payload: { locked, owner_id: participantId },
    });
    acceptOwnerResource(result.browser);
    setStatus(locked
      ? "已锁定 AI 操作；用户仍可正常操作浏览器"
      : "已允许 AI 操作；用户和 AI 均可操作浏览器");
  } catch (error) {
    await refreshAfterFailure(error);
  } finally {
    updateControls();
  }
}

agentLockToggle.addEventListener("click", async () => {
  await requestAgentLock(!agentAccessLocked);
});

newTabButton.addEventListener("click", () => {
  browserPages.open = false;
  command("newPage");
});

function resumeVisibleBrowser() {
  if (!gateway.token || !visible || manualDetach || deleted) return;
  if (nativeMode) void connectNativeWindow();
  else void attach();
}

function closeNativeConnection() {
  nativeConnection?.abort();
  nativeConnection = null;
}

async function connectNativeWindow() {
  if (nativeConnection || !nativeMode || !visible) return;
  const controller = new AbortController();
  nativeConnection = controller;
  const status = document.createElement("button");
  status.type = "button";
  status.className = "screen-overlay";
  status.textContent = "正在连接完整 Chromium 窗口…";
  status.disabled = true;
  nativeScreen.replaceChildren(status);
  const failure = message => {
    if (controller.signal.aborted) return;
    closeNativeConnection();
    status.disabled = false;
    status.textContent = message;
    status.onclick = () => void connectNativeWindow();
    nativeScreen.replaceChildren(status);
  };
  try {
    const resource = await ownerRequest("", undefined, controller.signal);
    acceptOwnerResource(resource);
    if (resource.status !== "running" || resource.reconciliation_status !== "verified") {
      throw new Error("持久 Chromium 已停止。请从工作区 Browser 面板显式打开。");
    }
    const grant = await ownerRequest("/transport-grant", {
      expected_revision: resource.owner_revision,
    }, controller.signal);
    const url = new URL(backendWsUrl(grant.service));
    url.searchParams.set("presentation", "native");
    await attachNativeWindow(nativeScreen, {
      url: url.href, browserId, grantToken: grant.grant_token, signal: controller.signal,
      onConnected: () => {
        status.remove();
        if (!gatewayConnectionId && !controller.signal.aborted) bindWebsiteFill({
          gateway, signal: controller.signal, browserId, grant, setStatus,
        });
      },
      onDisconnected: () => failure("完整窗口连接已断开，点击重新连接"),
    });
  } catch (error) {
    failure(error instanceof Error ? error.message : String(error));
  }
}

nativeToggle.addEventListener("click", () => {
  nativeMode = !nativeMode;
  nativeToggle.setAttribute("aria-pressed", String(nativeMode));
  nativeToggle.setAttribute("aria-label", nativeMode ? "返回网页视图" : "完整 Chromium 窗口");
  urlForm.classList.toggle("native-window-active", nativeMode);
  nativeScreen.hidden = !nativeMode;
  browserTools.open = false;
  if (nativeMode) detach(false);
  else closeNativeConnection();
  updateControls();
  resumeVisibleBrowser();
});

function updateVisibility(intersects) {
  const next = intersects && !document.hidden;
  if (visible === next) return;
  visible = next;
  if (visible) {
    resumeVisibleBrowser();
  } else {
    pendingFrame = null;
    frameDecodeSequence += 1;
    closeNativeConnection();
    detach(false);
  }
}

let intersects = false;
const visibilityObserver = new IntersectionObserver(([entry]) => {
  intersects = entry.isIntersecting;
  updateVisibility(intersects);
});
visibilityObserver.observe(document.documentElement);
document.addEventListener("visibilitychange", () => updateVisibility(intersects));
window.addEventListener("pagehide", () => updateVisibility(false));
window.addEventListener("pageshow", () => updateVisibility(intersects));

setAttachButtonMode("attaching");
setAgentAccessLocked(false);
announceAppearance();
void gateway.initialize()
  .then(resumeVisibleBrowser)
  .catch((error) => {
    setStatus(error instanceof Error ? error.message : String(error), true);
    updateControls();
  });
