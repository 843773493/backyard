import { createServer } from "node:http";
import { finished } from "node:stream/promises";
import { StringDecoder } from "node:string_decoder";
import { setTimeout as delay } from "node:timers/promises";
import { WebSocket, WebSocketServer } from "ws";

import { closeHttpServer } from "@backyard/plugin-sdk/http";
import { createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { verifyRuntimeControlToken } from "@backyard/plugin-sdk/control";
import { PythonAdapter, pythonCommand } from "./debugpy.js";
import { loadPluginProcessRuntime } from "../../processRuntime.js";

const logger = createRuntimeLogger("debug", "debug.backend");
const INSPECTOR_METHODS = new Set([
  "Debugger.enable",
  "Debugger.evaluateOnCallFrame",
  "Debugger.pause",
  "Debugger.removeBreakpoint",
  "Debugger.resume",
  "Debugger.setBreakpointByUrl",
  "Debugger.stepInto",
  "Debugger.stepOut",
  "Debugger.stepOver",
  "NodeRuntime.notifyWhenWaitingForDisconnect",
  "Runtime.enable",
  "Runtime.getProperties",
  "Runtime.runIfWaitingForDebugger",
]);
const INSPECTOR_EVENTS = new Set([
  "Debugger.paused",
  "Debugger.resumed",
  "Runtime.consoleAPICalled",
]);
const RUN_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const REQUEST_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const MAX_FRAME_BYTES = 1_000_000;
const MAX_PENDING_BYTES = 2 * MAX_FRAME_BYTES;
// Debugger.enable 会一次发布 Node 启动时解析的脚本，控制帧仍受独立字节限制。
const MAX_PENDING_FRAMES = 256;
const MAX_OUTPUT_LINE_CHARS = 8 * 1024;
const pendingFrames = new WeakMap();

function fail(message, statusCode = 400) {
  throw Object.assign(new Error(message), { statusCode });
}

function sendJson(socket, payload, output = false) {
  if (socket === null || socket.readyState !== WebSocket.OPEN) return false;
  const text = JSON.stringify(payload);
  const size = Buffer.byteLength(text);
  const frames = pendingFrames.get(socket) ?? 0;
  const byteLimit = output ? MAX_PENDING_BYTES / 2 : MAX_PENDING_BYTES;
  const countLimit = output ? MAX_PENDING_FRAMES / 2 : MAX_PENDING_FRAMES;
  if (size > MAX_FRAME_BYTES || frames >= countLimit || socket.bufferedAmount + size > byteLimit) {
    if (!output) {
      logger.error("Debug 插件控制通道发送额度耗尽", { size, frames, buffered: socket.bufferedAmount });
      socket.terminate();
    }
    return false;
  }
  pendingFrames.set(socket, frames + 1);
  socket.send(text, () => pendingFrames.set(socket, (pendingFrames.get(socket) ?? 1) - 1));
  return true;
}

function parseRequest(raw) {
  if (raw.length > MAX_FRAME_BYTES) fail("Debug 控制帧超过大小限制");
  let request;
  try {
    request = JSON.parse(raw.toString("utf8"));
  } catch (cause) {
    throw new TypeError("Debug 控制帧必须是合法 JSON", { cause });
  }
  if (request === null || typeof request !== "object" || Array.isArray(request)
      || request.version !== 1 || request.type !== "request"
      || typeof request.request_id !== "string" || !REQUEST_ID_PATTERN.test(request.request_id)
      || typeof request.operation_id !== "string" || !REQUEST_ID_PATTERN.test(request.operation_id)
      || typeof request.run_id !== "string" || !RUN_ID_PATTERN.test(request.run_id)) {
    fail("Debug 控制帧不符合 version 1 请求合同");
  }
  if (!["launch", "inspector.send", "stop", "status"].includes(request.operation)) {
    fail(`不支持的 Debug 控制操作: ${String(request.operation)}`);
  }
  if (request.payload === null || typeof request.payload !== "object" || Array.isArray(request.payload)) {
    fail("Debug 控制 payload 必须是对象");
  }
  return request;
}

function sendResponse(socket, request, result) {
  sendJson(socket, {
    version: 1,
    type: "response",
    request_id: request.request_id,
    operation_id: request.operation_id,
    run_id: request.run_id,
    ok: true,
    result,
  });
}

function sendError(socket, request, error) {
  sendJson(socket, {
    version: 1,
    type: "response",
    request_id: request.request_id,
    operation_id: request.operation_id,
    run_id: request.run_id,
    ok: false,
    error: error instanceof Error ? error.message : String(error),
  });
}

function emit(run, event, payload, output = event === "stdout" || event === "stderr") {
  const frame = {
    version: 1,
    type: "event",
    request_id: run.requestId,
    run_id: run.runId,
    event,
    payload,
  };
  if (run.outputDropped && sendJson(run.socket, { ...frame, event: "output.gap",
    payload: { count: run.outputDropped } }, true)) run.outputDropped = 0;
  if (!sendJson(run.socket, frame, output) && output) run.outputDropped++;
}

function observeOutputLines(stream, onLine) {
  const decoder = new StringDecoder("utf8");
  let line = "";
  let previousCR = false;
  const consume = text => {
    for (const part of text.split(/([\r\n])/)) {
      if (!part) continue;
      if (part === "\r" || part === "\n") {
        if (part !== "\n" || !previousCR) onLine(line.toWellFormed());
        line = "";
        previousCR = part === "\r";
      } else {
        line += part.slice(0, MAX_OUTPUT_LINE_CHARS - line.length);
        previousCR = false;
      }
    }
  };
  stream.on("data", chunk => consume(decoder.write(chunk)));
  stream.on("end", () => {
    consume(decoder.end());
    if (line) onLine(line.toWellFormed());
  });
}

function assertWorkspaceHeader(request, workspaceId) {
  const value = request.headers["x-backyard-workspace-id"];
  if (typeof value !== "string" || value !== workspaceId) {
    fail("Debug WebSocket 缺少匹配的显式 workspace_id", 403);
  }
}

function normalizePathname(request) {
  const url = new URL(request.url || "/", "http://127.0.0.1");
  return decodeURIComponent(url.pathname);
}

async function readInspectorReady(child, run) {
  const ready = new Promise((resolve, reject) => {
    let settled = false;
    observeOutputLines(child.stderr, line => {
      emit(run, "stderr", { text: line });
      if (settled) return;
      const match = line.match(/^Debugger listening on (ws:\/\/\S+)$/);
      if (match) {
        settled = true;
        resolve(match[1]);
        return;
      }
      if (/^Starting inspector on \S+ failed:/.test(line)) {
        settled = true;
        reject(new Error(line));
      }
    });
    child.exited.then(({ code, signal, error }) => {
      if (!settled) {
        settled = true;
        reject(error ?? new Error(`Node 调试进程在 Inspector 就绪前退出: code=${code}, signal=${signal}`));
      }
    });
  });
  const timeout = new AbortController();
  try {
    const inspectorUrl = await Promise.race([
      ready,
      delay(10_000, undefined, { signal: timeout.signal })
        .then(() => { throw new Error("等待 Node Inspector 就绪超时（10 秒）"); }),
    ]);
    return inspectorUrl;
  } finally {
    timeout.abort();
  }
}

function assertLaunchPayload(payload) {
  const { script_path: scriptPath, args, working_directory: cwd, process_instance_id: processInstanceId } = payload;
  const python = "python_executable" in payload;
  if (python && "node_executable" in payload) fail("Debug launch 只能指定一个运行时");
  const executable = python ? payload.python_executable : payload.node_executable;
  const inspectorHost = python ? payload.debugpy_host : payload.inspector_host;
  const inspectorPort = python ? payload.debugpy_port : payload.inspector_port;
  if (typeof executable !== "string" || (!python && executable.length === 0)
      || typeof scriptPath !== "string" || scriptPath.length === 0
      || typeof cwd !== "string" || cwd.length === 0
      || typeof processInstanceId !== "string" || !RUN_ID_PATTERN.test(processInstanceId)
      || !Array.isArray(args) || args.some((arg) => typeof arg !== "string")) {
    fail("Debug launch 缺少有效的目标解释器、script、cwd 或 args");
  }
  if (!["127.0.0.1", "localhost", "::1", "[::1]"].includes(inspectorHost)
      || !Number.isInteger(inspectorPort) || inspectorPort < 0 || inspectorPort > 65535) {
    fail("Debug 必须使用目标机器的 loopback 地址及 0–65535 端口");
  }
  const inspectorAddress = inspectorHost.includes(":") ? `[${inspectorHost.replaceAll(/[\[\]]/g, "")}]` : inspectorHost;
  return { python, executable, scriptPath, cwd, args, processInstanceId, inspectorAddress, inspectorPort };
}

async function stopRun(run) {
  if (run.stopPromise) return run.stopPromise;
  run.stopPromise = (async () => {
    if (run.status === "starting" && !run.child) await run.start;
    const child = run.child;
    if (!child) return run.exitCode;
    run.status = "stopping";
    child.terminate();
    const deadline = new AbortController();
    try {
      return await Promise.race([
        run.done,
        delay(2_000, undefined, { signal: deadline.signal }).then(async () => {
          child.kill();
          return await Promise.race([
            run.done,
            delay(12_000, undefined, { signal: deadline.signal }).then(() => {
              throw new Error(`等待调试进程树退出超时: pid=${run.pid}`);
            }),
          ]);
        }),
      ]);
    } finally {
      deadline.abort();
    }
  })();
  try {
    return await run.stopPromise;
  } catch (error) {
    // 失败只结束本次停止；后续用户操作仍须能核实并重试原目标。
    run.stopPromise = null;
    throw error;
  }
}

function publishInspectorMessage(run, message) {
  if (message.method === "Debugger.paused") run.inspectorState = message;
  else if (message.method === "Debugger.resumed") run.inspectorState = null;
  emit(run, "inspector.message", message, message.method === "Runtime.consoleAPICalled");
}

async function connectInspector(run) {
  const inspectorUrl = await readInspectorReady(run.child, run);
  if (run.status !== "starting") fail("调试进程已停止启动", 409);
  run.inspectorUrl = inspectorUrl;
  run.inspectorSocket = new WebSocket(inspectorUrl, { handshakeTimeout: 10_000 });
  await new Promise((resolve, reject) => {
    run.inspectorSocket.once("open", resolve);
    run.inspectorSocket.once("error", reject);
  });
  run.inspectorSocket.on("message", (message) => {
    let inspectorMessage;
    try {
      inspectorMessage = JSON.parse(message.toString("utf8"));
    } catch (cause) {
      emit(run, "inspector.message", { invalid_json: true, detail: String(cause) });
      return;
    }
    const { method, params } = inspectorMessage;
    if (method === "Debugger.scriptParsed") {
      emit(run, "inspector.message", { method, params: { scriptId: params.scriptId, url: params.url } });
    } else if (Number.isInteger(inspectorMessage.id) || INSPECTOR_EVENTS.has(method)) {
      publishInspectorMessage(run, inspectorMessage);
    }
    if (method === "NodeRuntime.waitingForDisconnect") {
      run.inspectorSocket?.close();
    }
  });
  run.inspectorSocket.on("close", () => {
    if (run.status !== "exited") emit(run, "inspector.disconnected", {});
  });
}

async function main() {
  const spawnOwnedProcess = await loadPluginProcessRuntime();
  const management = createPluginRuntimeManagement({
    service: "debug",
    logger,
    readJson: createJsonRequestReader(logger),
    shutdown: () => shutdown("debug_plugin_control", 0),
  });
  const { port, token, identity } = management;
  if (identity.instance_scope !== "workspace" || identity.workspace_id === null
      || !identity.services.some((item) => item.service_type === "debug"
        && item.protocol === "dap" && item.service_id === "dap")) {
    throw new Error("Debug 插件必须是 workspace 范围且导出 dap 服务");
  }
  const workspaceId = identity.workspace_id;
  // TODO：终态小记录仍保留到插件关闭；后续回收须由已持久结清的原 claim 确认。
  const runs = new Map();
  const server = createServer(async (request, response) => {
    try {
      const pathname = normalizePathname(request);
      if (await management.handleRequest(request, response, pathname)) return;
      response.writeHead(404);
      response.end();
    } catch (error) {
      response.writeHead(error.statusCode ?? 500, { "content-type": "application/json; charset=utf-8" });
      response.end(JSON.stringify({ error: error.message }));
    }
  });
  const wss = new WebSocketServer({ noServer: true, maxPayload: MAX_FRAME_BYTES });
  server.on("upgrade", (request, socket, head) => {
    try {
      if (normalizePathname(request) !== "/debug-runtime") fail("未知 Debug WebSocket 路径", 404);
      verifyRuntimeControlToken(request.headers["x-local-token"], token);
      assertWorkspaceHeader(request, workspaceId);
      wss.handleUpgrade(request, socket, head, (connection) => wss.emit("connection", connection, request));
    } catch (error) {
      const status = error.statusCode ?? 500;
      const body = error.message;
      socket.end(`HTTP/1.1 ${status} Debug Runtime Rejected\r\nContent-Type: text/plain\r\nContent-Length: ${Buffer.byteLength(body)}\r\nConnection: close\r\n\r\n${body}`);
    }
  });
  wss.on("connection", (socket) => {
    let queue = Promise.resolve();
    let pending = 0;
    let pendingBytes = 0;
    socket.on("message", (raw) => {
      if (pending >= MAX_PENDING_FRAMES || pendingBytes + raw.length > MAX_PENDING_BYTES) {
        socket.terminate();
        return;
      }
      pending++;
      pendingBytes += raw.length;
      queue = queue.then(async () => {
        if (socket.readyState !== WebSocket.OPEN) return;
        const request = parseRequest(raw);
        try {
          let result;
          if (request.operation === "launch") {
            if (shuttingDown) fail("Debug 插件正在关闭", 409);
            if (runs.has(request.run_id)) fail(`Debug run_id 已存在: ${request.run_id}`, 409);
            const launch = assertLaunchPayload(request.payload);
            const python = launch.python ? pythonCommand(launch) : null;
            const run = {
              runId: request.run_id,
              requestId: request.request_id,
              processInstanceId: launch.processInstanceId,
              socket,
              status: "starting",
              child: null,
              pid: null,
              stopPromise: null,
              adapter: null,
              inspectorSocket: null,
              inspectorState: null,
              exitCode: null,
              outputDropped: 0,
            };
            runs.set(request.run_id, run);
            const executable = launch.executable === "node" ? process.execPath : launch.executable;
            run.start = spawnOwnedProcess(python?.command ?? [executable,
              `--inspect-brk=${launch.inspectorAddress}:${launch.inspectorPort}`, launch.scriptPath, ...launch.args,
            ], python?.options ?? { cwd: launch.cwd, stdin: "ignore" }).then(child => {
              run.child = child;
              run.pid = child.pid;
              if (python) {
                observeOutputLines(child.stderr, text => emit(run, "stderr", { text }));
                run.adapter = new PythonAdapter(child, message => publishInspectorMessage(run, message),
                  (stream, text) => emit(run, stream, { text }));
              } else observeOutputLines(child.stdout, text => emit(run, "stdout", { text: `${text}\n` }));
              const output = Promise.allSettled([finished(child.stdout), finished(child.stderr)]);
              run.done = child.exited.then(async ({ code, signal, error, controlError }) => {
                run.status = "stopping";
                run.inspectorSocket?.close();
                if (error) throw error;
                await output;
                run.exitCode = run.adapter?.exitCode ?? code;
                run.adapter = null;
                run.child = null;
                run.inspectorState = null;
                run.inspectorSocket = null;
                run.status = "exited";
                emit(run, "process.exited", { exit_code: run.exitCode, signal, pid: run.pid });
                if (controlError) logger.error("Debug 原生进程控制通道异常", controlError);
                return run.exitCode;
              });
              void run.done.catch(error => logger.error("Debug 原生进程退出未确认", error));
            }, error => {
              run.status = "exited";
              throw error;
            });
            try {
              await run.start;
              if (!run.child || run.status !== "starting" || shuttingDown) fail("调试进程已停止启动", 409);
              if (python) await run.adapter.start(python.target);
              else await connectInspector(run);
              if (run.status !== "starting" || shuttingDown) fail("调试进程已停止启动", 409);
              run.status = "running";
              result = { run_id: run.runId, pid: run.pid,
                process_instance_id: launch.processInstanceId, status: run.status };
            } catch (error) {
              if (run.child) await stopRun(run);
              // 保留同一 run 的终态，供 Backend 结清 claim 及丢回执后的只读查询。
              throw error;
            }
          } else {
            const run = runs.get(request.run_id);
            if (!run) fail(`Debug run 不存在: ${request.run_id}`, 404);
            run.socket = socket;
            run.requestId = request.request_id;
            if (request.operation === "status") {
              if (run.stopPromise) await run.stopPromise;
              result = { run_id: run.runId, pid: run.pid, status: run.status,
                exit_code: run.exitCode, process_instance_id: run.processInstanceId ?? null,
                inspector_url: run.inspectorUrl ?? null,
                inspector_state: run.inspectorState };
            } else if (request.operation === "stop") {
              result = { run_id: run.runId, process_instance_id: run.processInstanceId ?? null,
                exit_code: await stopRun(run), status: run.status };
              run.inspectorSocket?.close();
            } else {
              const { command_id: commandId, method, params } = request.payload;
              if (!Number.isSafeInteger(commandId) || commandId < 1 || !INSPECTOR_METHODS.has(method)) {
                fail("Inspector 命令不在允许的 NodeDebugInspector 方法集合中");
              }
              if (run.adapter && run.status === "running") {
                // 断线重连后命令编号会重用，旧回执只能交给原连接。
                const reply = { socket, requestId: request.request_id, runId: run.runId };
                void run.adapter.command(method, params).then(
                  result => emit(reply, "inspector.message", { id: commandId, result }),
                  error => emit(reply, "inspector.message", { id: commandId, error: { message: error.message } }),
                );
              } else if (run.status === "exited" || run.inspectorSocket?.readyState !== WebSocket.OPEN) {
                fail("Node Inspector 连接不可用", 409);
              } else run.inspectorSocket.send(JSON.stringify({ id: commandId, method, ...(params ? { params } : {}) }));
              result = { accepted: true, command_id: commandId };
            }
          }
          sendResponse(socket, request, result);
        } catch (error) {
          sendError(socket, request, error);
        }
      }).catch((error) => {
        logger.error("Debug 控制消息处理失败", error);
        socket.close(1008, "invalid_debug_runtime_request");
      }).finally(() => {
        pending--;
        pendingBytes -= raw.length;
      });
    });
    socket.on("close", () => {
      for (const run of runs.values()) {
        if (run.socket === socket) run.socket = null;
      }
    });
  });
  server.listen(port, "127.0.0.1");

  let shuttingDown = false;
  let hasFatalError = false;
  const shutdown = async (reason, exitCode, error = null) => {
    if (error) {
      hasFatalError = true;
      logger.error(error);
    }
    if (shuttingDown) return;
    shuttingDown = true;
    const stopped = await Promise.allSettled([...runs.values()].map((run) => stopRun(run)));
    const failures = stopped.filter((result) => result.status === "rejected").map((result) => result.reason);
    if (failures.length) {
      hasFatalError = true;
      logger.error("Debug 插件停止目标失败", new AggregateError(failures, "原目标未全部核实退出"));
    }
    runs.clear();
    for (const client of wss.clients) client.close(1001, reason);
    await new Promise((resolve) => wss.close(resolve));
    await closeHttpServer(server);
    logger.info("Debug 插件已完成关闭", { reason });
    process.exit(hasFatalError ? 1 : exitCode);
  };
  process.once("SIGINT", () => void shutdown("SIGINT", 0));
  process.once("SIGTERM", () => void shutdown("SIGTERM", 0));
  process.on("uncaughtException", (error) => void shutdown("uncaughtException", 1, error));
  process.on("unhandledRejection", (reason) => void shutdown("unhandledRejection", 1, reason));
}

await main();
