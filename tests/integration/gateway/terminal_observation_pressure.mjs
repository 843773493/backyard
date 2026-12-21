import { channel } from "node:diagnostics_channel";
import { appendFileSync, rmSync } from "node:fs";
import { OutgoingMessage } from "node:http";
import { join } from "node:path";

const directory = process.env.BACKYARD_TEST_TERMINAL_OBSERVATION_DIR;
const identity = JSON.parse(process.env.BACKYARD_PLUGIN_INSTANCE ?? "null");
if (directory && identity?.package_id === "backyard.developer-tools" && identity.plugin_id === "terminal") {
  const marker = join(directory, "fill-terminal-observation-buffer");
  const receipt = join(directory, "terminal-observation-pressure.ndjson");
  const writableLength = Object.getOwnPropertyDescriptor(OutgoingMessage.prototype, "writableLength").get;
  const limit = 128 * 1024;
  let sequence = 0;
  channel("http.server.request.start").subscribe(({ request, response }) => {
    if (request.method !== "GET" || request.url.split("?")[0] !== "/services/http/api/terminals/events") return;
    const id = ++sequence;
    const peer = request.headers["x-request-id"] === "terminal-observation-peer";
    const record = (event, bytes) => appendFileSync(receipt, JSON.stringify({ event, id, peer, bytes }) + "\n");
    record("open");
    response.once("close", () => record("close"));
    if (peer) return;
    // 仅模拟本次 HTTP 写缓冲已满，保留 SDK 的写入判定、断流及实际进程回收。
    Object.defineProperty(response, "writableLength", { get() {
      const bytes = writableLength.call(this);
      try {
        rmSync(marker);
      } catch (error) {
        if (error.code === "ENOENT") return bytes;
        throw error;
      }
      record("pressure", limit);
      return limit;
    } });
  });
}
