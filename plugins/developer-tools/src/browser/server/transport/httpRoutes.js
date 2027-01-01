import { networkRevision } from "../resources/browserNetwork.js";
import http from "node:http";
import { open } from "node:fs/promises";
import { pipeline } from "node:stream/promises";
import { verifyRuntimeControlToken } from "@backyard/plugin-sdk/control";
import { createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { BrowserTransportGrantRejected } from "../browserManager.js";
import { websiteFill } from "../resources/websiteFill.js";
import { SCREENSHOT_RETENTION_MS } from "../browserStateStore.js";
import { activityFacts, isAgentRequest, normalizePathname, requestWorkspace } from "./requestContext.js";

function sendJson(response, status, data) {
  const body = JSON.stringify(data);
  response.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET,POST,PATCH,DELETE,OPTIONS",
    "access-control-allow-headers": "content-type,x-backyard-workspace-id",
  });
  response.end(body);
}

function notFound(response) {
  sendJson(response, 404, { error: "not_found" });
}

async function sendDownload(logger, response, file, { browserId, artifactId, kind, mediaType = "application/octet-stream" }) {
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

function assertAgentAccessAllowed(request, browser) {
  if (isAgentRequest(request)) {
    browser.assertAgentAccessAllowed();
  }
}

function requestActor(request) {
  const actor = String(request.headers["x-backyard-actor"] || "").trim();
  return actor || "user:http";
}

function runHttpOperation(request, ...args) {
  const revision = normalizePathname(request).url.searchParams.get("network_revision");
  return networkRevision.run(revision, executeHttpOperation, request, ...args);
}

async function executeHttpOperation(request, browser, action, callback, { visible = true, queued = true, target } = {}) {
  try {
    if (!["close", "delete"].includes(action)) {
      browser.assertPublicAccess();
      browser.assertReconciled();
    }
    assertAgentAccessAllowed(request, browser);
    // 模型按不可复用的 Page 身份定位。在同一次准入中冻结代次与对象，不按焦点补页。
    const targeted = target && (isAgentRequest(request) || browser.persistent || target.tab_id !== undefined || target.runtime_generation !== undefined);
    const generation = isAgentRequest(request) || !browser.persistent
      ? target?.runtime_generation ?? browser.chromiumInstanceGeneration : target?.runtime_generation;
    const entry = targeted ? browser.requireTab(target.tab_id, generation) : undefined;
    const execute = () => {
      assertAgentAccessAllowed(request, browser);
      if (entry && browser.requireTab(entry.pageId, generation) !== entry) {
        throw Object.assign(new Error("原标签页已被替换，请重新选择"), { code: "browser_tab_stale", statusCode: 409 });
      }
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
    if (isAgentRequest(request) && observedPageId && action !== "navigate:close_tab") {
      // 全局快照仍归资源 owner；模型另取本次目标标签的观察，不能用其他标签的弹窗代替。
      const observed = entry ?? browser.pageEntries.get(observedPageId);
      if (!observed) return { ...result, browser: snapshot };
      const { pageId: page_id, title, url, pendingDialog: dialog, pendingFileChooser } = observed;
      const pending_dialog = dialog ? { type: dialog.type, message: dialog.message, defaultValue: dialog.defaultValue } : null;
      const pending_file_chooser = Boolean(pendingFileChooser);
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

function requireOwner(request) {
  if (request.headers["x-backyard-resource-owner"] !== "workspace-browser") {
    const error = new Error("Browser 管理命令必须经 Workspace Browser owner");
    error.statusCode = 403;
    throw error;
  }
}

export function createBrowserHttpServer({ plugin, manager, workspaceId, workspaceLogger, observations }) {
  const readJson = createJsonRequestReader(workspaceLogger);
  return http.createServer(async (request, response) => {
    response.setHeader("access-control-allow-origin", "*");
    response.setHeader("access-control-allow-methods", "GET,POST,PATCH,DELETE,OPTIONS");
    response.setHeader("access-control-allow-headers", "content-type,x-backyard-workspace-id");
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
      if (businessPath === "/api/browsers/website-fill" && request.method === "GET"
          && request.headers["x-backyard-resource-owner"] === "gateway-website-fill") {
        const isolated = [...manager.browsersById.values()].some(browser => browser.privateViewer);
        sendJson(response, 200, { data: { isolated } });
        return;
      }
      const fill = businessPath.match(/^\/api\/browsers\/(browser_[0-9a-f]{32})\/website-fill$/);
      if (fill && request.method === "POST" && request.headers["x-backyard-resource-owner"] === "gateway-website-fill") {
        const browser = manager.get(fill[1]);
        const payload = await readJson(request);
        const data = await websiteFill(browser, payload);
        sendJson(response, 200, { data });
        return;
      }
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

      if (request.method === "POST" && ["/api/browsers", "/api/browsers/network-v1"].includes(businessPath)) {
        const payload = await readJson(request);
        if ((businessPath === "/api/browsers/network-v1") !== Boolean(payload.network)) {
          throw new Error("浏览器创建入口与网络选择不符");
        }
        const browser = await manager.create({
          workspaceId: payload.workspace_id,
          browserId: payload.browser_id,
          ownerRevision: payload.owner_revision,
          title: payload.title,
          persistent: payload.persistent === true,
          network: payload.network,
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
        await sendDownload(workspaceLogger, response, manager.download(downloadMatch[1], downloadMatch[2]), {
          browserId: downloadMatch[1], artifactId: downloadMatch[2], kind: "download",
        });
        return;
      }

      const screenshotMatch = businessPath.match(/^\/api\/browsers\/([^/]+)\/screenshots\/([^/]+)$/);
      if (request.method === "GET" && screenshotMatch) {
        await sendDownload(
          workspaceLogger, response,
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
          await manager.syncOwnerRevision(browserId, payload.owner_revision, {
            forStop: payload.for_stop, forDelete: payload.for_delete === true,
          });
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
            networkRevision: url.searchParams.get("network_revision"),
            ownerRevision: payload.owner_revision,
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
                  return browser.closePage(payload.tab_id);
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
}
