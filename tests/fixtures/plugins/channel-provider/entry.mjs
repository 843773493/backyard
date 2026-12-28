import http from "node:http";
import { randomUUID } from "node:crypto";

import { PluginChannelError } from "@backyard/plugin-sdk/channels";
import { verifyLocalRuntimeControlRequest, verifyRuntimeControlToken } from "@backyard/plugin-sdk/control";
import { createJsonRequestReader, closeHttpServer } from "@backyard/plugin-sdk/http";
import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { createPluginRuntimeManagement } from "@backyard/plugin-sdk/runtime";

const logger = createRuntimeLogger("channel-fixture", "channel-fixture.entry");
const readJson = createJsonRequestReader(logger);
const declarations = JSON.parse(process.env.BACKYARD_PLUGIN_CHANNELS ?? "[]");
if (!Array.isArray(declarations) || declarations.length !== 1 || typeof declarations[0]?.id !== "string") {
  throw new Error("Channel fixture 必须由清单注入唯一 provider");
}
const providerId = declarations[0].id;
const isTelegramFixture = providerId === "telegram.mock";
const telegramToken = "12345:fixture-telegram-token";
const flows = new Map();
const active = new Map();
const receipts = [];
const sendAttempts = [];
let nextSendOutcome;
let releaseSend;
let starts = 0, stops = 0, eventStreamStarts = 0, eventStreamActive = 0, channelContext;

function providerIdentity(context) {
  return {
    package_id: context.providerIdentity.package_id,
    package_version: context.providerIdentity.package_version,
    plugin_id: context.providerIdentity.plugin_id,
    provider_id: context.providerIdentity.provider_id,
  };
}

const handler = {
  // alternate 用较大单段预算验证 Gateway 能从 raw_content 完整重组长回复；
  // primary 保留小预算，继续覆盖真实分段与额度不足边界。
  textLimits: providerId === "echo.mock"
    ? { max_segment_characters: 16384 }
    : { max_segment_characters: 128 },
  async registrationFlow(request, context) {
    if (request.action === "begin" && request.registration_method === "qr") {
      flows.set(request.flow_id, { method: "qr", expires: Date.now() + 2200 });
    }
    const qr = flows.get(request.flow_id);
    if (qr?.method === "qr") {
      const status = request.action === "cancel" ? "cancelled" : Date.now() >= qr.expires ? "expired" : "waiting";
      return { flow: { flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "qr", status,
        next_action: status === "waiting" ? "poll" : "done",
        ...(status === "waiting" ? { next_poll_at: new Date(Date.now() + 500).toISOString(),
          expires_at: new Date(qr.expires).toISOString(), authorization_uri: "https://example.com/fixture-authorization",
          qr_code_data: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jp1sAAAAASUVORK5CYII=" } : {}),
      } };
    }
    if (request.action === "begin") {
      if (request.registration_method !== "credentials" || flows.has(request.flow_id)) {
        throw Object.assign(new PluginChannelError("fixture_registration_invalid", "Fixture 注册参数无效"), { statusCode: 422 });
      }
      const credentials = request.credentials;
      if (isTelegramFixture && credentials.bot_token !== telegramToken) {
        // 本地模拟 Bot API 错误，SDK 应移除 URL 中的秘密值。
        return { flow: {
          flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "credentials",
          status: "failed", next_action: "done",
          failure: { code: "invalid_bot_token", message: `GET https://api.telegram.org/bot${credentials.bot_token}/getMe: 401` },
        } };
      }
      const platformIdentity = isTelegramFixture ? "telegram-fixture-bot" : credentials.app_id;
      flows.set(request.flow_id, { platformIdentity, credentials });
      return { flow: {
        flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "credentials",
        status: "save_ready", next_action: "confirm",
        candidate: { platform_identity: platformIdentity, display_name: platformIdentity },
      } };
    }
    const flow = flows.get(request.flow_id);
    if (!flow) throw Object.assign(new PluginChannelError("fixture_flow_missing", "Fixture 注册操作不存在"), { statusCode: 404 });
    if (request.action === "cancel") {
      flows.delete(request.flow_id);
      return { flow: { flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "credentials",
        status: "cancelled", next_action: "done" } };
    }
    if (request.action === "poll") return { flow: {
      flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "credentials",
      status: "save_ready", next_action: "confirm",
      candidate: { platform_identity: flow.platformIdentity, display_name: flow.platformIdentity },
    } };
    if (request.action !== "confirm") throw Object.assign(new Error("Fixture 注册 action 无效"), { statusCode: 422 });
    flows.delete(request.flow_id);
    return {
      flow: { flow_id: request.flow_id, provider: providerIdentity(context), registration_method: "credentials",
        status: "saved", next_action: "done",
        candidate: { platform_identity: flow.platformIdentity, display_name: flow.platformIdentity } },
      material: {
        account: { platform_identity: flow.platformIdentity, display_name: flow.platformIdentity },
        parameters: {}, credentials: flow.credentials,
      },
    };
  },
  async reconcileAccounts(request, context) {
    channelContext = context;
    const desired = new Map(request.accounts.map(account => [account.account_id, account]));
    for (const accountId of active.keys()) {
      if (!desired.get(accountId)?.connect_enabled) {
        active.delete(accountId);
        stops += 1;
        await context.emit({
          event_id: randomUUID(),
          occurred_at: new Date().toISOString(),
          kind: "account_status",
          account_id: accountId,
          account_status: { account_id: accountId, connection_state: "stopped" },
        });
      }
    }
    for (const account of request.accounts) {
      if (!account.connect_enabled || active.has(account.account_id)) continue;
      if (isTelegramFixture && account.credentials.bot_token !== telegramToken) {
        throw new Error("Telegram fixture 未收到原 bot_token");
      }
      active.set(account.account_id, { provider_id: account.provider_id, platform_identity: account.platform_identity });
      starts += 1;
    }
    return request.accounts.map(account => ({
      account_id: account.account_id,
      connection_state: account.connect_enabled ? "connected" : "stopped",
    }));
  },
  async send(request) {
    if (!active.has(request.account_id)) throw new PluginChannelError("fixture_account_not_connected", "Fixture 账号未连接");
    const controlledOutcome = nextSendOutcome?.segment_index === request.segment.segment_index
      ? nextSendOutcome.outcome : undefined;
    if (controlledOutcome) nextSendOutcome = undefined;
    sendAttempts.push({
      account_id: request.account_id,
      source_message_id: request.source_message_id,
      delivery_id: request.segment.delivery_id,
      segment_index: request.segment.segment_index,
      outcome: controlledOutcome === "hold" ? "sent" : controlledOutcome ?? "sent",
    });
    if (sendAttempts.length > 256) sendAttempts.splice(0, sendAttempts.length - 256);
    if (controlledOutcome === "unknown") {
      throw new Error("Fixture 发送已开始但未取得平台终态");
    }
    if (controlledOutcome === "failed") {
      throw new PluginChannelError("platform_rejected", "平台明确拒绝", false, { deliveryOutcome: "failed" });
    }
    const platformMessageId = `fixture-${request.segment.delivery_id}-${request.segment.segment_index}`;
    receipts.push({
      account_id: request.account_id,
      source_message_id: request.source_message_id,
      delivery_id: request.segment.delivery_id,
      segment_index: request.segment.segment_index,
      text: request.segment.text,
      platform_message_id: platformMessageId,
    });
    if (receipts.length > 256) receipts.splice(0, receipts.length - 256);
    // 平台已经实收，在返回 SDK 回执前允许测试通过正式入口改绑。
    if (controlledOutcome === "hold") {
      await new Promise(resolve => { releaseSend = resolve; });
    }
    return platformMessageId;
  },
};

let server;
const management = createPluginRuntimeManagement({
  service: "channel-fixture",
  logger,
  readJson,
  channels: { [providerId]: handler },
  shutdown: async () => closeHttpServer(server),
});

function sendJson(response, status, value) {
  const body = JSON.stringify(value);
  response.writeHead(status, { "content-type": "application/json; charset=utf-8", "content-length": Buffer.byteLength(body) });
  response.end(body);
}

function authenticate(request) {
  verifyLocalRuntimeControlRequest(request);
  verifyRuntimeControlToken(request.headers["x-local-token"], management.token);
}

server = http.createServer(async (request, response) => {
  try {
    const pathname = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    if (await management.handleRequest(request, response, pathname)) {
      if (pathname === "/internal/plugin/channels/events" && request.method === "GET"
          && response.statusCode === 200 && !response.destroyed) {
        eventStreamStarts += 1;
        eventStreamActive += 1;
        response.once("close", () => { eventStreamActive -= 1; });
      }
      return;
    }
    if (!["/test/channels/inbound", "/test/channels/send-outcome", "/test/channels/sends", "/test/channels/connections"].includes(pathname)) {
      response.writeHead(404).end();
      return;
    }
    authenticate(request);
    if (pathname === "/test/channels/inbound") {
      if (request.method !== "POST") throw Object.assign(new Error("inbound 只接受 POST"), { statusCode: 405 });
      if (!channelContext) throw Object.assign(new Error("Fixture 尚未收到账号 reconcile"), { statusCode: 409 });
      const payload = await readJson(request);
      if (payload.provider_id !== providerId || !payload.event || payload.event.kind !== "message") {
        throw Object.assign(new Error("inbound 必须提供匹配 provider_id 的规范化 message event"), { statusCode: 422 });
      }
      await channelContext.emit({
        event_id: payload.event.event_id ?? randomUUID(),
        occurred_at: payload.event.occurred_at ?? new Date().toISOString(),
        ...payload.event,
      });
      sendJson(response, 200, { accepted: true, provider_id: providerId });
      return;
    }
    if (pathname === "/test/channels/send-outcome") {
      if (request.method !== "POST") throw Object.assign(new Error("send-outcome 只接受 POST"), { statusCode: 405 });
      const payload = await readJson(request);
      const segment = payload.segment_index ?? 0;
      if (payload.outcome === "release" && releaseSend) {
        releaseSend();
        releaseSend = undefined;
      } else if (["unknown", "failed", "hold"].includes(payload.outcome)
          && Number.isSafeInteger(segment) && segment >= 0 && !nextSendOutcome && !releaseSend) {
        nextSendOutcome = { outcome: payload.outcome, segment_index: segment };
      } else {
        throw Object.assign(new Error("send-outcome 必须指定唯一的一次性分段结果或释放已挂起的回执"), { statusCode: 409 });
      }
      sendJson(response, 200, { accepted: true, outcome: payload.outcome });
      return;
    }
    if (request.method !== "GET") throw Object.assign(new Error("Fixture 观察端点只接受 GET"), { statusCode: 405 });
    if (pathname === "/test/channels/sends") {
      sendJson(response, 200, {
        instance_id: management.identity.instance_id,
        attempts: sendAttempts,
        receipts,
        next_send_outcome: nextSendOutcome?.outcome ?? null,
      });
      return;
    }
    sendJson(response, 200, {
      instance_id: management.identity.instance_id,
      provider_id: providerId,
      active: active.size,
      starts,
      stops,
      event_stream_starts: eventStreamStarts,
      event_stream_active: eventStreamActive,
      accounts: [...active.keys()].sort(),
    });
  } catch (error) {
    sendJson(response, error.statusCode ?? 500, { error: error.message });
  }
});

await new Promise((resolve, reject) => {
  server.once("error", reject);
  server.listen(management.port, "127.0.0.1", resolve);
});
