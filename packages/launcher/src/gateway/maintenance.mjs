import { randomBytes, randomUUID } from "node:crypto";
import { Script } from "node:vm";
import { constants } from "node:fs";
import { mkdir, open, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { createGatewaySupervisorControl, gatewaySupervisorControlAddress } from "./control-channel.mjs";
import { closeServer, listenServer } from "./server-lifetime.mjs";
import { gatewayEndpoint, installSignalForwarding } from "./supervisor.mjs";

export const updatePath = "/api/gateway/maintenance/installation-update";
const credentialPath = "/api/gateway/auth/local-credential";
const scriptPath = "/out/backyard/maintenance.js";

// 与 Gateway 共用同一份私有凭据。首次启动可能在 Python 创建凭据前中断。
export async function maintenanceCredential(home) {
  const directory = path.join(home, "state/gateway/credentials");
  const file = path.join(directory, "local-token");
  await mkdir(directory, { recursive: true, mode: 0o700 });
  try {
    await writeFile(file, randomBytes(48).toString("base64url") + "\n", { flag: "wx", mode: 0o600 });
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
  }
  const handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.uid !== process.getuid() || (stat.mode & 0o077) || stat.size > 4096) throw new Error("本机凭据归属或格式异常");
    const token = (await handle.readFile("utf8")).trim();
    if (!token || /[\s\ufffd]/.test(token)) throw new Error("本机凭据为空或损坏");
    return token;
  } finally {
    await handle.close();
  }
}

async function command(request) {
  let bytes = 0;
  const chunks = [];
  for await (const chunk of request) {
    bytes += chunk.length;
    if (bytes > 2048) throw new Error("请求体过大");
    chunks.push(chunk);
  }
  const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  if (!["start", "rollback", "retry"].includes(value?.action) ||
      Object.keys(value).some(key => !["action", "operation", "version"].includes(key)) ||
      (value.operation !== null && typeof value.operation !== "string") ||
      (value.action === "rollback" ? typeof value.version !== "string" : value.version != null)) {
    throw new Error("安装操作参数无效");
  }
  return value;
}

export async function maintenanceServer({ runtime, endpoint, token, onUpdate, trial }) {
  const [document, script] = await Promise.all([
    readFile(path.join(runtime.webAssets, "maintenance.html")),
    readFile(path.join(runtime.webAssets, scriptPath)),
  ]);
  if (!document.includes(scriptPath) || !document.includes('id="maintenance"') || !script.includes(updatePath)) {
    throw new Error("随包维护页不完整");
  }
  new Script(script.toString("utf8"), { filename: scriptPath });
  return createServer({ requestTimeout: 10_000, headersTimeout: 5_000 }, async (req, res) => {
    const id = req.headers["x-request-id"];
    const request_id = typeof id === "string" && /^[\w.-]{1,128}$/.test(id) ? id : randomUUID();
    const send = (status, data) => {
      res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ request_id, ...(status === 200 ? { code: 0, message: "ok", data } : { detail: data }) }));
    };
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Request-ID", request_id);
    res.setHeader("X-Frame-Options", "DENY");
    res.setHeader("Referrer-Policy", "no-referrer");
    const route = req.url.split("?")[0];
    const localMaintenanceApi = route === credentialPath || route === updatePath;
    // SSH 转发的业务请求可能使用拨号端的端口。维护期间只返回业务未就绪状态。
    if (!localMaintenanceApi && (route === "/api" || route.startsWith("/api/"))) return send(503, "Gateway 未就绪");
    const { host, origin } = req.headers;
    const site = req.headers["sec-fetch-site"];
    if ((host !== endpoint.host + ":" + endpoint.port && host !== "localhost:" + endpoint.port) || (origin && origin !== "http://" + host)) return send(403, "本机维护入口拒绝此来源");
    if (localMaintenanceApi) {
      if (route !== req.url || ["x-backyard-target-gateway-id", "x-backyard-workspace-id", "x-backyard-gateway-connection-id"]
        .some(key => key in req.headers)) return send(403, "安装入口不接受目标路由");
      if (site && site !== "same-origin") return send(403, "只允许同源请求");
      if (route === credentialPath && req.method === "GET") return send(200, { token });
      if (req.headers["x-local-token"] !== token) return send(401, "invalid local token");
      if (route !== updatePath || !["GET", "POST"].includes(req.method)) return send(405, "操作不支持");
      if (trial && req.method !== "GET") return send(409, "试启动只允许读取更新状态");
      let action = { action: "status" };
      if (req.method === "POST") {
        try { action = await command(req); }
        catch { return send(400, "安装操作参数无效"); }
      }
      try { return send(200, await onUpdate(action)); }
      catch (error) { return send(409, error.message); }
    }
    if (req.method !== "GET" || !route.startsWith("/")) return send(404, "未找到资源");
    if (route === scriptPath) {
      res.writeHead(200, { "Content-Type": "text/javascript; charset=utf-8" });
      return res.end(script);
    }
    if (/^\/(out|assets|node_modules|extensions)\//.test(route) || (path.extname(route) && route !== "/index.html")) {
      return send(404, "未找到资源");
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(document);
  });
}

export async function serveMaintenance({ runtime, environment, launcherInstance, authorizeStop, onUpdate, onReady, trial }) {
  const home = environment.BACKYARD_HOME;
  const endpoint = gatewayEndpoint(runtime.distribution, environment, runtime.edition);
  const token = await maintenanceCredential(home);
  const exit = Promise.withResolvers();
  let closing = false;
  const server = await maintenanceServer({ runtime, endpoint, token, trial,
    async onUpdate(payload) {
      if (payload.action === "retry") {
        const current = await onUpdate({ action: "status" });
        if (current.operation !== payload.operation || current.status === "running") throw new Error("安装状态已变化，请刷新");
        if (!closing) {
          closing = true;
          setImmediate(() => exit.resolve("retry"));
        }
        return { ...current, backend_status: "starting", stage: "retrying" };
      }
      if (closing && payload.action !== "status") throw new Error("后台正在启动");
      return onUpdate(payload);
    },
  });
  const control = createGatewaySupervisorControl({
    address: gatewaySupervisorControlAddress(home),
    onHandoff() { throw new Error("维护期间无法交接业务"); },
    onConnect(payload) {
      if (payload.pid !== launcherInstance.pid || payload.launcher_token !== launcherInstance.token || trial) {
        throw new Error("维护实例尚不可连接");
      }
      return { pid: launcherInstance.pid, version: runtime.version, url: endpoint.url, maintenance: true };
    },
    onStop(payload) {
      authorizeStop(payload);
      if (closing) return { accepted: false, pid: process.pid, blocked: true };
      closing = true;
      exit.resolve("stop");
      return { accepted: true, pid: process.pid };
    },
  });
  const dispose = installSignalForwarding(() => exit.resolve("stop"), process);
  try {
    await listenServer(server, { host: endpoint.host, port: endpoint.port });
    await control.listen();
    if (trial) {
      if (!process.connected) throw new Error("试启动缺少切换进程");
      const disconnect = () => exit.resolve("stop");
      process.once("disconnect", disconnect);
      process.once("message", message => {
        if (message?.commit !== trial) return exit.reject(new Error("提交身份无效"));
        process.off("disconnect", disconnect);
        exit.resolve("retry");
      });
      process.send({ trial, url: endpoint.url, pid: process.pid, manifest: runtime.manifestPath });
    } else {
      onReady(endpoint.url);
    }
    return await exit.promise;
  } finally {
    dispose();
    const closed = closeServer(server);
    server.closeAllConnections();
    await Promise.all([closed, control.close()]);
  }
}

export async function verifyMaintenance(url, home, version) {
  const signal = AbortSignal.timeout(10_000);
  const token = await maintenanceCredential(home);
  for (const route of ["/", scriptPath, credentialPath, updatePath]) {
    const response = await fetch(new URL(route, url), {
      signal, redirect: "error", headers: route === updatePath ? { "X-Local-Token": token } : {},
    });
    if (!response.ok) throw new Error(`维护入口验证失败：${route} HTTP ${response.status}`);
    if (route === credentialPath) {
      if ((await response.json()).data?.token !== token) throw new Error("候选维护入口凭据不一致");
    } else if (route === updatePath) {
      const result = await response.json();
      if (result.data?.current_version !== version || result.data.backend_status !== "starting" ||
          !result.request_id || result.request_id !== response.headers.get("X-Request-ID")) throw new Error("候选维护状态不一致");
    } else {
      const body = await response.text();
      if (!body || (route === "/" ? !body.includes(scriptPath) : !body.includes(updatePath))) throw new Error(`维护页资源无效：${route}`);
    }
  }
}
