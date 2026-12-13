import { stripCommandMarkerLines } from "@boxteam/plugin-sdk/terminal-command-markers";
import { installTerminalUserActions } from "./terminalUserActions.js";
import { TerminalConnection } from "./terminalConnection.js";
import { openRealtimeSubscription, consumeRealtimeEvents, defineRealtimeEvent, runWithRealtimeReconnect, REALTIME_IDLE_TIMEOUT_MS, RealtimeDisconnectedError, RealtimeTransportError } from "./shared/realtime.js";
import { validateResourceChanges } from "./shared/sseRuntime.js";
import { receiveResourceAppearance } from "./shared/resourceAppearance.js";

const params = new URLSearchParams(window.location.search);
const terminalId = params.get("terminalId");
const workspaceId = params.get("workspaceId");
const targetGatewayId = params.get("target_gateway_id");
const gatewayConnectionId = params.get("gateway_connection_id");
const ownerApiBase = window.location.origin;
let ownerResource = null;
let resumeLoading = false;
let lastActionError = null;
let gatewayToken = null;
let backendRequestHeaders = {};
const embedded = params.get("embedded") === "1";

const terminalIdElement = document.querySelector("#terminal-id");
const statusLine = document.querySelector("#status-line");
const attachToggle = document.querySelector("#attach-toggle");
const searchTerminalButton = document.querySelector("#search-terminal");
const refreshSnapshotButton = document.querySelector("#refresh-snapshot");
const terminateButton = document.querySelector("#terminate-terminal");
const deleteButton = document.querySelector("#delete-terminal");
const attachToggleLabel = attachToggle.querySelector(".sr-only");
const terminalContainer = document.querySelector("#terminal");
const terminalSearchBar = document.querySelector("#terminal-search-bar");
const terminalSearchInput = document.querySelector("#terminal-search-input");
const terminalSearchResult = document.querySelector("#terminal-search-result");
const terminalSearchPrevious = document.querySelector("#terminal-search-previous");
const terminalSearchNext = document.querySelector("#terminal-search-next");
const terminalSearchClose = document.querySelector("#terminal-search-close");

const platformDark = matchMedia("(prefers-color-scheme: dark)");
const platformTheme = () => platformDark.matches ? {
  background: embedded ? "#00000000" : "#101214", foreground: "#eef2f7",
  cursor: "#93c5fd", selectionBackground: "#334155",
} : {
  background: embedded ? "#ffffff00" : "#f8fafc", foreground: "#172033",
  cursor: "#1d4ed8", selectionBackground: "#bfdbfe",
};

const terminal = new window.Terminal({
  // SearchAddon 的匹配装饰需要 xterm 的 marker／decoration API。
  allowProposedApi: true,
  allowTransparency: embedded,
  minimumContrastRatio: 4.5,
  cursorBlink: true,
  convertEol: true,
  reflowRows: true,
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
  fontSize: 14,
  theme: platformTheme(),
});
const fitAddon = new window.FitAddon.FitAddon();
const searchAddon = new window.SearchAddon.SearchAddon();
terminal.loadAddon(fitAddon);
terminal.loadAddon(searchAddon);
terminal.open(terminalContainer);
fitAddon.fit();
let hostPalette = false;
const announceAppearance = receiveResourceAppearance("terminal", terminalId, theme => {
  if (!theme) return;
  hostPalette = true;
  terminal.options.theme = theme;
});
platformDark.addEventListener("change", () => {
  if (!hostPalette) terminal.options.theme = platformTheme();
});

let intersecting = false;
let visible = false;
let deleted = false;
let snapshotDisplay = "";
let currentTerminalStatus = null;
let statusObservation = null;
let statusSyncRetryTimer = null;
let statusSyncPending = null;
let statusDirty = false;
let resizeFrame = null;

function setAttachButtonMode(mode) {
  const labels = {
    detached: "连接终端",
    attaching: "正在连接终端",
    attached: "断开终端",
  };
  const label = labels[mode] || labels.detached;
  attachToggle.classList.toggle("is-attached", mode === "attached");
  attachToggle.title = label;
  attachToggle.setAttribute("aria-label", label);
  if (attachToggleLabel) {
    attachToggleLabel.textContent = label;
  }
}

function backendWsUrl(service) {
  if (!service || service.workspace_id !== workspaceId || service.gateway_id !== targetGatewayId
    || !service.package_id || !service.plugin_id || !service.package_version || !service.instance_id
    || service.service_id !== "socket") {
    throw new Error("Terminal 传输授权缺少原目标的精确插件服务身份");
  }
  const parts = [service.package_id, service.plugin_id].map(encodeURIComponent);
  const url = new URL(`/api/gateway/service-plugins/${parts.join("/")}/instances/${encodeURIComponent(service.instance_id)}/services/socket/terminal`, window.location.origin);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.searchParams.set("token", gatewayToken);
  if (gatewayConnectionId) url.searchParams.set("gateway_connection_id", gatewayConnectionId);
  url.searchParams.set("workspace_id", workspaceId);
  url.searchParams.set("target_gateway_id", service.gateway_id);
  url.searchParams.set("package_version", service.package_version);
  return url.toString();
}

async function initializeGatewayAuth() {
  if (!workspaceId || !targetGatewayId) throw new Error("请从明确 Gateway 和工作区的终端资源入口打开");
  const response = await fetch(`${window.location.origin}/api/gateway/auth/local-credential`);
  if (!response.ok) throw new Error(`获取 Gateway 本地凭据失败: ${response.status}`);
  const payload = await response.json();
  const token = payload.data?.token;
  if (typeof token !== "string" || !token) throw new Error("Gateway 本地凭据响应缺少 token");
  gatewayToken = token;
  backendRequestHeaders = {
    "X-Local-Token": token, "X-BoxTeam-Workspace-Id": workspaceId,
    "X-BoxTeam-Target-Gateway-Id": targetGatewayId,
    ...(gatewayConnectionId ? { "X-BoxTeam-Gateway-Connection-Id": gatewayConnectionId } : {}),
  };
}

function setStatus(message, error = false) {
  statusLine.textContent = message;
  statusLine.classList.toggle("error", error);
  statusLine.hidden = !error;
}

function statusLabel(status) {
  const labels = {
    running: "运行中",
    terminated: "已终止",
    deleted: "已删除",
    completed: "已完成",
    failed: "失败",
    cancelled: "已取消",
    lost: "已断开",
    exited: "已退出",
    created: "已创建",
  };
  return labels[status] || status || "未知";
}

function commandStatusLabel(status, exitCode) {
  if (!status) {
    return "无";
  }
  const suffix = exitCode === null || exitCode === undefined ? "" : `，退出码 ${exitCode}`;
  return `${statusLabel(status)}${suffix}`;
}

function updateControls() {
  const terminalRunning = currentTerminalStatus === "running";
  attachToggle.disabled = deleted || !terminalRunning;
  refreshSnapshotButton.disabled = deleted;
  terminateButton.disabled = deleted || !terminalRunning;
  deleteButton.disabled = deleted;
  terminalContainer.classList.toggle("is-disabled", deleted || !terminalRunning);
  terminal.options.disableStdin = !connection.attached || deleted || !terminalRunning;
}

function updateTerminalTitle(snapshot) {
  terminalIdElement.textContent = `${snapshot.terminal_id} · ${statusLabel(snapshot.status)}`;
}

function markDeleted(message = "终端已删除或不存在", snapshot = null) {
  deleted = true;
  stopStatusObservation();
  connection.desiredAttached = false;
  currentTerminalStatus = "deleted";
  connection.disconnect();
  if (terminalId) {
    terminalIdElement.textContent = `${terminalId} · ${statusLabel("deleted")}`;
  }
  if (snapshot) {
    renderSnapshot(snapshotDisplayBuffer(snapshot));
  }
  setStatus(message);
  updateControls();
}

function describeSnapshot(snapshot) {
  const commandStatus = `最近命令: ${commandStatusLabel(
    snapshot.last_command_status,
    snapshot.last_command_exit_code,
  )}`;
  // 快照只承载工作区内相对目录；绝对真实路径不再下发到客户端（裁定 D-A2/D-A3）。
  return `终端: ${statusLabel(snapshot.status)} · ${commandStatus} · cwd: ${snapshot.cwd_relative}`;
}

function snapshotDisplayBuffer(snapshot) {
  return snapshot.display_buffer ?? stripCommandMarkerLines(String(snapshot.buffer || ""));
}

function renderSnapshot(display, onRendered) {
  snapshotDisplay = display;
  // clear() 会保留当前行和终端模式；RIS 与快照一起排队，避免旧输出污染重放。
  terminal.write(`\x1bc${display}`, onRendered);
}

function isTerminalVisible() {
  // 切走工作区时 iframe 可能已失去布局，内页的观察回调尚未送达。
  return visible && (window.frameElement?.getClientRects().length ?? 1) > 0;
}

function resizeRemote() {
  if (!isTerminalVisible() || resizeFrame !== null) {
    return;
  }
  resizeFrame = window.requestAnimationFrame(() => {
    resizeFrame = null;
    if (!isTerminalVisible()) return;
    fitAddon.fit();
    const terminalElement = terminal.element;
    const terminalParent = terminalElement?.parentElement;
    const measureElement = terminalElement?.querySelector(
      ".xterm-char-measure-element",
    );
    const measureTextLength = measureElement?.textContent?.length || 0;
    const cellWidth = measureTextLength > 0
      ? measureElement.getBoundingClientRect().width / measureTextLength
      : 0;
    const cellHeight = measureElement?.getBoundingClientRect().height || 0;
    if (terminalParent && cellWidth > 0 && cellHeight > 0) {
      const parentStyle = window.getComputedStyle(terminalParent);
      const paddingWidth =
        parseFloat(parentStyle.paddingLeft) + parseFloat(parentStyle.paddingRight);
      const paddingHeight =
        parseFloat(parentStyle.paddingTop) + parseFloat(parentStyle.paddingBottom);
      const availableWidth = terminalParent.clientWidth - paddingWidth;
      const availableHeight = terminalParent.clientHeight - paddingHeight;
      const cols = Math.max(2, Math.floor(availableWidth / cellWidth));
      const rows = Math.max(1, Math.floor(availableHeight / cellHeight));
      if (terminal.cols !== cols || terminal.rows !== rows) {
        terminal.resize(cols, rows);
        if (deleted && snapshotDisplay) {
          renderSnapshot(snapshotDisplay);
        }
      }
    }
    connection.resize(terminal.cols, terminal.rows);
  });
}

async function ownerRequest(suffix = "", body = undefined) {
  const response = await fetch(`${ownerApiBase}/api/v1/resources/${encodeURIComponent(terminalId)}${suffix}`, {
    method: body === undefined ? "GET" : "POST",
    cache: "no-store",
    headers: { ...backendRequestHeaders, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  }).catch(error => { throw Object.assign(error, { retryable: true }); });
  if (!response.ok) throw Object.assign(
    new Error(`终端 owner 请求失败 ${response.status}: ${await response.text()}`),
    { retryable: response.status >= 500 || response.status === 409 || response.status === 429 },
  );
  const payload = await response.json();
  if (!payload.data) throw new Error("终端 owner 响应缺少完整 data");
  return payload.data;
}

function acceptOwnerResource(resource) {
  if (resource.resource_id !== terminalId || resource.kind !== "terminal"
    || (!resource.source_thread && resource.retention_scope !== "workspace")
    || !Number.isInteger(resource.owner_revision)) {
    throw new Error("Terminal owner 完整投影格式错误");
  }
  ownerResource = resource;
  const snapshot = { ...resource.metadata, ...resource, terminal_id: resource.resource_id };
  currentTerminalStatus = snapshot.status;
  updateTerminalTitle(snapshot);
  updateControls();
  if (resource.status === "deleted") markDeleted("终端已删除", snapshot);
  return snapshot;
}

async function loadSnapshot() {
  if (!terminalId) throw new Error("URL 缺少 terminalId 参数");
  const snapshot = acceptOwnerResource(await ownerRequest());
  connection.rememberSequence(snapshot.sequence || 0);
  renderSnapshot(snapshotDisplayBuffer(snapshot));
  if (!lastActionError) setStatus(describeSnapshot(snapshot));
  return snapshot;
}

async function syncTerminalState() {
  if (!terminalId || deleted || !visible) return;
  const resource = await ownerRequest("?include_output=false");
  if (!visible) return;
  // 终态只在转换时补一份最终正文，后续状态检查不重复搬运输出。
  const snapshot = resource.status !== "running" && resource.status !== currentTerminalStatus
    ? await loadSnapshot() : acceptOwnerResource(resource);
  if (snapshot.status !== "running") {
    connection.desiredAttached = false;
    connection.disconnect();
  }
  if (!lastActionError) setStatus(describeSnapshot(snapshot));
}

async function ownerCommand(action) {
  try {
    const resource = await ownerRequest(`/${action}`, { expected_revision: ownerResource.owner_revision });
    lastActionError = null;
    const snapshot = acceptOwnerResource(resource);
    renderSnapshot(snapshotDisplayBuffer(snapshot));
    setStatus(describeSnapshot(snapshot));
  } catch (error) {
    let message = error instanceof Error ? error.message : String(error);
    try { acceptOwnerResource(await ownerRequest()); }
    catch (refreshError) { message += `；刷新失败: ${refreshError instanceof Error ? refreshError.message : String(refreshError)}`; }
    lastActionError = message;
    setStatus(message, true);
  }
}

function requestStatusSync(attempt = 0) {
  window.clearTimeout(statusSyncRetryTimer);
  statusDirty = true;
  return statusSyncPending ??= (async () => {
    while (statusDirty && visible && !deleted) {
      statusDirty = false;
      await syncTerminalState();
    }
  })().catch(error => {
    if (visible && !deleted && attempt < 2) {
      statusSyncRetryTimer = window.setTimeout(() => {
        void requestStatusSync(attempt + 1).catch(cause => setStatus(cause.message, true));
      }, 1000 * 2 ** attempt);
    }
    throw error;
  }).finally(() => { statusSyncPending = null; });
}

function stopStatusObservation() {
  statusObservation?.abort();
  statusObservation = null;
  window.clearTimeout(statusSyncRetryTimer);
}

function observeHostResources(controller) {
  return new Promise(resolve => {
    const subscriptionId = crypto.randomUUID();
    const send = type => window.parent.postMessage({ type, terminalId, subscriptionId }, window.location.origin);
    const receive = event => {
      if (event.origin !== window.location.origin || event.source !== window.parent
        || event.data?.type !== "boxteam.terminal.resources" || event.data.terminalId !== terminalId
        || event.data.subscriptionId !== subscriptionId) return;
      if (typeof event.data.error === "string") setStatus(event.data.error, true);
      else void requestStatusSync().catch(error => setStatus(error.message, true));
    };
    window.addEventListener("message", receive);
    controller.signal.addEventListener("abort", () => {
      window.removeEventListener("message", receive);
      send("boxteam.terminal.unobserve");
      resolve();
    }, { once: true });
    send("boxteam.terminal.observe");
  });
}

async function startStatusObservation() {
  if (statusObservation || !visible || deleted) return;
  const controller = new AbortController();
  statusObservation = controller;
  try {
    if (embedded && window.parent !== window) {
      await observeHostResources(controller);
      return;
    }
    await runWithRealtimeReconnect(async markEstablished => {
      const url = new URL('/api/gateway/realtime', ownerApiBase);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const response = await openRealtimeSubscription(url.href, gatewayToken, {
        path: '/api/v1/resources/events', headers: {
          'X-BoxTeam-Workspace-ID': workspaceId, 'X-BoxTeam-Target-Gateway-ID': targetGatewayId,
          ...(gatewayConnectionId ? { 'X-BoxTeam-Gateway-Connection-Id': gatewayConnectionId } : {}),
        },
      }, controller.signal);
      if (!response.ok) {
        await response.events.cancel();
        throw new RealtimeTransportError(response.status,
          `终端状态订阅失败: HTTP ${response.status}: ${response.errorBody ?? ''}`,
          response.headers.get('X-Request-ID'), { detail: response.errorBody, path: '/api/v1/resources/events' });
      }
      markEstablished();
      await consumeRealtimeEvents(response, {
        signal: controller.signal, idleTimeoutMs: REALTIME_IDLE_TIMEOUT_MS,
        events: { resources_changed: defineRealtimeEvent(value => value, value => {
          const resourceIds = validateResourceChanges(value);
          if (resourceIds === null || resourceIds.includes(terminalId)) {
            void requestStatusSync().catch(error => setStatus(error.message, true));
          }
        }) },
      });
      if (!controller.signal.aborted) throw new RealtimeDisconnectedError("终端状态订阅意外结束");
    }, controller.signal);
  } catch (error) {
    if (!controller.signal.aborted) setStatus(error instanceof Error ? error.message : String(error), true);
  } finally {
    if (statusObservation === controller) statusObservation = null;
  }
}

async function requestTransportGrant() {
  let grant;
  try {
    acceptOwnerResource(await ownerRequest("?include_output=false"));
    const querySession = params.get("sessionId");
    const queryThread = params.get("threadId");
    if (Boolean(querySession) !== Boolean(queryThread)) throw new Error("Terminal 传输 Thread 参数不完整");
    if (ownerResource.retention_scope === "thread" && !queryThread) {
      throw new Error("临时终端连接缺少明确的 Thread；请从会话资源或工作区终端面板打开");
    }
    const thread = querySession ? { session_id: querySession, thread_id: queryThread } : undefined;
    grant = await ownerRequest("/transport-grant", { expected_revision: ownerResource.owner_revision, thread });
    acceptOwnerResource(grant.resource);
    lastActionError = null;
  } catch (error) {
    lastActionError = error instanceof Error ? error.message : String(error);
    setStatus(lastActionError, true);
    throw error;
  }
  return grant;
}

function handleTerminalMessage(message) {
  if (message.type === "attached") {
    currentTerminalStatus = message.snapshot?.status || currentTerminalStatus;
    if (message.replayMode !== "incremental") {
      renderSnapshot(
        message.snapshot ? snapshotDisplayBuffer(message.snapshot) : "",
        () => connection.acknowledge(message.snapshot?.sequence || 0),
      );
    }
    setStatus(message.snapshot ? `已 attach · ${describeSnapshot(message.snapshot)}` : "已 attach");
    updateControls();
    return;
  }
  if (message.type === "detached") {
    setStatus("已 detach，终端仍在后台运行");
    updateControls();
    return;
  }
  if (message.type === "output") {
    if (message.sequence <= connection.lastSequence) {
      connection.acknowledge(message.sequence);
      return;
    }
    terminal.write(stripCommandMarkerLines(String(message.data || "")), () => {
      connection.acknowledge(message.sequence);
    });
    return;
  }
  if (message.type === "resync") {
    renderSnapshot(snapshotDisplayBuffer(message.snapshot), () => {
      connection.acknowledge(message.snapshot.sequence || 0);
    });
    return;
  }
  if (message.type === "exit") {
    currentTerminalStatus = "terminated";
    setStatus(`终端已退出: ${message.exitCode ?? ""} ${message.signal ?? ""}`);
    updateControls();
    return;
  }
  if (message.type === "deleted") {
    markDeleted("终端已删除", message.snapshot ?? null);
    return;
  }
  if (message.type === "error") {
    setStatus(message.message, true);
  }
}

const connection = new TerminalConnection({
  terminalId,
  requestGrant: requestTransportGrant,
  socketUrl: backendWsUrl,
  isVisible: isTerminalVisible,
  canReconnect: () => !deleted && currentTerminalStatus === "running",
  getSize() { fitAddon.fit(); return { cols: terminal.cols, rows: terminal.rows }; },
  onMessage: handleTerminalMessage,
  onMode(mode) { setAttachButtonMode(mode); updateControls(); },
  onStatus: setStatus,
  onRevoked() {
    lastActionError = "终端资源关联或版本已变化，请刷新后重新连接";
    setStatus(lastActionError, true);
    void syncTerminalState().catch(error => setStatus(error.message, true));
  },
});

terminal.onData((data) => {
  if (!connection.attached) {
    return;
  }
  connection.send({ type: "input", data });
});

const userActions = installTerminalUserActions({
  terminal,
  searchAddon,
  elements: {
    searchButton: searchTerminalButton,
    searchBar: terminalSearchBar,
    searchInput: terminalSearchInput,
    searchResult: terminalSearchResult,
    searchPrevious: terminalSearchPrevious,
    searchNext: terminalSearchNext,
    searchClose: terminalSearchClose,
  },
  getAttached: () => connection.attached,
  setStatus,
  resizeTerminal: resizeRemote,
});

// 嵌入时由工作台的终端行菜单发起；沿用本页唯一的连接、搜索与快照逻辑。
window.addEventListener("message", event => {
  if (!embedded || event.source !== window.parent || event.origin !== window.location.origin
    || event.data?.terminalId !== terminalId) return;
  if (event.data.type !== "boxteam.terminal.action") return;
  switch (event.data.action) {
    case "connect": void connection.attach(); break;
    case "disconnect": connection.detach(); break;
    case "search": userActions.openSearch(); break;
    case "refresh": void loadSnapshot().catch(error => setStatus(error.message, true)); break;
  }
});

async function resumeVisibleTerminal() {
  if (!visible || !gatewayToken || resumeLoading) return;
  // 首次正文尚未返回时切换工作区，仍由原恢复取得快照并检查最新可见性。
  resumeLoading = true;
  try {
    if (ownerResource === null) {
      const snapshot = await loadSnapshot();
      connection.desiredAttached = snapshot.status === "running";
    } else {
      await syncTerminalState();
    }
    if (!visible) return;
    resizeRemote();
    if (connection.desiredAttached) void connection.attach();
    void startStatusObservation();
  } finally {
    resumeLoading = false;
  }
}

function updateVisibility() {
  const next = intersecting && !document.hidden;
  if (visible === next) return;
  visible = next;
  if (visible) {
    void resumeVisibleTerminal().catch(error => setStatus(error.message, true));
  } else {
    stopStatusObservation();
    connection.detach({ preserveIntent: true });
  }
}

// 原生观察会穿过iframe祖先的hidden/display:none，覆盖工作区和面板切换。
const visibilityObserver = new IntersectionObserver(([entry]) => {
  intersecting = entry.isIntersecting;
  updateVisibility();
});
visibilityObserver.observe(terminalContainer);
document.addEventListener("visibilitychange", updateVisibility);

// 扩展窗口通过父页面调整 iframe 尺寸时，终端窗口自身不会收到 window.resize。
// 监听终端容器尺寸，避免终端仍沿用打开瞬间的窄列数，导致路径逐段折行。
const terminalResizeObserver = new ResizeObserver(() => resizeRemote());
terminalResizeObserver.observe(terminalContainer);
window.addEventListener("resize", resizeRemote);
window.addEventListener("beforeunload", () => {
  if (resizeFrame !== null) {
    window.cancelAnimationFrame(resizeFrame);
  }
  stopStatusObservation();
  connection.detach();
  visibilityObserver.disconnect();
  document.removeEventListener("visibilitychange", updateVisibility);
  terminalResizeObserver.disconnect();
});

setAttachButtonMode("detached");

attachToggle.addEventListener("click", () => {
  if (connection.attached) {
    connection.detach();
  } else {
    connection.attach();
  }
});

refreshSnapshotButton.addEventListener("click", () => {
  void loadSnapshot().then(() => { void startStatusObservation(); }).catch((error) => {
    setStatus(error instanceof Error ? error.message : String(error), true);
  });
});

terminateButton.addEventListener("click", async () => {
  if (!terminalId) {
    setStatus("URL 缺少 terminalId 参数", true);
    return;
  }
  await ownerCommand("stop");
});

deleteButton.addEventListener("click", async () => {
  if (!terminalId) {
    setStatus("URL 缺少 terminalId 参数", true);
    return;
  }
  if (!window.confirm(`确认删除终端 ${terminalId}？删除后不可再 attach。`)) {
    return;
  }
  connection.detach();
  await ownerCommand("delete");
});

void initializeGatewayAuth()
  .then(() => {
    // HTML 加载不代表模块及 xterm 初始化成功，只有本页真正可用后才通知宿主。
    announceAppearance();
    return resumeVisibleTerminal();
  })
  .catch((error) => {
    setStatus(error instanceof Error ? error.message : String(error), true);
    updateControls();
  });
