import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { fileURLToPath } from "node:url";
import { browserLaunchOptions } from "../../../../plugins/developer-tools/src/browser/server/browserRuntime.js";
import { BrowserRuntimePool } from "../../../../plugins/developer-tools/src/browser/server/resources/browserRuntimePool.js";
import { contextNetworkOptions } from "../../../../plugins/developer-tools/src/browser/server/resources/browserNetwork.js";
import { TestRunContext } from "../../../harness/js/run-context.mjs";

const run = await TestRunContext.fromTestFile(fileURLToPath(import.meta.url)).prepare();
for (const name of ["TMPDIR", "TMP", "TEMP"]) process.env[name] = run.runtimeDir;
const servers = [];
const hits = [];
async function endpoint(name) {
  const server = createServer((req, res) => {
    if (req.url.endsWith("/route")) hits.push([name, req.url]);
    res.writeHead(200, { "Content-Type": "text/plain" }).end(name);
  });
  servers.push(server);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return "http://127.0.0.1:" + server.address().port;
}

const system = await endpoint("system"), office = await endpoint("office");
const target = await endpoint("target"), other = await endpoint("other");
const launch = browserLaunchOptions();
const pool = new BrowserRuntimePool({ launchOptions: () => ({ ...launch, args: [
  ...launch.args, "--proxy-server=" + system, "--proxy-bypass-list=<-loopback>",
  "--host-resolver-rules=MAP *.example.test 127.0.0.1, MAP example.test 127.0.0.1",
] }) });
try {
  const port = new URL(target).port;
  const explicit = { mode: "explicit", server: office, bypass: ["example.test:" + port, "*.example.test:" + port] };
  for (const [network, base, wanted] of [
    [undefined, target, "system"], [{ mode: "direct" }, target, "target"], [explicit, target, "office"],
    [explicit, target.replace("127.0.0.1", "example.test"), "target"],
    [explicit, target.replace("127.0.0.1", "sub.example.test"), "target"],
    [explicit, other.replace("127.0.0.1", "sub.example.test"), "office"],
    [explicit, target.replace("127.0.0.1", "notexample.test"), "office"],
  ]) {
    const { context } = await pool.acquireContext(contextNetworkOptions(network));
    const page = await context.newPage();
    const response = await page.goto(base + "/route");
    assert.equal(await response.text(), wanted);
    await pool.releaseContext(context);
  }
  assert.deepEqual(hits.map(([name]) => name), ["system", "target", "office", "target", "target", "office", "office"]);
  await run.writeResult("passed", { hits });
  console.log(JSON.stringify(hits));
} finally {
  await pool.shutdown();
  for (const server of servers) server.close();
  await run.close();
}
