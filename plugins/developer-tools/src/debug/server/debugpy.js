import { isAbsolute } from "node:path";
import { fileURLToPath } from "node:url";

const controls = new Map([
  ["Debugger.resume", "continue"], ["Debugger.stepOver", "next"],
  ["Debugger.stepInto", "stepIn"], ["Debugger.stepOut", "stepOut"],
]);
const environmentKeys = new Set([
  "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "HOME", "USERPROFILE",
  "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
]);

export function pythonCommand(launch) {
  const host = process.env.BACKYARD_PYTHON_BIN;
  if (!host || !isAbsolute(host)) throw new Error("目标宿主未交接随包 Python 解释器");
  if (launch.executable && !isAbsolute(launch.executable)) throw new Error("python.executable 必须是目标端绝对路径");
  if (launch.inspectorPort !== 0 || !["localhost", "127.0.0.1"].includes(launch.inspectorAddress)) {
    throw new Error("debugpy 仅支持回环 127.0.0.1 和动态端口 debugpy_port=0");
  }
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => environmentKeys.has(key.toUpperCase())));
  env.PYTHONNOUSERSITE = "1";
  env.PYTHONDONTWRITEBYTECODE = "1";
  return {
    command: [host, "-I", "-B", "-m", "debugpy.adapter"],
    options: { env, requireProcessTree: true },
    target: {
      python: [launch.executable || host], debugLauncherPython: host,
      debugAdapterHost: "127.0.0.1", program: launch.scriptPath, args: launch.args, cwd: launch.cwd,
      console: "internalConsole", stopOnEntry: true, subProcess: false, justMyCode: true,
    },
  };
}

// 仅在插件内部使用 DAP。工作区继续持有断点修订、暂停代际、权限和求值审计。
export class PythonAdapter {
  #seq = 0;
  #pending = new Map();
  #initialized = Promise.withResolvers();
  #buffer = Buffer.alloc(0);
  #breakpoints = new Map();
  #generation = 0;
  #thread;
  #lastThread;
  #launch;
  #configured = false;
  #busy = false;
  #closed = false;
  exitCode = null;

  constructor(child, notify, output) {
    this.child = child;
    this.notify = notify;
    this.output = output;
    const failed = error => {
      if (this.#closed) return;
      this.output("stderr", error.message);
      this.#close(error);
      child.kill();
    };
    this.failed = failed;
    child.stdin.on("error", failed);
    child.stdout.on("data", chunk => {
      try { this.#receive(chunk); } catch (error) { failed(error); }
    });
    child.stdout.on("end", () => this.#close(new Error("debugpy 适配器已关闭")));
  }

  #close(error) {
    this.#closed = true;
    this.#initialized.resolve();
    for (const pending of this.#pending.values()) pending.reject(error);
    this.#pending.clear();
  }

  #receive(chunk) {
    this.#buffer = Buffer.concat([this.#buffer, chunk]);
    while (this.#buffer.length) {
      const end = this.#buffer.indexOf("\r\n\r\n");
      if (end < 0 && this.#buffer.length < 1024) return;
      const match = /^Content-Length: (\d+)$/im.exec(this.#buffer.toString("ascii", 0, end));
      const size = Number(match?.[1]);
      if (end < 0 || !size || size > 8_000_000) throw new Error("debugpy DAP 帧长度无效");
      if (this.#buffer.length < end + 4 + size) return;
      const message = JSON.parse(this.#buffer.toString("utf8", end + 4, end + 4 + size));
      this.#buffer = this.#buffer.subarray(end + 4 + size);
      if (message.type === "response") {
        const pending = this.#pending.get(message.request_seq);
        if (!pending) throw new Error("debugpy 响应身份无效");
        this.#pending.delete(message.request_seq);
        if (message.success) pending.resolve(message.body ?? {});
        else {
          // 启动失败时 debugpy 会回显含适配器凭据的整条命令。
          const detail = String(message.message).split("Command line:")[0].trim();
          const stage = message.command === "launch" ? "launch (python.executable)" : message.command;
          pending.reject(new Error(`debugpy ${stage}: ${detail}`));
        }
      } else if (message.type === "event") {
        this.#event(message.event, message.body ?? {});
      } else throw new Error("debugpy 返回未授权反向请求");
    }
  }

  #request(command, args = {}) {
    if (this.#closed) throw new Error("debugpy 适配器已关闭");
    const seq = ++this.#seq;
    const json = JSON.stringify({ seq, type: "request", command, arguments: args });
    const pending = Promise.withResolvers();
    this.#pending.set(seq, pending);
    this.child.stdin.write(`Content-Length: ${Buffer.byteLength(json)}\r\n\r\n${json}`);
    return pending.promise;
  }

  async start(target) {
    const timeout = setTimeout(() => this.failed(new Error("debugpy 初始化超时，请检查 python.executable")), 20000);
    try {
      await this.#request("initialize", {
        adapterID: "debugpy", pathFormat: "path", linesStartAt1: true, columnsStartAt1: true,
        supportsVariableType: true, supportsRunInTerminalRequest: false,
      });
      // launch 在 configurationDone 后才完成，断点必须在 initialized 后、configurationDone 前安装。
      this.#launch = this.#request("launch", target);
      await Promise.race([this.#initialized.promise, this.#launch]);
      if (this.#closed) throw new Error("debugpy 启动失败，请检查 python.executable 及随包适配器");
    } finally { clearTimeout(timeout); }
  }

  #event(event, body) {
    switch (event) {
      case "initialized": this.#initialized.resolve(); break;
      case "output":
        if (["stdout", "stderr"].includes(body.category)) this.output(body.category, body.output);
        break;
      case "stopped":
        this.#thread = body.threadId;
        this.#lastThread = body.threadId;
        void this.#paused(++this.#generation, body).catch(this.failed);
        break;
      case "continued":
        this.#thread = undefined;
        ++this.#generation;
        this.notify({ method: "Debugger.resumed", params: {} });
        break;
      case "exited": this.exitCode = body.exitCode; break;
      case "terminated": this.child.stdin.end(); break;
    }
  }

  async #paused(generation, { threadId, reason }) {
    if (!Number.isInteger(threadId)) throw new Error("debugpy 未返回暂停线程");
    const { stackFrames } = await this.#request("stackTrace", { threadId, levels: 100 });
    if (generation !== this.#generation) return;
    const callFrames = stackFrames.map(frame => ({
      callFrameId: `${generation}:${frame.id}`, functionName: frame.name, url: frame.source?.path ?? "",
      location: { lineNumber: frame.line - 1, columnNumber: Math.max(0, frame.column - 1) },
      scopeChain: ["local", "global"].map(type => ({ type, object: { objectId: `${generation}:${frame.id}:${type}` } })),
    }));
    const top = stackFrames[0];
    const hitBreakpoints = (this.#breakpoints.get(top?.source?.path) ?? [])
      .filter(point => point.actual === top.line).map(point => point.id);
    this.notify({ method: "Debugger.paused", params: { reason, callFrames, hitBreakpoints } });
  }

  async #updateBreakpoints(path, points) {
    const { breakpoints } = await this.#request("setBreakpoints", {
      source: { path }, breakpoints: points.map(({ line }) => ({ line })),
    });
    const updated = points.map((point, i) => ({
      ...point, actual: breakpoints[i].verified ? breakpoints[i].line ?? point.line : null,
    }));
    this.#breakpoints.set(path, updated);
    return updated;
  }

  #frame(handle) {
    const [generation, id, scope] = handle.split(":");
    if (!this.#thread || Number(generation) !== this.#generation || !Number.isInteger(Number(id))) {
      throw new Error("Cannot find context with specified id");
    }
    return { frameId: Number(id), scope };
  }

  async command(method, params = {}) {
    if (this.#busy) throw new Error("debugpy 上一条控制命令尚未完成");
    this.#busy = true;
    try { return await this.#execute(method, params); } finally { this.#busy = false; }
  }

  async #execute(method, params) {
    switch (method) {
      // 这三个订阅在 initialize 时已建立，重连只恢复观察。
      case "Debugger.enable":
      case "Runtime.enable":
      case "NodeRuntime.notifyWhenWaitingForDisconnect": return {};
      case "Runtime.runIfWaitingForDebugger":
        if (this.#configured) throw new Error("debugpy 已完成配置");
        this.#configured = true;
        await Promise.all([this.#request("configurationDone"), this.#launch]);
        return {};
      case "Debugger.setBreakpointByUrl": {
        if (params.condition || params.columnNumber) throw new Error("Python 仅支持普通行断点");
        const path = fileURLToPath(params.url);
        const line = params.lineNumber + 1;
        const id = `py:${this.#seq + 1}`;
        const updated = await this.#updateBreakpoints(path, [...(this.#breakpoints.get(path) ?? []), { id, line }]);
        const { actual } = updated.at(-1);
        return { breakpointId: id, locations: actual ? [{ lineNumber: actual - 1 }] : [] };
      }
      case "Debugger.removeBreakpoint":
        for (const [path, points] of this.#breakpoints) {
          const next = points.filter(point => point.id !== params.breakpointId);
          if (next.length !== points.length) {
            await this.#updateBreakpoints(path, next);
            return {};
          }
        }
        throw new Error("Python 断点已失效");
      case "Debugger.pause": {
        const { threads } = await this.#request("threads");
        if (!threads.length) throw new Error("debugpy 没有可暂停的线程");
        const target = threads.find(thread => thread.id === this.#lastThread) ?? threads[0];
        return this.#request("pause", { threadId: target.id });
      }
      case "Debugger.evaluateOnCallFrame": {
        const { frameId } = this.#frame(params.callFrameId);
        const value = await this.#request("evaluate", { frameId, expression: params.expression, context: "watch" });
        return { result: { description: value.result, type: value.type } };
      }
      case "Runtime.getProperties": {
        const { frameId, scope } = this.#frame(params.objectId);
        const { scopes } = await this.#request("scopes", { frameId });
        const item = scopes.find(s => s.presentationHint === `${scope}s` || s.name.toLowerCase() === `${scope}s`);
        if (!item) return { result: [] };
        const { variables } = await this.#request("variables", { variablesReference: item.variablesReference });
        return { result: variables.map(v => ({ name: v.name, value: { type: v.type, description: v.value } })) };
      }
      default:
        if (!controls.has(method) || !this.#thread) throw new Error("不支持的操作或 Python 当前未暂停");
        return this.#request(controls.get(method), { threadId: this.#thread });
    }
  }
}
