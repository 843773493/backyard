import { verifyRuntimeControlToken } from "@boxteam/plugin-sdk/control";
import { createRuntimeLogger } from "@boxteam/plugin-sdk/logging";
import { createJsonRequestReader } from "@boxteam/plugin-sdk/http";
import { createPluginRuntimeManagement } from "@boxteam/plugin-sdk/runtime";
import { closeHttpServer } from "@boxteam/plugin-sdk/http";

import http from "node:http";
import { randomUUID } from "node:crypto";
import { open } from "node:fs/promises";
import { pipeline } from "node:stream/promises";
import { stripVTControlCharacters } from "node:util";
import { createWebSocketStream, WebSocket, WebSocketServer } from "ws";
import { BrowserFrameFlow } from "./transport/browserFrameFlow.js";
import {
  BrowserManager,
  BrowserTransportGrantRejected,
  resolveRequiredWorkspaceRoot,
} from "./browserManager.js";
import { validateWorkspaceId } from "./workspaceIdentity.js";
import { SCREENSHOT_RETENTION_MS } from "./browserStateStore.js";
import { LatestPointerMoveDispatcher } from "./operations/latestPointerMoveDispatcher.js";
import { encodeBinaryFrame, encodeServerMessage, parseClientMessage } from "./transport/protocol.js";

const logger = createRuntimeLogger("browser", "browser.backend");

const DEFAULT_HOST = "127.0.0.1";
function parseArgs(argv) {
  const args = new Map();
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (!arg.startsWith("--")) {
      continue;
    }
    const key = arg.slice(2);
    const value = argv[index + 1]?.startsWith("--") ? "true" : argv[index + 1];
    args.set(key, value ?? "true");
    if (value && value !== "true") {
      index += 1;
    }
  }
  return args;
}

function sendJson(response, status, data) {
  const body = JSON.stringify(data);
  response.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET,POST,PATCH,DELETE,OPTIONS",
    "access-control-allow-headers": "content-type,x-boxteam-workspace-id",
  });
  response.end(body);
}

function normalizePathname(request) {
  const url = new URL(request.url || "/", "http://127.0.0.1");
  return { url, pathname: decodeURIComponent(url.pathname) };
}

function notFound(response) {
  sendJson(response, 404, { error: "not_found" });
}

async function sendDownload(response, file, { browserId, artifactId, kind, mediaType = "application/octet-stream" }) {
  let handle;
  let stage = "open";
  let failure = null;
  const artifactFailure = (cause, failedStage) => {
    logger.error("[browser-backend] 读取浏览器产物失败", {
      browser_id: browserId, artifact_id: artifactId, kind, stage: failedStage, path: file.path,
    }, cause);
    const missing = ["open", "retention"].includes(failedStage) && cause.code === "ENOENT";
    const error = new Error(
      `读取浏览器产物失败: browser_id=${browserId}, artifact_id=${artifactId}, kind=${kind}, stage=${failedStage}, code=${cause.code || "unknown"}`,
      { cause },
    );
    error.code = missing ? "browser_artifact_not_found" : cause.code;
    error.statusCode = missing ? 404 : 500;
    return error;
  };
  try {
    handle = await open(file.path, "r");
    stage = "stat";
    const fileStat = await handle.stat();
    if (!fileStat.isFile()) {
      throw Object.assign(new Error("浏览器产物不是普通文件"), { code: fileStat.isDirectory() ? "EISDIR" : "EINVAL" });
    }
    if (kind === "screenshot" && fileStat.mtimeMs <= Date.now() - SCREENSHOT_RETENTION_MS) {
      stage = "retention";
      throw Object.assign(new Error("截图已过期"), { code: "ENOENT" });
    }
    const headers = {
      "content-type": mediaType,
      "content-length": fileStat.size,
      "access-control-allow-origin": "*",
    };
    if (typeof file.filename === "string" && file.filename) {
      headers["content-disposition"] =
        `attachment; filename*=UTF-8''${encodeURIComponent(file.filename)}`;
    }
    response.writeHead(200, headers);
    stage = "stream";
    await pipeline(handle.createReadStream({ autoClose: false }), response);
  } catch (cause) {
    failure = artifactFailure(cause, stage);
  } finally {
    if (handle) {
      try {
        await handle.close();
      } catch (cause) {
        const cleanup = artifactFailure(cause, "close");
        if (failure) failure.cause = new AggregateError([failure.cause, cause], "产物读取及关闭失败", { cause: failure.cause });
        else failure = cleanup;
      }
    }
  }
  if (failure) throw failure;
}

function parsePositiveInt(value, fieldName) {
  const numberValue = Number(value);
  if (!Number.isInteger(numberValue) || numberValue <= 0) {
    throw new Error(`${fieldName} 必须是正整数`);
  }
  return numberValue;
}

function isAgentRequest(request) {
  return String(request.headers["x-boxteam-actor"] || "").startsWith("agent");
}

function assertAgentAccessAllowed(request, browser) {
  if (isAgentRequest(request)) {
    browser.assertAgentAccessAllowed();
  }
}

function requestActor(request) {
  const actor = String(request.headers["x-boxteam-actor"] || "").trim();
  return actor || "user:http";
}

const activityActions = new Set([
  "read", "navigate:url", "navigate:reload", "navigate:back", "navigate:forward",
  "navigate:new_tab", "navigate:activate_tab", "navigate:close_tab", "click", "hover", "type", "drag",
  "dialog", "screenshot", "run", "open-html", "recording", "agent-lock", "start", "close", "delete",
  "capture-screenshot", "selectElement", "selectFiles", "command:goto", "command:reload",
  "command:back", "command:forward", "command:newPage", "command:activatePage", "command:closePage",
]);

function activityFacts(browser, action, entry, request) {
  if (!browser.persistent || !activityActions.has(action)) return undefined;
  let source = { kind: "user" };
  if (request && isAgentRequest(request)) {
    const raw = request.headers["x-boxteam-browser-activity"];
    if (typeof raw !== "string" || raw.length > 2048) throw new Error("持久 Browser 操作缺少实际 Agent 执行身份");
    const facts = JSON.parse(Buffer.from(raw, "base64url").toString());
    source = { kind: "agent" };
    for (const key of ["agent_id", "execution_id", "session_id", "thread_id"]) {
      if (typeof facts[key] !== "string" || !facts[key] || facts[key].length > 256) {
        throw new Error("持久 Browser Agent 执行身份不完整");
      }
      source[key] = facts[key];
    }
  }
  return { action, source, pageId: entry?.pageId, generation: browser.chromiumInstanceGeneration };
}

async function runHttpOperation(request, browser, action, callback, { visible = true, queued = true, target } = {}) {
  try {
    if (!["close", "delete"].includes(action)) browser.assertReconciled();
    assertAgentAccessAllowed(request, browser);
    const entry = browser.persistent && target ? browser.requireTab(target.tab_id, target.runtime_generation) : undefined;
    const execute = () => {
      if (entry) browser.requireTab(entry.pageId, target.runtime_generation);
      return callback(entry);
    };
    const actor = requestActor(request);
    const activity = activityFacts(browser, action, entry, request);
    let result;
    if (queued) {
      result = await browser.enqueueOperation({ actor, action, visible, activity }, execute);
    } else if (activity) {
      const operation = browser.operationQueue.createOperation({ actor, action, visible: false });
      await browser.operationQueue.beginActivity(operation, activity);
      try {
        result = await execute();
      } catch (error) {
        await browser.operationQueue.finish({ ...operation, status: "failed", completed_at: new Date().toISOString() }, false,
          browser.snapshot().reconciliation_status === "verified" ? "failed" : "unknown");
        throw error;
      }
      await browser.operationQueue.finish({ ...operation, status: "completed", completed_at: new Date().toISOString() }, false);
    } else {
      result = await execute();
    }
    const snapshot = browser.snapshot();
    const observedPageId = entry?.pageId ?? result?.created_page_id;
    if (isAgentRequest(request) && browser.persistent && observedPageId && action !== "navigate:close_tab") {
      // 全局快照仍归资源 owner；模型另取本次目标标签的观察，不能用其他标签的弹窗代替。
      const { page_id, title, url, pending_dialog, pending_file_chooser } = browser.viewSnapshot(snapshot, observedPageId);
      return { ...result, browser: snapshot, page_observation: { page_id, title, url, pending_dialog, pending_file_chooser } };
    }
    return { ...result, browser: snapshot };
  } catch (error) {
    error.browser = browser.snapshot();
    // 执行前策略拒绝或队列结清失败均有正式回执；连接断开没有此声明。
    error.operationOutcome = "failed";
    throw error;
  }
}

function requestWorkspace(request, url, mountedId) {
  const header = request.headers["x-boxteam-workspace-id"];
  const queries = url.searchParams.getAll("workspace_id");
  if (Array.isArray(header) || queries.length > 1 || (header && queries[0] && header !== queries[0])) {
    const error = new Error("Browser workspace_id 请求载体冲突");
    error.statusCode = 400;
    throw error;
  }
  const selected = header ?? queries[0];
  try { validateWorkspaceId(selected); } catch (error) { error.statusCode = 400; throw error; }
  if (selected !== mountedId) {
    const error = new Error("Browser 工作区 UUID 未挂载");
    error.statusCode = 404;
    throw error;
  }
}

function requireOwner(request) {
  if (request.headers["x-boxteam-resource-owner"] !== "workspace-browser") {
    const error = new Error("Browser 管理命令必须经 Workspace Browser owner");
    error.statusCode = 403;
    throw error;
  }
}

function wsClient(socket) {
  const frameFlow = new BrowserFrameFlow({
    socket,
    encodeFrame: encodeBinaryFrame,
  });
  return {
    close(code, reason) { socket.close(code, reason); },
    participantId: `user_${randomUUID().replaceAll("-", "")}`,
    kind: "user",
    connectedAt: new Date().toISOString(),
    frameDeliveryPaused: false,
    sendJson(message) {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(encodeServerMessage(message));
      }
    },
    sendFrame(frame) {
      return !this.frameDeliveryPaused && frameFlow.offer(frame);
    },
    setFrameDeliveryPaused(paused) {
      this.frameDeliveryPaused = paused;
      frameFlow.discardPending();
    },
    acknowledgedFrame(frameId) { return frameFlow.acknowledgedFrame(frameId); },
    acknowledgeFrame(frameId, metrics) {
      return frameFlow.acknowledge(frameId, metrics);
    },
    resetFrameFlow() {
      frameFlow.reset();
    },
    closeFrameFlow() {
      frameFlow.close();
    },
    frameFlowSnapshot() {
      return frameFlow.snapshot();
    },
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const host = DEFAULT_HOST;
  const workspaceRoot = resolveRequiredWorkspaceRoot(args);
  const plugin = createPluginRuntimeManagement({
    service: "browser",
    logger,
    readJson: createJsonRequestReader(logger),
    shutdown: () => shutdown("browser_plugin_control", 0),
  });
  const { port, identity } = plugin;
  const workspaceId = validateWorkspaceId(identity.workspace_id);
  const workspaceLogger = logger.withContext({ workspace_id: workspaceId });
  const readJson = createJsonRequestReader(workspaceLogger);
  const manager = new BrowserManager({ workspaceRoot, workspaceId });
  await manager.init();
  const observations = new Set();
  manager.startArtifactPrune();
  manager.startResourceGovernor({
    policy: {
      ...(process.env.BOXTEAM_BROWSER_IDLE_FREEZE_MS
        ? { idleFreezeMs: parsePositiveInt(process.env.BOXTEAM_BROWSER_IDLE_FREEZE_MS, "BOXTEAM_BROWSER_IDLE_FREEZE_MS") }
        : {}),
    },
  });

  const server = http.createServer(async (request, response) => {
    response.setHeader("access-control-allow-origin", "*");
    response.setHeader("access-control-allow-methods", "GET,POST,PATCH,DELETE,OPTIONS");
    response.setHeader("access-control-allow-headers", "content-type,x-boxteam-workspace-id");
    if (request.method === "OPTIONS") {
      response.writeHead(204);
      response.end();
      return;
    }

    try {
      const { url, pathname } = normalizePathname(request);
      if (await plugin.handleRequest(request, response, pathname)) return;
      if (request.method === "GET" && pathname === "/health") {
        sendJson(response, 200, {
          ok: true,
          process_id: process.pid,
          workspace_id: workspaceId,
          browser_count: manager.browsersById.size,
          browser_runtime: manager.runtimePool.snapshot(),
          resource_governor: manager.resourceGovernorSnapshot(),
        });
        return;
      }

      if (pathname !== "/services/http/api/browsers"
        && !pathname.startsWith("/services/http/api/browsers/")) {
        notFound(response);
        return;
      }
      const businessPath = pathname.slice("/services/http".length);
      verifyRuntimeControlToken(request.headers["x-local-token"], plugin.token);
      requestWorkspace(request, url, workspaceId);
      const artifactRequest = /^\/api\/browsers\/[^/]+\/(downloads|screenshots)\/[^/]+$/.test(businessPath);
      if (!artifactRequest) requireOwner(request);
      if (request.method === "GET" && businessPath === "/api/browsers/events") {
        const close = manager.observe(response);
        observations.add(close);
        response.once("close", () => observations.delete(close));
        return;
      }

      if (request.method === "GET" && businessPath === "/api/browsers") {
        sendJson(response, 200, {
          data: manager.list(url.searchParams.getAll("resource_id")),
        });
        return;
      }

      if (request.method === "POST" && businessPath === "/api/browsers") {
        const payload = await readJson(request);
        const browser = await manager.create({
          workspaceId: payload.workspace_id,
          browserId: payload.browser_id,
          ownerRevision: payload.owner_revision,
          title: payload.title,
          persistent: payload.persistent === true,
          url: payload.url,
          viewport: payload.viewport,
          deviceProfile: payload.device_profile,
          deviceOrientation: payload.device_orientation,
        });
        sendJson(response, 200, { data: browser });
        return;
      }

      const downloadMatch = businessPath.match(/^\/api\/browsers\/([^/]+)\/downloads\/([^/]+)$/);
      if (request.method === "GET" && downloadMatch) {
        await sendDownload(response, manager.download(downloadMatch[1], downloadMatch[2]), {
          browserId: downloadMatch[1], artifactId: downloadMatch[2], kind: "download",
        });
        return;
      }

      const screenshotMatch = businessPath.match(/^\/api\/browsers\/([^/]+)\/screenshots\/([^/]+)$/);
      if (request.method === "GET" && screenshotMatch) {
        await sendDownload(
          response,
          manager.screenshot(screenshotMatch[1], screenshotMatch[2]),
          { browserId: screenshotMatch[1], artifactId: screenshotMatch[2], kind: "screenshot", mediaType: "image/png" },
        );
        return;
      }

      const browserMatch = businessPath.match(/^\/api\/browsers\/([^/]+)(?:\/([^/]+))?$/);
      if (browserMatch) {
        const browserId = browserMatch[1];
        const action = browserMatch[2] || "";

        if (request.method === "GET" && !action) {
          sendJson(response, 200, { data: manager.get(browserId).snapshot() });
          return;
        }
        if (request.method === "POST" && action === "start") {
          const browser = manager.get(browserId);
          sendJson(response, 200, { data: await runHttpOperation(
            request, browser, action, () => manager.reopenPersistent(browserId), { queued: false },
          ) });
          return;
        }
        if (request.method === "POST" && action === "owner-revision") {
          const payload = await readJson(request);
          if (typeof payload.for_stop !== "boolean") {
            const error = new Error("Browser owner revision必须明确for_stop意图");
            error.statusCode = 400;
            throw error;
          }
          await manager.syncOwnerRevision(browserId, payload.owner_revision, { forStop: payload.for_stop });
          sendJson(response, 200, { data: manager.get(browserId).snapshot() });
          return;
        }
        if (request.method === "POST" && action === "cancel-creation") {
          const payload = await readJson(request);
          sendJson(response, 200, { data: await manager.cancelCreation(browserId, payload.owner_revision) });
          return;
        }
        if (request.method === "POST" && action === "transport-grant") {
          const payload = await readJson(request);
          sendJson(response, 200, { data: manager.issueTransportGrant(browserId, {
            ownerRevision: payload.owner_revision, association: payload.association,
          }) });
          return;
        }

        if (request.method === "POST" && action === "recording") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          const { command, max_bytes } = payload;
          if (isAgentRequest(request)) throw new Error("录制仅供工作区用户操作");
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, action, entry => browser.controlRecording(command, max_bytes, entry), { visible: false, target: command === "start" ? payload : undefined }),
          });
          return;
        }
        if (request.method === "POST" && action === "open-html") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          if (isAgentRequest(request)) throw new Error("工作区 HTML 预览仅供用户操作");
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, action, entry => browser.openHtml(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "GET" && action === "read") {
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(
              request,
              browser,
              "read",
              entry => browser.readSummary(undefined, entry),
              { visible: false, target: Object.fromEntries(url.searchParams) },
            ),
          });
          return;
        }

        if (request.method === "PATCH" && action === "agent-lock") {
          const payload = await readJson(request);
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "agent-lock",
              () => manager.setAgentAccessLocked(browserId, payload.locked, payload.owner_id), { queued: false }),
          });
          return;
        }

        if (request.method === "PATCH" && action === "resource-policy") {
          const payload = await readJson(request);
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "resource-policy",
              () => browser.setResourcePolicy(payload.policy), { queued: false }),
          });
          return;
        }

        if (request.method === "PATCH" && action === "device-profile") {
          const payload = await readJson(request);
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(
              request,
              browser,
              "device-profile",
              () => browser.setDeviceProfile(
                payload.profile_id || payload.device_profile,
                payload.orientation || payload.device_orientation,
              ),
            ),
          });
          return;
        }

        if (request.method === "POST" && action === "freeze") {
          const browser = manager.get(browserId);
          sendJson(response, 200, { data: await runHttpOperation(request, browser, "freeze",
            () => browser.freeze({ reason: "manual" }), { queued: false }) });
          return;
        }

        if (request.method === "POST" && action === "wake") {
          const browser = manager.get(browserId);
          sendJson(response, 200, { data: await runHttpOperation(request, browser, "wake",
            () => browser.wake({ reason: "manual" }), { queued: false }) });
          return;
        }

        if (request.method === "POST" && action === "discard") {
          const browser = manager.get(browserId);
          sendJson(response, 200, { data: await runHttpOperation(request, browser, "discard",
            () => browser.discard({ reason: "manual" }), { queued: false }) });
          return;
        }

        if (request.method === "POST" && action === "navigate") {
          const payload = await readJson(request);
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(
              request,
              browser,
              `navigate:${payload.type || "url"}`,
              entry => {
                const type = payload.type || "url";
                if (type === "new_tab") {
                  return browser.createPage(payload.url);
                }
                if (type === "activate_tab") {
                  return browser.persistent
                    ? browser.viewSnapshot(browser.snapshot(), entry.pageId) : browser.activatePage(payload.tab_id);
                }
                if (type === "close_tab") {
                  return browser.closePage(payload.tab_id, { agent: isAgentRequest(request) });
                }
                return browser.navigate(type, payload.url, entry);
              },
              { target: payload.type === "new_tab" ? undefined : payload },
            ),
          });
          return;
        }

        if (request.method === "POST" && action === "click") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "click", entry => browser.click(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "hover") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "hover", entry => browser.hover(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "type") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "type", entry => browser.typeInPage(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "drag") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "drag", entry => browser.drag(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "dialog") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "dialog", entry => browser.handleDialog(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "screenshot") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "screenshot", entry => browser.screenshot(payload, undefined, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "run") {
          const browser = manager.get(browserId);
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "run", entry => browser.runPlaywrightCode(payload, entry), { target: payload }),
          });
          return;
        }

        if (request.method === "POST" && action === "close") {
          const browser = manager.get(browserId);
          const options = isAgentRequest(request) ? { agentOwnerRevision: (await readJson(request)).owner_revision ?? null } : undefined;
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "close", () => manager.close(browserId, options), { queued: false }),
          });
          return;
        }

        if (request.method === "DELETE" && !action) {
          const browser = manager.get(browserId);
          sendJson(response, 200, {
            data: await runHttpOperation(request, browser, "delete", () => manager.delete(browserId), { queued: false }),
          });
          return;
        }
      }

      notFound(response);
    } catch (error) {
      if (response.headersSent || response.destroyed) {
        workspaceLogger.error("[browser-backend] 响应开始后传输失败", error);
        response.destroy(error);
        return;
      }
      if (error instanceof BrowserTransportGrantRejected) {
        sendJson(response, 409, {
          error: error.message,
          code: error.code,
          operation_outcome: error.operationOutcome,
          browser: error.browser,
        });
        return;
      }
      const message = error instanceof Error ? error.message : String(error);
      const status = error?.statusCode || (message.startsWith("浏览器页面不存在")
        ? 404
        : message.startsWith("浏览器下载不存在")
          ? 404
        : error?.code === "browser_artifact_not_found"
          ? 404
        : error?.code === "browser_stale_element_ref"
          ? 409
        : [
            "browser_resource_protected",
            "browser_resource_protected_during_transition",
            "browser_must_be_frozen_before_discard",
            "browser_workspace_logical_limit_exceeded",
            "browser_closing",
            "browser_checkpoint_index_changed_externally",
          ].includes(error?.code)
          ? 409
        : error?.code === "browser_checkpoint_too_large"
          ? 413
        : error?.code === "browser_checkpoint_workspace_quota_exceeded"
          ? 507
        : error?.code === "browser_creation_paused_memory_pressure"
          ? 503
        : error?.code === "browser_agent_access_locked"
          ? 423
        : error?.code === "browser_agent_lock_owned_by_another_user"
            ? 423
          : error?.code === "browser_tool_timeout"
            ? 408
          : 500);
      sendJson(response, status, {
        error: message,
        ...(error?.creationReceipt ? { creation_receipt: error.creationReceipt } : {}),
        ...(Number.isSafeInteger(error?.limit) ? { limit: error.limit } : {}),
        ...(error?.browser ? { browser: error.browser, operation_outcome: error.operationOutcome } : {}),
        ...(error?.code
          ? { code: error.code }
          : message.startsWith("浏览器页面不存在")
            ? {
                code: "browser_page_not_found",
                retryable: true,
                recovery: "list_or_open_browser_page",
              }
            : {}),
        ...(error?.code === "browser_tool_timeout"
          ? {
              retryable: error.retryable === true,
              recovery: error.recovery || "page_reset",
              timeout_ms: error.timeout_ms,
              ...(error.recovery_error ? { recovery_error: error.recovery_error } : {}),
            }
          : {}),
        ...(error?.code === "browser_creation_paused_memory_pressure"
          ? { retryable: error.retryable, recovery: error.recovery }
          : {}),
      });
    }
  });

  const wss = new WebSocketServer({ noServer: true });
  server.on("upgrade", (request, socket, head) => {
    try {
      const { url, pathname } = normalizePathname(request);
      if (pathname !== "/services/socket/browser") throw Object.assign(new Error("未知 Browser WebSocket 路径"), { statusCode: 404 });
      if (request.headers["x-local-token"] !== plugin.token) throw Object.assign(new Error("Browser 插件连接凭据无效"), { statusCode: 403 });
      requestWorkspace(request, url, workspaceId);
      wss.handleUpgrade(request, socket, head, (connection) => wss.emit("connection", connection, request));
    } catch (error) {
      const status = error.statusCode ?? 500;
      const body = error.message;
      socket.end(`HTTP/1.1 ${status} Browser Service Rejected\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: ${Buffer.byteLength(body)}\r\nConnection: close\r\n\r\n${body}`);
    }
  });
  wss.on("connection", (socket, request) => {
    const client = wsClient(socket);
    const url = new URL(request.url, "http://127.0.0.1");
    try {
      requestWorkspace(request, url, workspaceId);
    } catch (error) {
      client.sendJson({ type: "error", message: error.message });
      socket.close(1008, error.message.slice(0, 120));
      return;
    }
    if (url.searchParams.get("presentation") === "native") {
      // 和网页 attach 消费同一份后端一次性授权，并登记到同一撤权集合。
      const deadline = setTimeout(() => socket.close(1008, "Browser attach required"), 5000);
      socket.once("close", () => clearTimeout(deadline));
      socket.once("message", raw => {
        clearTimeout(deadline);
        try {
          const message = parseClientMessage(raw);
          if (message.type !== "attach") throw new Error("完整窗口必须先附着已授权的资源");
          const browser = manager.get(message.browserId);
          const grant = manager.consumeTransportGrant(browser.id, message.grantToken);
          if (!browser.persistent || !browser.nativeWindow || browser.status !== "running" || browser.closingRequested) {
            throw new Error("完整窗口不在运行状态");
          }
          browser.transports.set(client, grant);
          socket.once("close", () => browser.transports.delete(client));
          browser.assertTransport(client);
          const wire = browser.nativeWindow.connect();
          const stream = createWebSocketStream(socket);
          wire.on("error", () => socket.close(1011, "Native display connection failed"));
          wire.on("close", () => socket.close(1011, "Native display disconnected"));
          stream.on("error", () => wire.destroy());
          stream.on("close", () => wire.destroy());
          wire.pipe(stream).pipe(wire);
        } catch (error) {
          logger.warn("完整窗口附着被拒绝", { workspace_id: workspaceId, reason: error.message });
          socket.close(1008, "Native browser attach rejected");
        }
      });
      return;
    }
    let attachedBrowser = null;
    let queued = Promise.resolve();
    let savingScreenshot = false;

    // 撤销后的事件只丢弃旧连接输出；输入仍由 assertTransport 明确拒绝。
    const canSend = () => attachedBrowser?.transportAuthorized(client) === true;
    const connectionState = (state) => ({
      ...Object.fromEntries(Object.entries(attachedBrowser?.viewSnapshot(state, client.pageId, client.runtimeGeneration) ?? state)
        .filter(([key]) => key !== "recent_activity")),
      controls_viewport: attachedBrowser?.viewportController() === client,
    });
    const onFrame = (frame) => {
      if (canSend() && (!attachedBrowser.persistent || frame.pageId === client.pageId)) client.sendFrame(frame);
    };
    const onState = (state) => {
      if (canSend()) client.sendJson({ type: "state", browserId: state.browser_id, state: connectionState(state) });
    };
    const onParticipantPointer = (pointer) => {
      if (canSend() && pointer.participantId !== client.participantId
        && (!attachedBrowser.persistent || pointer.pageId === client.pageId)) {
        client.sendJson({
          type: "participantPointer",
          browserId: attachedBrowser?.id,
          pointer,
        });
      }
    };

    async function detach(sendDetached) {
      if (!attachedBrowser) {
        client.resetFrameFlow();
        return;
      }
      const browser = attachedBrowser;
      attachedBrowser = null;
      browser.off("frame", onFrame);
      browser.off("state", onState);
      browser.off("participant-pointer", onParticipantPointer);
      client.resetFrameFlow();
      const state = await browser.detachClient(client);
      if (sendDetached) {
        client.sendJson({ type: "detached", browserId: browser.id, state });
      }
    }

    async function runUserOperation(
      message, action, callback, { visible = true, interactive = false, scoped = true } = {},
    ) {
      const browser = attachedBrowser;
      if (!browser || message.browserId !== browser.id) throw new Error("Browser 消息与已授权连接不一致");
      browser.assertTransport(client);
      const operation = {
        actor: `user:${client.participantId}`, action, visible,
        transportOwnerRevision: browser.transports.get(client).transportOwnerRevision,
      };
      const generation = message.runtimeGeneration;
      const targetId = message.targetTabId;
      const entry = browser.persistent && scoped ? browser.requireTab(targetId, generation) : undefined;
      operation.activity = activityFacts(browser, action, entry);
      const dispatch = () => {
        if (entry) browser.requireTab(entry.pageId, generation);
        return callback(entry);
      };
      const result = interactive
        ? await browser.runInteractiveOperation(operation, dispatch)
        : await browser.enqueueOperation(operation, dispatch);
      browser.assertTransport(client);
      if (message.clientOperationId) {
        client.sendJson({
          type: "operationAck", browserId: browser.id,
          clientOperationId: message.clientOperationId, operation: result.operation,
        });
      }
      return result;
    }

    async function handleMessage(message, displayFrame = null) {
      if (message.type === "attach") {
        await detach(false);
        const browser = manager.get(message.browserId);
        const grant = manager.consumeTransportGrant(browser.id, message.grantToken);
        if (message.participantId) client.participantId = message.participantId;
        browser.transports.set(client, grant);
        attachedBrowser = browser;
        browser.assertTransport(client);
        browser.on("state", onState);
        browser.on("participant-pointer", onParticipantPointer);
        const output = await browser.runInteractiveOperation({
          actor: `user:${client.participantId}`, action: "attach", transportOwnerRevision: grant.transportOwnerRevision,
        }, () => browser.attachClient(client, url.searchParams.get("tab_id"), url.searchParams.get("runtime_generation")));
        browser.assertTransport(client);
        client.sendJson({ type: "attached", browserId: browser.id, state: connectionState(output) });
        browser.on("frame", onFrame);
        await browser.sendCurrentFrame(client);
        return;
      }

      if (message.type === "detach") {
        await detach(true);
        return;
      }

      const browser = attachedBrowser;
      if (!browser || message.browserId !== browser.id) throw new Error("尚未授权此 Browser");
      browser.assertTransport(client);

      if (message.type === "pointer") {
        await runUserOperation(
          message,
          `pointer:${message.action}`,
          entry => browser.dispatchPointer(message, entry),
          { visible: false, interactive: true },
        );
        browser.emit("participant-pointer", {
          participantId: client.participantId,
          x: message.x,
          y: message.y,
          action: message.action,
          pageId: message.targetTabId,
        });
        return;
      }
      if (message.type === "key") {
        await runUserOperation(
          message,
          `key:${message.action}`,
          entry => browser.dispatchKey(message, entry),
          { visible: false, interactive: true },
        );
        return;
      }
      if (message.type === "paste") {
        await runUserOperation(
          message,
          "insertText",
          entry => browser.insertText(message.text, entry),
          { visible: false, interactive: true },
        );
        return;
      }
      if (message.type === "handleDialog") {
        await runUserOperation(message, "dialog", entry => browser.handleDialog({
            acceptModal: message.accept,
            promptText: message.promptText,
          }, entry));
        return;
      }
      if (message.type === "selectFiles") {
        await runUserOperation(
          message,
          "selectFiles",
          entry => browser.handleDialog({ filePayloads: message.files }, entry),
        );
        return;
      }
      if (message.type === "readClipboard") {
        const output = await runUserOperation(
          message,
          "readClipboard",
          entry => browser.readClipboardText(entry),
          { visible: false, interactive: true },
        );
        client.sendJson({
          type: "clipboardText",
          browserId: browser.id,
          text: output.result,
        });
        return;
      }
      if (message.type === "inspectElement" || message.type === "selectElement") {
        const output = await runUserOperation(
          message,
          message.type,
          entry => browser.inspectElement({
            x: Number(message.x),
            y: Number(message.y),
          }, entry),
          { visible: false, interactive: true },
        );
        const element = Object.hasOwn(output, "result")
          ? output.result
          : Object.fromEntries(
              Object.entries(output).filter(([key]) => !["operation", "operation_revision"].includes(key)),
            );
        client.sendJson({
          type: message.type === "selectElement" ? "elementSelected" : "elementHovered",
          browserId: browser.id,
          mode: message.mode === "rich" ? "rich" : "basic",
          clientOperationId: message.clientOperationId,
          element,
        });
        return;
      }
      if (message.type === "viewport") {
        await runUserOperation(message, "viewport", () => browser.setViewport(
            parsePositiveInt(message.width, "width"),
            parsePositiveInt(message.height, "height"),
            client,
          ));
        return;
      }
      if (message.type === "viewportPresentation") {
        await runUserOperation(message, "viewport-presentation",
          () => browser.changeViewportPresentation(client, message), { visible: false });
        return;
      }
      if (message.type === "deviceProfile") {
        await runUserOperation(
          message,
          "device-profile",
          () => browser.setDeviceProfile(message.profileId, message.orientation, client),
        );
        return;
      }
      if (message.type === "deviceSettings") {
        await runUserOperation(
          message,
          "device-settings",
          () => browser.setDeviceSettings(message.settings || {}, { client }),
        );
        return;
      }
      if (message.type === "saveDevicePreset") {
        await runUserOperation(
          message,
          "save-device-preset",
          () => browser.saveDevicePreset(message.name),
          { visible: false, interactive: true },
        );
        return;
      }
      if (message.type === "debugSnapshot") {
        const output = await runUserOperation(
          message,
          "debug-snapshot",
          entry => browser.debugSnapshot(entry),
          { visible: false, interactive: true },
        );
        const data = Object.hasOwn(output, "result")
          ? output.result
          : Object.fromEntries(
              Object.entries(output).filter(([key]) => !["operation", "operation_revision"].includes(key)),
            );
        client.sendJson({
          type: "debugSnapshot",
          browserId: browser.id,
          data,
        });
        return;
      }
      if (message.type === "captureScreenshot") {
        const output = await runUserOperation(
          message,
          "capture-screenshot",
          async entry => ({ result: await browser.saveDisplayScreenshot(displayFrame, entry) }),
          { visible: false, interactive: true },
        );
        client.sendJson({
          type: "screenshotResult",
          browserId: browser.id,
          capture: output.result,
        });
        return;
      }
      if (message.type === "command") {
        const state = await runUserOperation(message, `command:${message.name}`, async entry => {
          if (message.name === "stop") {
            return browser.stopLoading(entry);
          }
          if (message.name === "newPage") {
            const result = await browser.createPage(message.url);
            if (browser.persistent) await browser.selectClientPage(client, result.created_page_id, browser.chromiumInstanceGeneration);
            return result;
          }
          if (message.name === "activatePage") {
            return browser.persistent ? browser.selectClientPage(client, entry.pageId, message.runtimeGeneration) : browser.activatePage(message.pageId);
          }
          if (message.name === "closePage") {
            return browser.closePage(message.pageId);
          }
          if (message.name === "find") {
            return browser.findText(message.query, message.backwards === true, entry);
          }
          if (message.name === "clearNetwork") {
            return browser.clearNetworkRequests(entry);
          }
          return browser.navigate(message.name === "goto" ? "url" : message.name, message.url, entry);
        }, { scoped: message.name !== "newPage" });
        client.sendJson({ type: "commandResult", browserId: browser.id, output: "命令已完成", state: connectionState(state) });
        return;
      }
      throw new Error(`未知 WebSocket 消息类型: ${message.type}`);
    }

    function reportMessageError(message, error) {
      const detail = stripVTControlCharacters(
        error instanceof Error ? (error.stack || error.message) : String(error),
      );
      workspaceLogger.error(
        `[browser-backend] WebSocket 操作失败: browser_id=${attachedBrowser?.id || message.browserId || "unknown"} participant_id=${client.participantId} type=${message.type} command=${message.name || "-"}\n${detail}`,
      );
      const visibleMessage = (attachedBrowser && connectionState(attachedBrowser.snapshot()).navigation_error?.message)
        || (error instanceof Error ? error.message : String(error));
      client.sendJson({
        type: "error",
        message: visibleMessage,
        requestType: message.type,
        ...(message.clientOperationId ? { clientOperationId: message.clientOperationId } : {}),
        ...(error?.code ? { code: error.code } : {}),
      });
    }

    const pointerMoves = new LatestPointerMoveDispatcher(async (message) => {
      try {
        await handleMessage(message);
      } catch (error) {
        reportMessageError(message, error);
      }
    });

    function enqueueMessage(message) {
      queued = queued
        .then(() => pointerMoves.flush())
        .then(() => handleMessage(message))
        .catch((error) => reportMessageError(message, error));
    }

    socket.on("message", (raw) => {
      let message;
      try {
        message = parseClientMessage(raw);
      } catch (error) {
        client.sendJson({
          type: "error",
          message: error instanceof Error ? error.message : String(error),
        });
        return;
      }
      if (message.type === "frameAck") {
        if (!attachedBrowser || attachedBrowser.id !== message.browserId) {
          return;
        }
        try { attachedBrowser.assertTransport(client); } catch (error) { reportMessageError(message, error); return; }
        client.acknowledgeFrame(message.frameId, {
          decodeMs: message.decodeMs,
          drawMs: message.drawMs,
          displayed: message.displayed,
        });
        return;
      }
      // 画面订阅与ACK一样不排在导航等业务操作之后，隐藏时立即停止该连接交付。
      if (message.type === "frameSubscription") {
        if (!attachedBrowser || attachedBrowser.id !== message.browserId) {
          reportMessageError(message, new Error("尚未授权此 Browser"));
          return;
        }
        void attachedBrowser.setClientFrameDelivery(client, message.enabled)
          .catch((error) => reportMessageError(message, error));
        return;
      }
      if (message.type === "pointer"
        && message.action === "move"
        && !message.clientOperationId) {
        pointerMoves.offer(message);
        return;
      }
      if (message.type === "captureScreenshot") {
        const frame = client.acknowledgedFrame(message.frameId);
        if (!canSend() || !frame || frame.browserId !== message.browserId || frame.pageId !== message.pageId) {
          reportMessageError(message, new Error("未能确认所见画面，截图未保存"));
          return;
        }
        if (savingScreenshot) {
          reportMessageError(message, new Error("已有截图正在保存"));
          return;
        }
        savingScreenshot = true;
        void handleMessage(message, frame)
          .catch(error => reportMessageError(message, error))
          .finally(() => { savingScreenshot = false; });
        return;
      }
      enqueueMessage(message);
    });

    socket.on("close", () => {
      pointerMoves.close();
      client.closeFrameFlow();
      void detach(false).catch((error) => {
        workspaceLogger.error(
          "[browser-backend] WebSocket 关闭时 detach 失败:",
          error instanceof Error ? (error.stack ?? error.message) : String(error),
        );
      });
    });
  });

  server.listen(port, host, () => {
    workspaceLogger.info(`[browser-backend] listening on http://${host}:${port}`);
    workspaceLogger.info(`[browser-backend] workspace ${workspaceRoot}`);
  });

  let shuttingDown = false;
  let hasFatalError = false;
  const shutdown = async (reason, exitCode, error = null) => {
    if (error) {
      hasFatalError = true;
      workspaceLogger.error(error);
    }
    if (shuttingDown) {
      return;
    }
    shuttingDown = true;
    for (const client of wss.clients) {
      client.close(1001, "browser manager shutting down");
    }
    try {
      await manager.shutdown(reason);
      for (const close of observations) close();
    } catch (shutdownError) {
      workspaceLogger.error(
        hasFatalError ? "[browser-backend] 致命错误后的关闭检查点失败:"
          : "[browser-backend] 关闭失败，保留原运行时与 HTTP 管理入口；核实原操作后再次发送关闭信号重试:",
        shutdownError,
      );
      if (!hasFatalError) {
        shuttingDown = false;
        return;
      }
    }
    // TODO：生产进程退出、同步阻塞与挂起操作终止仍须原 owner 核实。
    let finalExitCode = exitCode;
    try {
      wss.close();
      await closeHttpServer(server);
    } catch (transportError) {
      finalExitCode = 1;
      workspaceLogger.error("[browser-backend] transport 关闭失败", transportError);
    } finally {
      process.exit(hasFatalError ? 1 : finalExitCode);
    }
  };

  process.on("SIGINT", () => void shutdown("browser_manager_sigint", 130));
  process.on("SIGTERM", () => void shutdown("browser_manager_sigterm", 143));
  process.on("SIGHUP", () => void shutdown("browser_manager_sighup", 129));
  if (process.platform === "win32") {
    process.on("SIGBREAK", () => void shutdown("browser_manager_sigbreak", 143));
  }
  process.once("uncaughtException", (error) => {
    void shutdown("browser_manager_uncaught_exception", 1, error);
  });
  process.once("unhandledRejection", (reason) => {
    const error = reason instanceof Error ? reason : new Error(String(reason));
    void shutdown("browser_manager_unhandled_rejection", 1, error);
  });
}

await main();
