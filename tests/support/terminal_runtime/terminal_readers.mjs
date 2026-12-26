import assert from "node:assert/strict";
import { chromium } from "playwright";
import { createInterface } from "node:readline/promises";

const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const { url, terminalId, grants, marker } = JSON.parse((await lines.next()).value);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
async function attach(grantToken) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const start = performance.now();
  await page.evaluate(({ url, terminalId, grantToken }) => new Promise((resolve, reject) => {
    const socket = globalThis.socket = new WebSocket(url);
    globalThis.output = "";
    socket.onopen = () => socket.send(JSON.stringify({ type: "attach", terminalId, grantToken }));
    socket.onerror = () => reject(new Error("真实终端连接失败"));
    socket.onmessage = ({ data }) => {
      const event = JSON.parse(data);
      if (event.type === "error") reject(new Error(event.message));
      if (event.type === "attached") {
        globalThis.output = event.snapshot.buffer;
        resolve();
      }
      if (event.type === "output") {
        globalThis.output += event.data;
        socket.send(JSON.stringify({ type: "ack", sequence: event.sequence }));
      }
    };
  }), { url, terminalId, grantToken });
  return { context, page, elapsed: performance.now() - start };
}
async function see(page, text) {
  await page.waitForFunction(expected => globalThis.output.includes(expected), text, { timeout: 8000 });
}
try {
  const [first, second] = await Promise.all(grants.slice(0, 2).map(attach));
  await first.page.evaluate(data => globalThis.socket.send(JSON.stringify({ type: "input", data })),
    `printf 'USER_%s\\n' '${marker}'\r`);
  await Promise.all([first, second].map(({ page }) => see(page, "USER_" + marker)));
  console.log(JSON.stringify({ attached: [first.elapsed, second.elapsed] }));
  await lines.next();
  await Promise.all([first, second].map(({ page }) => see(page, "AGENT_" + marker)));
  await first.context.close();
  await second.page.evaluate(data => globalThis.socket.send(JSON.stringify({ type: "input", data })),
    `printf 'PEER_%s\\n' '${marker}'\r`);
  await see(second.page, "PEER_" + marker);
  const reopened = await attach(grants[2]);
  await see(reopened.page, "PEER_" + marker);
  const output = await reopened.page.evaluate(() => globalThis.output);
  assert.equal(output.split("AGENT_" + marker).length, 2);
  assert.equal(output.split("USER_" + marker).length, 2);
  console.log(JSON.stringify({ reopened: reopened.elapsed }));
} finally {
  await browser.close();
}
