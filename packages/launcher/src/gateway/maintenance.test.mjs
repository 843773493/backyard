import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { chmod, mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { maintenanceCredential, maintenanceServer, updatePath, verifyMaintenance } from "./maintenance.mjs";
import { closeServer, listenServer } from "./server-lifetime.mjs";

const home = path.resolve("out/tests/packages/launcher/src/gateway/maintenance/workspace", randomUUID());
const runtime = { webAssets: path.join(home, "web"), version: "1.0.2" };
const script = "/out/backyard/maintenance.js";
const credential = "/api/gateway/auth/local-credential";

test.skipIf(process.platform !== "linux")("维护入口保留原路径、隔离业务 API，试启动只能认证读状态", async () => {
  const token = await maintenanceCredential(home);
  expect(await maintenanceCredential(home)).toBe(token);
  await mkdir(path.join(runtime.webAssets, "out/backyard"), { recursive: true });
  await writeFile(path.join(runtime.webAssets, "maintenance.html"), '<main id="maintenance"></main><script src="' + script + '"></script>');
  const scriptFile = path.join(runtime.webAssets, script);
  const endpoint = { host: "127.0.0.1", port: 0 };
  const actions = [];
  const options = { runtime, endpoint, token, trial: true, onUpdate: async ({ action }) => {
    actions.push(action);
    return { current_version: runtime.version, backend_status: "starting" };
  } };
  await writeFile(scriptFile, "void 0");
  await expect(maintenanceServer(options)).rejects.toThrow("不完整");
  await writeFile(scriptFile, 'fetch("' + updatePath + '");');
  const server = await maintenanceServer(options);
  await listenServer(server, endpoint);
  try {
    endpoint.port = server.address().port;
    const url = "http://127.0.0.1:" + endpoint.port;
    const conflict = await maintenanceServer(options);
    await expect(listenServer(conflict, endpoint)).rejects.toMatchObject({ code: "EADDRINUSE" });
    await verifyMaintenance(url, home, runtime.version);
    await expect(verifyMaintenance(url, home, "1.0.3")).rejects.toThrow("不一致");
    const bookmark = url + "/session/a?thread=b%2Fc#item";
    const page = await fetch(bookmark, { redirect: "error" });
    expect(page.status).toBe(200);
    expect(page.headers.get("cache-control")).toBe("no-store");
    expect(await page.text()).toContain(script);
    for (const route of ["/api/gateway/health", "/api/v1/sessions"]) {
      const response = await fetch(url + route);
      expect(response.status).toBe(503);
      expect(await response.json()).toHaveProperty("detail");
    }
    // SSH 本地转发保留拨号端的回环 Host，目标监听端口与它不同。
    const forwarded = { Host: `127.0.0.1:${endpoint.port === 41596 ? 41597 : 41596}`, "X-Request-ID": "catalog-reconnect" };
    expect((await fetch(url + credential, { headers: forwarded })).status).toBe(403);
    expect((await fetch(url + updatePath, { headers: { ...forwarded, "X-Local-Token": token } })).status).toBe(403);
    expect((await fetch(bookmark, { headers: forwarded })).status).toBe(403);
    const catalog = await fetch(url + "/api/v1/session-catalog/snapshot/events", { headers: forwarded });
    expect(catalog.status).toBe(503);
    expect(catalog.headers.get("X-Request-ID")).toBe("catalog-reconnect");
    expect(await catalog.json()).toEqual({ request_id: "catalog-reconnect", detail: "Gateway 未就绪" });
    const headers = { "X-Local-Token": token };
    expect((await fetch(url + updatePath)).status).toBe(401);
    expect((await fetch(url + updatePath, { headers: { "X-Backyard-Federation-Token": token } })).status).toBe(401);
    expect((await fetch(url + updatePath + "?home=other", { headers })).status).toBe(403);
    expect((await fetch(url + updatePath, { headers: { ...headers, "X-Backyard-Target-Gateway-Id": "other" } })).status).toBe(403);
    expect((await fetch(url + credential, { headers: { Origin: "https://example.org" } })).status).toBe(403);
    expect((await fetch(url + updatePath, { headers: { ...headers, "Sec-Fetch-Site": "same-site" } })).status).toBe(403);
    expect((await fetch(url + updatePath, { headers, method: "POST", body: "{}" })).status).toBe(409);
    expect(actions).toEqual(["status", "status"]);
  } finally {
    await closeServer(server);
  }
  const file = path.join(home, "state/gateway/credentials/local-token");
  await chmod(file, 0o644);
  await expect(maintenanceCredential(home)).rejects.toThrow("归属");
  await chmod(file, 0o600);
  await writeFile(file, "");
  await expect(maintenanceCredential(home)).rejects.toThrow("损坏");
});
