import { fromJson } from "@bufbuild/protobuf";
import { TerminalReadRequestSchema } from "@backyard/plugin-sdk/generated/backyard/terminal/v1/terminal_pb.js";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { verifyRuntimeControlToken } from "@backyard/plugin-sdk/control";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";
import { createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { closeHttpServer } from "@backyard/plugin-sdk/http";

import http from "node:http";
import { WebSocket, WebSocketServer } from "ws";
import { encodeTerminalServerMessage } from "@backyard/plugin-sdk/terminal-protocol";
import { parseTerminalClientMessage, rejectTerminalMessageType } from "./terminalInput.js";
import { TerminalManager } from "./terminalManager.js";
import { pluginWorkspace, validateWorkspaceId } from "@backyard/plugin-sdk/workspace";

const logger = createRuntimeLogger("terminal", "terminal.backend");

const WEBSOCKET_HIGH_WATERMARK_BYTES = 512 * 1024;

function sendJson(response, status, data) {
  const body = JSON.stringify(data);
  response.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}

function notFound(response) {
  sendJson(response, 404, { error: "not_found" });
}

function normalizePathname(request) {
  const url = new URL(request.url || "/", "http://127.0.0.1");
  return { url, pathname: decodeURIComponent(url.pathname) };
}

function parsePositiveInt(value, fieldName) {
  const numberValue = Number(value);
  if (!Number.isInteger(numberValue) || numberValue <= 0) {
    throw new Error(`${fieldName} 必须是正整数`);
  }
  return numberValue;
}

class WorkspaceAddressError extends Error {
  constructor(message, statusCode) {
    super(message);
    this.statusCode = statusCode;
  }
}

function requestWorkspaceId(request, url, mountedWorkspaceId) {
  const header = request.headers["x-backyard-workspace-id"];
  const queryValues = url.searchParams.getAll("workspace_id");
  if (queryValues.length > 1 || Array.isArray(header)) {
    throw new WorkspaceAddressError("workspace_id 必须是单一显式 UUID", 400);
  }
  const query = queryValues[0];
  if (header !== undefined && query !== undefined && header !== query) {
    throw new WorkspaceAddressError("workspace_id 头部与查询载体冲突", 400);
  }
  const selected = header ?? query;
  if (selected === undefined) {
    throw new WorkspaceAddressError("缺少显式 workspace_id", 400);
  }
  try {
    validateWorkspaceId(selected);
  } catch (error) {
    throw new WorkspaceAddressError(error.message, 400);
  }
  if (selected !== mountedWorkspaceId) {
    throw new WorkspaceAddressError(`未挂载的终端工作区 UUID: ${selected}`, 404);
  }
  return selected;
}

function wsClient(socket) {
  return {
    sendRaw(message) {
      if (socket.readyState !== WebSocket.OPEN) {
        return false;
      }
      if (socket.bufferedAmount > WEBSOCKET_HIGH_WATERMARK_BYTES) {
        return false;
      }
      socket.send(message);
      return true;
    },
    sendJson(message) {
      return this.sendRaw(encodeTerminalServerMessage(message));
    },
    close(code, reason) {
      socket.close(code, reason);
    },
  };
}

async function main() {
  const management = createPluginRuntimeManagement({
    service: "terminal",
    logger,
    readJson: createJsonRequestReader(logger),
    shutdown: () => shutdown("terminal_plugin_control", 0),
  });
  const { port, token, identity } = management;
  if (identity.package_id !== "backyard.developer-tools" || identity.plugin_id !== "terminal"
    || identity.instance_scope !== "workspace" || identity.workspace_id === null
    || identity.services.length !== 2
    || !identity.services.some((service) => service.service_id === "http" && service.protocol === "http")
    || !identity.services.some((service) => service.service_id === "socket" && service.protocol === "websocket")) {
    throw new Error("Terminal 插件实例身份或服务声明与固定工作区合同不符");
  }
  const workspace = await pluginWorkspace(identity);
  const { workspaceId } = workspace;
  const workspaceLogger = logger.withContext({ workspace_id: workspaceId });
  const readJson = createJsonRequestReader(workspaceLogger);
  const manager = new TerminalManager(workspace);
  await manager.init();
  const observations = new Set();

  const server = http.createServer(async (request, response) => {
    try {
      const { url, pathname } = normalizePathname(request);
      if (await management.handleRequest(request, response, pathname)) return;

      if (pathname !== "/services/http/api/terminals"
        && !pathname.startsWith("/services/http/api/terminals/")) {
        notFound(response);
        return;
      }
      const businessPath = pathname.slice("/services/http".length);
      verifyRuntimeControlToken(request.headers["x-local-token"], token);
      requestWorkspaceId(request, url, workspaceId);

      if (request.method === "GET" && businessPath === "/api/terminals/events") {
        const close = manager.observe(response);
        observations.add(close);
        response.once("close", () => observations.delete(close));
        return;
      }

      if (request.method === "GET" && businessPath === "/api/terminals") {
        const resourceIds = url.searchParams.getAll("resource_id");
        if (resourceIds.some(id => !id)) throw new WorkspaceAddressError("resource_id 不能为空", 400);
        sendJson(response, 200, {
          data: manager.list(resourceIds.length ? resourceIds : undefined),
        });
        return;
      }

      if (request.method === "POST" && businessPath === "/api/terminals") {
        const payload = await readJson(request);
        for (const field of ["session_id", "source_thread_id", "source_thread", "retention_scope", "thread_associations"]) {
          if (Object.hasOwn(payload, field)) {
            throw new WorkspaceAddressError(`Terminal 传输层不接受领域归属字段: ${field}`, 400);
          }
        }
        if (payload.workspace_id !== workspaceId) {
          throw new WorkspaceAddressError("workspace_id 请求载体与终端 owner 冲突", 400);
        }
        const terminal = await manager.create({
          workspaceId: payload.workspace_id,
          terminalId: payload.terminal_id,
          ownerRevision: payload.owner_revision,
          agentId: payload.agent_id,
          title: payload.title,
          cwd: payload.cwd,
          cols: payload.cols,
          rows: payload.rows,
          command: payload.command,
          args: payload.args,
          independent: payload.independent,
          managed: payload.managed,
        });
        sendJson(response, 200, { data: terminal });
        return;
      }

      const terminalMatch = businessPath.match(/^\/api\/terminals\/([^/]+)(?:\/([^/]+))?$/);
      if (terminalMatch) {
        const terminalId = terminalMatch[1];
        const action = terminalMatch[2] || "";

        if (request.method === "GET" && !action) {
          const terminal = manager.get(terminalId);
          if (terminal.independent) await terminal.refreshIndependent();
          sendJson(response, 200, { data: terminal.snapshot() });
          return;
        }

        if (request.method === "POST" && action === "owner-revision") {
          const payload = await readJson(request);
          if (typeof payload.for_stop !== "boolean") {
            const error = new Error("Terminal owner revision必须明确for_stop意图");
            error.statusCode = 400;
            throw error;
          }
          const retained = payload.retained_associations ?? [];
          if (!Array.isArray(retained) || retained.some(value => value !== null && typeof value !== "string")
            || (payload.for_stop && retained.length)) {
            const error = new Error("Terminal保留连接必须是owner确认的关联，停止时不得保留连接");
            error.statusCode = 400;
            throw error;
          }
          await manager.syncOwnerRevision(terminalId, payload.owner_revision, retained);
          sendJson(response, 200, { data: manager.get(terminalId).snapshot() });
          return;
        }

        if (request.method === "POST" && action === "cancel-creation") {
          const payload = await readJson(request);
          sendJson(response, 200, { data: await manager.cancelCreation(terminalId, payload.owner_revision) });
          return;
        }

        if (request.method === "POST" && action === "transport-grant") {
          const payload = await readJson(request);
          sendJson(response, 200, { data: manager.issueTransportGrant(terminalId, {
            ownerRevision: payload.owner_revision, association: payload.association,
          }) });
          return;
        }

        if (request.method === "POST" && action === "write") {
          const payload = await readJson(request);
          if (payload.command != null) {
            throw Object.assign(new Error("续写只接受输入，命令必须随终端创建提交"), { statusCode: 400 });
          }
          if (typeof payload.data !== "string" || payload.data.length === 0) {
            throw new Error("data 不能为空");
          }
          const terminal = await manager.write(terminalId, payload.data, {
            source: payload.source || "agent",
          });
          sendJson(response, 200, { data: terminal });
          return;
        }

        if (request.method === "POST" && action === "read") {
          const read = fromJson(TerminalReadRequestSchema, await readJson(request));
          sendJson(response, 200, { data: await manager.read(terminalId, read) });
          return;
        }

        if (request.method === "POST" && action === "background") {
          const payload = await readJson(request);
          sendJson(response, 200, {
            data: await manager.markModelBackgrounded(terminalId, payload.source_execution_id),
          });
          return;
        }

        if (request.method === "POST" && action === "claim-completion-notification") {
          const payload = await readJson(request);
          sendJson(response, 200, { data: await manager.claimCompletionNotification(terminalId, {
            completionEventId: payload.completion_event_id,
            commandStartSequence: payload.command_start_sequence,
          }) });
          return;
        }

        if (request.method === "POST" && action === "finish-completion-notification") {
          const payload = await readJson(request);
          if (typeof payload.dispatched !== "boolean") {
            throw new Error("dispatched 必须是布尔值");
          }
          sendJson(response, 200, {
            data: await manager.finishCompletionNotification(terminalId, {
              completionEventId: payload.completion_event_id,
              commandStartSequence: payload.command_start_sequence,
              dispatched: payload.dispatched,
            }),
          });
          return;
        }

        if (request.method === "POST" && action === "resize") {
          const payload = await readJson(request);
          const terminal = await manager.resize(
            terminalId,
            parsePositiveInt(payload.cols, "cols"),
            parsePositiveInt(payload.rows, "rows"),
          );
          sendJson(response, 200, { data: terminal });
          return;
        }

        if (request.method === "POST" && action === "kill") {
          const payload = await readJson(request);
          const reason = payload.reason || "terminal_cancel";
          if (!new Set(["terminal_cancel", "model_requested"]).has(reason)) {
            throw new Error(`不支持的终端终止原因: ${reason}`);
          }
          sendJson(response, 200, {
            data: await manager.kill(terminalId, {
              reason,
            }),
          });
          return;
        }

        if (request.method === "DELETE" && !action) {
          sendJson(response, 200, { data: await manager.delete(terminalId) });
          return;
        }
      }

      notFound(response);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      const status = error.statusCode ?? (message.startsWith("终端不存在") ? 404 : 500);
      sendJson(response, status, {
        error: message,
        ...(error.creationReceipt ? { creation_receipt: error.creationReceipt } : {}),
        ...(error.code === "terminal_workspace_execution_limit_exceeded" ? { code: error.code, limit: error.limit } : {}),
        ...(error.code === "terminal_input_not_accepted" || error.code === "terminal_completion_generation_conflict"
          ? { code: error.code } : {}),
        ...(error.code?.startsWith("terminal_independent_") ? { code: error.code } : {}),
      });
    }
  });

  const wss = new WebSocketServer({ noServer: true });
  server.on("upgrade", (request, socket, head) => {
    try {
      const { url, pathname } = normalizePathname(request);
      if (pathname !== "/services/socket/terminal") {
        throw new WorkspaceAddressError("未知终端 WebSocket 路径", 404);
      }
      verifyRuntimeControlToken(request.headers["x-local-token"], token);
      requestWorkspaceId(request, url, workspaceId);
      wss.handleUpgrade(request, socket, head, (connection) => {
        wss.emit("connection", connection, request);
      });
    } catch (error) {
      const status = error.statusCode ?? 500;
      const body = error.message;
      socket.end(`HTTP/1.1 ${status} Workspace Address Rejected\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: ${Buffer.byteLength(body)}\r\nConnection: close\r\n\r\n${body}`);
    }
  });
  wss.on("connection", (socket) => {
    const client = wsClient(socket);
    let attachedTerminal = null;
    let messageQueue = Promise.resolve();

    const detachCurrent = async () => {
      const currentTerminal = attachedTerminal;
      attachedTerminal = null;
      if (currentTerminal) {
        currentTerminal.transports.delete(client);
        await currentTerminal.detach(client);
      }
    };

    const processMessage = async (raw) => {
      const message = parseTerminalClientMessage(raw, workspaceLogger);

      if (message.type === "attach") {
        await detachCurrent();
        const targetTerminal = manager.get(message.terminalId);
        const grant = manager.consumeTransportGrant(message.terminalId, message.grantToken);
        if (message.cols && message.rows) {
          await manager.resize(
            targetTerminal.id,
            parsePositiveInt(message.cols, "cols"),
            parsePositiveInt(message.rows, "rows"),
          );
        }
        if (grant.transportOwnerRevision !== targetTerminal.transportOwnerRevision) {
          throw new Error(`终端连接授权已过期: terminal_id=${targetTerminal.id}`);
        }
        await targetTerminal.attach(client, {
          afterSequence: message.afterSequence,
          grant,
        });
        attachedTerminal = targetTerminal;
        return;
      }

      if (message.type === "detach") {
        await detachCurrent();
        return;
      }

      const currentTerminal = attachedTerminal;
      if (!currentTerminal) {
        throw new Error("尚未 attach 到终端");
      }
      currentTerminal.assertTransport(client);

      if (message.type === "input" || message.type === "agentInput") {
        if (typeof message.data !== "string") {
          throw new Error("input.data 必须是字符串");
        }
        await manager.write(currentTerminal.id, message.data, {
          source: message.type === "agentInput" ? "agent" : "user",
        });
        return;
      }

      if (message.type === "resize") {
        await manager.resize(
          currentTerminal.id,
          parsePositiveInt(message.cols, "cols"),
          parsePositiveInt(message.rows, "rows"),
        );
        return;
      }

      if (message.type === "ack") {
        currentTerminal.acknowledge(client, message.sequence);
        return;
      }

      rejectTerminalMessageType(message.type, workspaceLogger);
    };

    socket.on("message", (raw) => {
      messageQueue = messageQueue
        .then(() => processMessage(raw))
        .catch((error) => {
          client.sendJson({
            type: "error",
            message: error instanceof Error ? error.message : String(error),
          });
          // 握手失败必须结束连接，让页面重新向owner核验并取得新票据。
          if (!attachedTerminal) client.close(4008, "terminal attach failed");
        });
    });

    socket.on("close", () => {
      messageQueue = messageQueue
        .then(() => detachCurrent())
        .catch((error) => {
          workspaceLogger.error("[terminal-backend] WebSocket 关闭时 detach 失败", error);
        });
    });
  });

  server.listen(port, "127.0.0.1", () => {
    workspaceLogger.info(`[terminal-backend] plugin service listening on 127.0.0.1:${port}`);
    workspaceLogger.info(`[terminal-backend] workspace_id ${workspaceId}`);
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
      client.close(1001, "terminal manager shutting down");
    }
    let finalExitCode = exitCode;
    try {
      // 进程入口负责原任务直到 HTTP 收尾，局部观察超时不能截断退出链。
      await manager.beginShutdown(reason);
    } catch (shutdownError) {
      workspaceLogger.error(hasFatalError ? "[terminal-backend] 致命错误后的关闭失败:"
        : "[terminal-backend] 关闭失败，保留原任务与 HTTP 管理入口；核实后再次发送关闭信号重试:", shutdownError);
      if (!hasFatalError) {
        shuttingDown = false;
        return;
      }
    }
    // TODO(5.4)：同步阻塞的总期限、未知启动的原生进程接管仍需独立核实。
    try {
      wss.close();
      for (const close of observations) close();
      await closeHttpServer(server);
    } catch (transportError) {
      finalExitCode = 1;
      workspaceLogger.error("[terminal-backend] transport 关闭失败", transportError);
    } finally {
      process.exit(hasFatalError ? 1 : finalExitCode);
    }
  };

  process.on("SIGINT", () => void shutdown("terminal_manager_sigint", 130));
  process.on("SIGTERM", () => void shutdown("terminal_manager_sigterm", 143));
  process.on("SIGHUP", () => void shutdown("terminal_manager_sighup", 129));
  if (process.platform === "win32") {
    process.on("SIGBREAK", () => void shutdown("terminal_manager_sigbreak", 143));
  }
  process.once("uncaughtException", (error) => {
    void shutdown("terminal_manager_uncaught_exception", 1, error);
  });
  process.once("unhandledRejection", (reason) => {
    const error = reason instanceof Error ? reason : new Error(String(reason));
    void shutdown("terminal_manager_unhandled_rejection", 1, error);
  });
}

await main();
