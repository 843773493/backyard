import type { ServerResponse } from "node:http";

// 与目标 Gateway 的插件观察消息预算相同，换行计入上限。
export const PLUGIN_REALTIME_MAX_LINE_BYTES = 64 * 1024;
const headers = { "content-type": "application/x-ndjson", "cache-control": "no-cache", "X-Accel-Buffering": "no" };
const MAX_PENDING_BYTES = 2 * PLUGIN_REALTIME_MAX_LINE_BYTES;

/** 原来源登记由调用方负责。每次只写一帧，超出写缓冲水位即释放观察。 */
export function openRealtimeObservation(response: ServerResponse, release: () => void) {
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    clearInterval(heartbeat);
    response.removeListener("close", close);
    release();
    if (!response.destroyed && !response.writableEnded) response.end();
  };
  const write = (line: string, size = Buffer.byteLength(line)) => {
    if (closed) return;
    if (response.writableLength + size > MAX_PENDING_BYTES) {
      response.destroy();
      close();
      return;
    }
    response.write(line);
  };
  const heartbeat = setInterval(() => write('{"type":"heartbeat"}\n'), 15_000);
  response.once("close", close);
  response.writeHead(200, headers);
  const eventLine = (event: string, data: unknown) => JSON.stringify({ type: "event", event, id: null, data }) + "\n";
  return {
    close,
    snapshot(data: unknown) {
      if (closed) return;
      const line = eventLine("snapshot", data);
      const size = Buffer.byteLength(line);
      if (size <= PLUGIN_REALTIME_MAX_LINE_BYTES) {
        write(line, size);
        return;
      }
      write(eventLine("error", { message: "插件观察首帧超出字节预算" }));
      close();
    },
    send(event: string, data: unknown, invalidate?: { event: string; data: unknown }) {
      if (closed) return;
      const line = eventLine(event, data);
      const size = Buffer.byteLength(line);
      if (size <= PLUGIN_REALTIME_MAX_LINE_BYTES) {
        write(line, size);
        return;
      }
      if (invalidate) {
        const fallback = eventLine(invalidate.event, invalidate.data);
        const fallbackSize = Buffer.byteLength(fallback);
        if (fallbackSize <= PLUGIN_REALTIME_MAX_LINE_BYTES) {
          write(fallback, fallbackSize);
          return;
        }
      }
      write(eventLine("gap", null));
      close();
    },
  };
}
