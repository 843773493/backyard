import { attachServiceUrl } from "./serviceAddress.js";
import { stripCommandMarkerLines } from "@backyard/plugin-sdk/terminal-command-markers";
import { installTerminalUserActions } from "./terminalUserActions.js";
import { TerminalConnection } from "./terminalConnection.js";
import { replayTerminalSnapshot } from "./terminalSnapshot.js";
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
  scrollbar: { width: 10 },
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
  fontSize: 14,
});
const applyTheme = theme => {
  terminal.options.theme = { overviewRulerBorder: "#0000", ...theme };
};
const fitAddon = new window.FitAddon.FitAddon();
const searchAddon = new window.SearchAddon.SearchAddon();
terminal.loadAddon(fitAddon);
terminal.loadAddon(searchAddon);
terminal.open(terminalContainer);
fitAddon.fit();

let intersecting = false;
let visible = false;
let deleted = false;
let snapshotRender = null;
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
  return attachServiceUrl(service, { workspaceId, targetGatewayId, gatewayConnectionId }, {
    pluginId: "terminal", serviceId: "socket", path: "terminal", socketToken: gatewayToken,
  }).href;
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
    "X-Local-Token": token, "X-Backyard-Workspace-Id": workspaceId,
    "X-Backyard-Target-Gateway-Id": targetGatewayId,
    ...(gatewayConnectionId ? { "X-Backyard-Gateway-Connection-Id": gatewayConnectionId } : {}),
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

function markDeleted(message = "终端已删除或不存在") {
  deleted = true;
  stopStatusObservation();
  connection.desiredAttached = false;
  currentTerminalStatus = "deleted";
  connection.disconnect();
  if (terminalId) {
    terminalIdElement.textContent = `${terminalId} · ${statusLabel("deleted")}`;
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

function renderSnapshot(snapshot) {
  const previous = snapshotRender;
  const rendering = (async () => {
    await previous;
    // 等已经交给 xterm 的增量先处理完，避免 resize 改变前一帧的光标含义。
    await new Promise(resolve => terminal.write("", resolve));
    const display = snapshot.display_buffer ?? stripCommandMarkerLines(String(snapshot.buffer || ""));
    await replayTerminalSnapshot(terminal, snapshot, display);
    fitAddon.fit();
  })().finally(() => {
    if (snapshotRender === rendering) {
      snapshotRender = null;
      resizeRemote();
    }
  });
  snapshotRender = rendering;
  return rendering;
}

function isTerminalVisible() {
  // 切走工作区时 iframe 可能已失去布局，内页的观察回调尚未送达。
  return visible && (window.frameElement?.getClientRects().length ?? 1) > 0;
}

// 折行前锚定逻辑行首与列偏移；xterm marker 负责跟踪行插删及滚出历史。
function trackReadingCell(buffer, row, column) {
  const wrappedWidth = (line, next, cols) => {
    const last = line.getCell(cols - 1);
    // 宽字符挪到下一行时，上一行末的占位格不属于逻辑文本。
    return last?.getWidth() === 1 && !last.getChars() && next.getCell(0)?.getWidth() === 2 ? cols - 1 : cols;
  };
  let start = Math.min(row, buffer.length - 1);
  let offset = row > start ? terminal.cols : column;
  while (start > 0 && buffer.getLine(start).isWrapped) {
    offset += wrappedWidth(buffer.getLine(start - 1), buffer.getLine(start), terminal.cols);
    start--;
  }
  const marker = terminal.registerMarker(start - buffer.baseY - buffer.cursorY);
  return {
    resolve() {
      if (marker?.isDisposed) return null;
      let row = marker?.line ?? start;
      let next = buffer.getLine(row + 1);
      while (next?.isWrapped) {
        const width = wrappedWidth(buffer.getLine(row), next, terminal.cols);
        if (offset < width) break;
        offset -= width;
        next = buffer.getLine(++row + 1);
      }
      return buffer.getLine(row) ? { row, column: Math.min(offset, terminal.cols) } : null;
    },
    dispose() { marker?.dispose(); },
  };
}

function fitReadingPosition() {
  const dimensions = fitAddon.proposeDimensions();
  if (!dimensions || (dimensions.cols === terminal.cols && dimensions.rows === terminal.rows)) return;
  const buffer = terminal.buffer.active;
  const viewport = buffer.viewportY < buffer.baseY ? trackReadingCell(buffer, buffer.viewportY, 0) : null;
  const selection = terminal.getSelectionPosition();
  // 固定的 xterm 版本在这里返回从 0 开始的缓冲区坐标。
  const start = selection && trackReadingCell(buffer, selection.start.y, selection.start.x);
  const end = selection && trackReadingCell(buffer, selection.end.y, selection.end.x);
  try {
    fitAddon.fit();
    const first = start?.resolve();
    const last = end?.resolve();
    if (first && last) {
      const length = (last.row - first.row) * terminal.cols + last.column - first.column;
      if (length > 0) terminal.select(first.column, first.row, length);
    }
  } finally {
    start?.dispose();
    end?.dispose();
    if (viewport) {
      // 等 xterm 更新滚动区域尺寸，再恢复阅读位置。
      window.requestAnimationFrame(() => {
        const top = viewport.resolve();
        viewport.dispose();
        if (!top || terminal.buffer.active !== buffer) return;
        const row = Math.min(top.row, buffer.baseY);
        terminal.scrollToLine(row);
        // xterm 用缓冲区行号计算位移，却把位移加到滚动条仍保存的旧像素位置。
        // 首次滚动把两者对齐，随后可按新位置补足偏差。
        if (buffer.viewportY !== row) terminal.scrollToLine(row);
      });
    }
  }
}

function resizeRemote() {
  if (!isTerminalVisible() || resizeFrame !== null) {
    return;
  }
  resizeFrame = window.requestAnimationFrame(() => {
    resizeFrame = null;
    if (!isTerminalVisible() || snapshotRender) return;
    fitReadingPosition();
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
    { status: response.status, retryable: response.status >= 500 || response.status === 409 || response.status === 429 },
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
  if (resource.status === "deleted") markDeleted("终端已删除");
  return snapshot;
}

async function loadSnapshot() {
  if (!terminalId) throw new Error("URL 缺少 terminalId 参数");
  const snapshot = acceptOwnerResource(await ownerRequest());
  if (!connection.attached || snapshot.sequence >= connection.lastSequence) {
    connection.rememberSequence(snapshot.sequence || 0);
    await renderSnapshot(snapshot);
  }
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
    if (snapshot.display_buffer !== undefined) await renderSnapshot(snapshot);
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
        || event.data?.type !== "backyard.terminal.resources" || event.data.terminalId !== terminalId
        || event.data.subscriptionId !== subscriptionId) return;
      if (typeof event.data.error === "string") setStatus(event.data.error, true);
      else void requestStatusSync().catch(error => setStatus(error.message, true));
    };
    window.addEventListener("message", receive);
    controller.signal.addEventListener("abort", () => {
      window.removeEventListener("message", receive);
      send("backyard.terminal.unobserve");
      resolve();
    }, { once: true });
    send("backyard.terminal.observe");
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
          'X-Backyard-Workspace-ID': workspaceId, 'X-Backyard-Target-Gateway-ID': targetGatewayId,
          ...(gatewayConnectionId ? { 'X-Backyard-Gateway-Connection-Id': gatewayConnectionId } : {}),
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
    if (ownerResource === null) acceptOwnerResource(await ownerRequest("?include_output=false"));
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
    if (error.status === 409) {
      try { await requestStatusSync(); }
      catch (refreshError) { lastActionError += `；刷新失败: ${refreshError.message}`; }
    }
    setStatus(lastActionError, true);
    throw error;
  }
  return grant;
}

function handleTerminalMessage(message) {
  const socket = connection.socket;
  const acknowledge = sequence => {
    if (connection.socket === socket) connection.acknowledge(sequence);
  };
  if (message.type === "attached") {
    currentTerminalStatus = message.snapshot?.status || currentTerminalStatus;
    if (message.replayMode !== "incremental") {
      void renderSnapshot(message.snapshot ?? {})
        .then(() => acknowledge(message.snapshot?.sequence || 0), reportRenderError);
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
    const write = () => {
      if (connection.socket !== socket) return;
      if (message.sequence <= connection.lastSequence) {
        acknowledge(message.sequence);
        return;
      }
      terminal.write(stripCommandMarkerLines(String(message.data || "")), () => acknowledge(message.sequence));
    };
    if (snapshotRender) void snapshotRender.then(write, reportRenderError);
    else write();
    return;
  }
  if (message.type === "resync") {
    void renderSnapshot(message.snapshot)
      .then(() => acknowledge(message.snapshot.sequence || 0), reportRenderError);
    return;
  }
  if (message.type === "exit") {
    currentTerminalStatus = "terminated";
    setStatus(`终端已退出: ${message.exitCode ?? ""} ${message.signal ?? ""}`);
    updateControls();
    return;
  }
  if (message.type === "deleted") {
    markDeleted("终端已删除");
    if (message.snapshot) void renderSnapshot(message.snapshot).catch(reportRenderError);
    return;
  }
  if (message.type === "error") {
    setStatus(message.message, true);
  }
}

function reportRenderError(error) {
  setStatus(error instanceof Error ? error.message : String(error), true);
}

const connection = new TerminalConnection({
  terminalId,
  requestGrant: requestTransportGrant,
  socketUrl: backendWsUrl,
  isVisible: isTerminalVisible,
  canReconnect: () => !deleted && currentTerminalStatus === "running",
  getSize() {
    if (!snapshotRender) fitReadingPosition();
    return fitAddon.proposeDimensions() ?? { cols: terminal.cols, rows: terminal.rows };
  },
  onMessage: handleTerminalMessage,
  onMode(mode) {
    setAttachButtonMode(mode);
    updateControls();
    if (mode === "attached") focusEmbeddedInput();
  },
  onStatus: setStatus,
  onRevoked() {
    lastActionError = "终端资源关联或版本已变化，请刷新后重新连接";
    setStatus(lastActionError, true);
    void syncTerminalState().catch(error => setStatus(error.message, true));
  },
});
connection.desiredAttached = !embedded || params.get("autoAttach") !== "0";

function focusEmbeddedInput() {
  if (embedded && connection.attached && document.hasFocus() && document.activeElement === document.body) {
    terminal.focus();
  }
}
if (embedded) window.addEventListener("focus", focusEmbeddedInput);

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

function applyPlatformAppearance() {
  const theme = platformTheme();
  applyTheme(theme);
  userActions.setSearchColors({
    matchBackground: theme.selectionBackground,
    matchOverviewRuler: theme.selectionBackground,
    activeMatchBorder: theme.cursor,
    activeMatchColorOverviewRuler: theme.cursor,
  });
}

let hostPalette = false;
const announceAppearance = receiveResourceAppearance("terminal", terminalId, (theme, searchColors) => {
  if (!theme) return;
  hostPalette = true;
  applyTheme(theme);
  userActions.setSearchColors(searchColors);
});
applyPlatformAppearance();
platformDark.addEventListener("change", () => {
  if (!hostPalette) applyPlatformAppearance();
});

// 嵌入时由工作台的终端行菜单发起；沿用本页唯一的连接、搜索与快照逻辑。
window.addEventListener("message", event => {
  if (!embedded || event.source !== window.parent || event.origin !== window.location.origin
    || event.data?.terminalId !== terminalId) return;
  if (event.data.type !== "backyard.terminal.action") return;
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
      if (snapshot.status !== "running") connection.desiredAttached = false;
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
