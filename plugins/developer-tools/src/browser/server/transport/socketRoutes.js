import { networkRevision } from "../resources/browserNetwork.js";
import { randomUUID } from "node:crypto";
import { stripVTControlCharacters } from "node:util";
import { createWebSocketStream, WebSocket, WebSocketServer } from "ws";
import { LatestPointerMoveDispatcher } from "../operations/latestPointerMoveDispatcher.js";
import { BrowserFrameFlow } from "./browserFrameFlow.js";
import { encodeBinaryFrame, encodeServerMessage, parseClientMessage } from "./protocol.js";
import { activityFacts, normalizePathname, requestWorkspace } from "./requestContext.js";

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

export function registerBrowserSocket(server, { plugin, manager, workspaceId, workspaceLogger }) {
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
          browser.transports.set(client, { ...grant, nativeToken: message.grantToken });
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
          workspaceLogger.warn("完整窗口附着被拒绝", { reason: error.message });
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
        transportGrant: browser.transports.get(client),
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
        const output = await networkRevision.run(grant.networkRevision, () => browser.runInteractiveOperation({
          actor: `user:${client.participantId}`, action: "attach", transportGrant: grant,
        }, () => browser.attachClient(client, url.searchParams.get("tab_id"), url.searchParams.get("runtime_generation"))));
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
  return wss;
}
