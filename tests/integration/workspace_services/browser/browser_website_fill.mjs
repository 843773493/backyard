import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, readdir } from "node:fs/promises";
import { createServer } from "node:https";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { once } from "node:events";
import { WebSocket } from "ws";
import { encodeBrowserClientMessage } from "@backyard/plugin-sdk/browser-protocol";
import { BrowserManager } from "../../../../plugins/developer-tools/src/browser/server/browserManager.js";
import { createBrowserHttpServer } from "../../../../plugins/developer-tools/src/browser/server/transport/httpRoutes.js";
import { registerBrowserSocket } from "../../../../plugins/developer-tools/src/browser/server/transport/socketRoutes.js";
import { TestRunContext } from "../../../harness/js/run-context.mjs";

const run = await TestRunContext.fromTestFile(fileURLToPath(import.meta.url)).prepare();
const home = run.runtimeDir;
process.env.HOME = home;
process.env.BACKYARD_PROJECT_ROOT = run.projectRoot;
const db = path.join(home, ".pki", "nssdb");
await mkdir(db, { recursive: true });
const execute = (bin, ...args) => execFileSync(bin, args, { cwd: home, stdio: "pipe" });
execute("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "key", "-out", "cert",
  "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1");
execute("certutil", "-N", "-d", "sql:" + db, "--empty-password");
execute("certutil", "-A", "-d", "sql:" + db, "-n", "login", "-t", "C,,", "-i", "cert");
const server = createServer({ key: await readFile(path.join(home, "key")), cert: await readFile(path.join(home, "cert")) },
  (request, response) => response.writeHead(200, { "content-type": "text/html" })
    .end('<form method="post" action="/login"><input id="user"><input type="password"><button>Submit</button></form>'));
await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const origin = 'https://127.0.0.1:' + server.address().port;
const workspaceId = randomUUID();
const browserId = "browser_" + randomUUID().replaceAll("-", "");
const manager = new BrowserManager({ workspaceRoot: run.workspaceRoot, workspaceId, stateDir: path.join(home, "manager") });
const plugin = { token: randomUUID(), handleRequest: () => false };
const options = { plugin, manager, workspaceId, workspaceLogger: console, observations: new Set() };
const http = createBrowserHttpServer(options);
const sockets = registerBrowserSocket(http, options);
await new Promise(resolve => http.listen(0, "127.0.0.1", resolve));
const endpoint = "127.0.0.1:" + http.address().port;
const headers = { "x-local-token": plugin.token, "x-backyard-workspace-id": workspaceId };
async function connect() {
  const grant = manager.issueTransportGrant(browserId, { ownerRevision: 1, association: null });
  const socket = new WebSocket("ws://" + endpoint + "/services/socket/browser?presentation=native", { headers });
  await once(socket, "open");
  socket.send(encodeBrowserClientMessage({ type: "attach", browserId, grantToken: grant.grant_token }));
  const [handshake] = await once(socket, "message");
  assert.match(handshake.toString(), /^RFB /);
  return { socket, grant };
}
try {
  await manager.init();
  await manager.create({ workspaceId, browserId, ownerRevision: 1, persistent: true });
  const browser = manager.get(browserId);
  const [entry] = browser.pageEntries.values();
  const page = entry.page;
  await page.goto(origin);
  assert(await browser.operationQueue.drain());
  const { grant: { grant_token } } = await connect();
  const post = async (action, data = {}) => {
    const response = await fetch("http://" + endpoint + "/services/http/api/browsers/" + browserId + "/website-fill", {
      method: "POST", headers: { ...headers, "x-backyard-resource-owner": "gateway-website-fill" },
      body: JSON.stringify({ action, grant_token, ...data }),
    });
    if (!response.ok) throw new Error("网站填充被拒绝 HTTP " + response.status);
    return (await response.json()).data;
  };
  const verifyIsolation = async isolated => {
    const target = "http://" + endpoint + "/services/http/api/browsers/website-fill";
    const denied = await fetch(target, { headers });
    assert.equal(denied.status, 403);
    const state = await fetch(target, { headers: { ...headers, "x-backyard-resource-owner": "gateway-website-fill" } });
    assert.equal(state.status, 200);
    assert.deepEqual(await state.json(), { data: { isolated } });
  };
  await verifyIsolation(false);
  const preview = () => post("preview");
  const ordinaryId = "browser_" + randomUUID().replaceAll("-", "");
  await manager.create({ workspaceId, browserId: ordinaryId, ownerRevision: 1, url: origin });
  const ordinary = manager.get(ordinaryId);
  assert.equal(ordinary.page.url(), origin + "/");
  const refused = await fetch("http://" + endpoint + "/services/http/api/browsers/" + ordinaryId + "/website-fill", {
    method: "POST", headers: { ...headers, "x-backyard-resource-owner": "gateway-website-fill" },
    body: JSON.stringify({ action: "preview", grant_token }),
  });
  assert.equal(refused.status, 409);
  assert.match((await refused.json()).error, /手动接管/);
  await ordinary.close();
  const account = { username: randomUUID(), password: randomUUID() };
  const confirm = async ({ confirmation_id }) => {
    assert.equal((await post("isolate", { origin, confirmation_id })).status, "isolated");
    return post("confirm", { origin, confirmation_id, account });
  };
  const noFill = async () => assert.equal(await page.locator("#user").inputValue(), "");
  const target = await preview();
  assert.equal(target.origin, origin);
  assert.equal(target.submission_url, origin + "/login");
  const cancelled = await post("cancel", { origin, confirmation_id: target.confirmation_id });
  assert.equal(cancelled.status, "cancelled");
  await assert.rejects(confirm(target));
  await noFill();
  const beforeNavigation = await preview();
  await page.reload();
  assert(await browser.operationQueue.drain());
  await assert.rejects(confirm(beforeNavigation));
  await noFill();
  await page.evaluate(url => {
    const frame = document.createElement("iframe");
    frame.src = url;
    document.body.append(frame);
  }, origin.replace("127.0.0.1", "localhost"));
  await assert.rejects(preview());
  await page.locator("iframe").evaluate(item => item.remove());
  const other = await connect();
  await assert.rejects(preview());
  other.socket.close();
  await once(other.socket, "close");
  const changed = await preview();
  await page.evaluate(() => { document.forms[0].action = "/other"; });
  await assert.rejects(confirm(changed));
  await noFill();
  await page.reload();
  assert(await browser.operationQueue.drain());
  const approved = await preview();
  const filled = await confirm(approved);
  assert.equal(filled.status, "filled");
  await verifyIsolation(true);
  assert(await page.evaluate(({ username, password }) => document.querySelector("#user").value === username
    && document.querySelector("input[type=password]").value === password, account));
  await assert.rejects(confirm(approved));
  const blocked = async (agent, action) => {
    const target = { tab_id: entry.pageId, runtime_generation: browser.chromiumInstanceGeneration };
    const url = new URL("http://" + endpoint + "/services/http/api/browsers/" + browserId + "/" + action);
    const activity = { agent_id: agent, execution_id: randomUUID(), session_id: randomUUID(), thread_id: randomUUID() };
    if (action === "read") url.search = new URLSearchParams(target);
    const response = await fetch(url, {
      method: action === "read" ? "GET" : "POST",
      headers: { ...headers, "x-backyard-resource-owner": "workspace-browser",
        "x-backyard-actor": agent ? "agent" : "user:http",
        "x-backyard-browser-activity": Buffer.from(JSON.stringify(activity)).toString("base64url") },
      ...(action !== "read" && { body: JSON.stringify({ ...target, command: "start", code: "return document.title" }) }),
    });
    assert.equal(response.status, 423);
    const result = await response.json();
    assert.equal(result.code, "browser_agent_access_locked");
    return result;
  };
  const denied = await Promise.all([blocked("one", "read"), blocked("two", "read"),
    blocked("one", "screenshot"), blocked("two", "run"), blocked(null, "recording")]);
  assert.throws(() => browser.assertTransport({}));
  await page.reload();
  await blocked("one", "read");
  assert.equal(browser.recording, undefined);
  assert(!JSON.stringify(await readdir(manager.stateStore.stateDir)).includes("captures"));
  await manager.persist();
  const records = await readFile(manager.stateStore.stateFile, "utf8");
  for (const value of Object.values(account)) {
    for (const output of [filled, denied, records, browser.snapshot(), browser.toRecord(), entry.diagnostics.snapshot()]) {
      assert(!JSON.stringify(output).includes(value));
    }
  }
  await browser.close();
  await verifyIsolation(false);
  assert(!browser.privateViewer);
  assert.equal(browser.context, null);
  assert.equal(await manager.stateStore.readCheckpoint(browserId), null);
  await run.writeResult("passed", { denied: denied.map(result => result.code), scope: "独立 NSS、TLS、Chromium、BrowserSession、真实表单和隔离。原生密钥库和两个 RFB 真实连接。" });
} finally {
  sockets.close();
  http.closeAllConnections();
  http.close();
  await manager.shutdown();
  await new Promise(resolve => server.close(resolve));
  await run.close();
}
