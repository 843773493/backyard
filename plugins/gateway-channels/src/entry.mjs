import http from "node:http";

import { failureMessage, formatFailureDiagnostic } from "@backyard/plugin-sdk/failures";
import { closeHttpServer, createJsonRequestReader } from "@backyard/plugin-sdk/http";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";

import { ChannelProviderOwner } from "./accounts.mjs";
import { credentials } from "./shared.mjs";
import { FeishuAccountConnection, createFeishuQr, feishuTextLimits,
  verifyFeishuCredentials } from "./platforms/feishu.mjs";
import { QqAccountConnection, createQqQr, qqTextLimits, verifyQqCredentials } from "./platforms/qq.mjs";

const logger = createRuntimeLogger("channels", "gateway-channels.entry");
const readJson = createJsonRequestReader(logger);
const qq = new ChannelProviderOwner({
  providerId: "channels.qq",
  textLimits: qqTextLimits,
  runtimeLogger: logger,
  verifyCredentials: value => verifyQqCredentials({ ...value, credentials: credentials(value.credentials) }),
  createQr: createQqQr,
  Connection: QqAccountConnection,
});
const feishu = new ChannelProviderOwner({
  providerId: "channels.feishu",
  textLimits: feishuTextLimits,
  runtimeLogger: logger,
  verifyCredentials: value => verifyFeishuCredentials({ ...value, credentials: credentials(value.credentials) }),
  createQr: createFeishuQr,
  Connection: FeishuAccountConnection,
});

let server;
const management = createPluginRuntimeManagement({
  service: "channels",
  logger,
  readJson,
  channels: {
    "channels.qq": qq.handler,
    "channels.feishu": feishu.handler,
  },
  shutdown: async () => {
    const results = await Promise.allSettled([qq.close(), feishu.close()]);
    try {
      await closeHttpServer(server);
    } catch (error) {
      results.push({ status: "rejected", reason: error });
    }
    const failures = results.filter(result => result.status === "rejected").map(result => result.reason);
    if (failures.length) throw new AggregateError(failures, "Gateway 通道插件未完整退出");
  },
});

function sendJson(response, status, value) {
  const body = JSON.stringify(value);
  response.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}

server = http.createServer(async (request, response) => {
  try {
    const pathname = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    if (await management.handleRequest(request, response, pathname)) return;
    response.writeHead(404).end();
  } catch (error) {
    logger.error("Gateway 通道插件 HTTP 请求失败", formatFailureDiagnostic(error));
    if (response.headersSent) {
      response.destroy();
      return;
    }
    sendJson(response, Number.isInteger(error?.statusCode) ? error.statusCode : 500, {
      error: failureMessage(error),
    });
  }
});

await new Promise((resolve, reject) => {
  server.once("error", reject);
  server.listen(management.port, "127.0.0.1", resolve);
});
