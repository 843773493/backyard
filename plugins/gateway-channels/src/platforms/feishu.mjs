import { createHash, randomUUID } from "node:crypto";
import { AsyncLocalStorage } from "node:async_hooks";

import axios from "axios";
import { HttpsProxyAgent } from "https-proxy-agent";

import {
  abortError,
  boundedText,
  credentials,
  failure,
  isoTime,
  providerError,
  qrCodeData,
  requireValue,
  safeIdentifier,
  sdkLogger,
} from "../shared.mjs";

const REGISTRATION_ENDPOINT = "/oauth/v1/app/registration";
const sendSignal = new AsyncLocalStorage();
const REGISTRATION_DOMAINS = Object.freeze({
  feishu: "https://accounts.feishu.cn",
  lark: "https://accounts.larksuite.com",
});

function deliveryUuid(segment) {
  return createHash("sha256")
    .update(segment.delivery_id)
    .update("\0")
    .update(String(segment.segment_index ?? 0))
    .digest("hex")
    .slice(0, 32);
}

function rejectionMessage(value, fallback) {
  const code = Number.isSafeInteger(value?.code) ? value.code : undefined;
  const message = typeof value?.msg === "string"
    ? value.msg.trim().replace(/\s+/g, " ").slice(0, 512)
    : "";
  if (code === undefined && !message) return fallback;
  return `飞书拒绝发送: ${[
    ...(code === undefined ? [] : [`code=${code}`]),
    ...(message ? [`message=${message}`] : []),
  ].join(", ")}`;
}

function feishuSecrets(value, proxyUrl) {
  return [value.appId, value.appSecret, proxyUrl].filter(Boolean);
}

function checkedProxy(proxyUrl) {
  if (!proxyUrl) return undefined;
  const parsed = new URL(proxyUrl);
  requireValue(["http:", "https:"].includes(parsed.protocol),
    "proxy_invalid", "飞书显式代理必须使用 HTTP 或 HTTPS URL");
  return new HttpsProxyAgent(parsed);
}

export function createFeishuHttp({ proxyUrl, signal } = {}) {
  const agent = checkedProxy(proxyUrl);
  const http = axios.create({
    proxy: false,
    timeout: 15_000,
    ...(agent ? { httpAgent: agent, httpsAgent: agent } : {}),
  });
  http.interceptors.request.use(config => {
    const signals = [signal, sendSignal.getStore(), config.signal].filter(Boolean);
    return { ...config, ...(signals.length ? { signal: AbortSignal.any(signals) } : {}) };
  });
  http.interceptors.response.use(response => response.data);
  return { http, agent };
}

async function loadSdk() {
  return import("@larksuiteoapi/node-sdk");
}

function sdkDomain(sdk, domain) {
  return domain === "lark" ? sdk.Domain.Lark : sdk.Domain.Feishu;
}

function verifiedIdentity(response) {
  requireValue(response?.code === 0 && response.bot && typeof response.bot.open_id === "string",
    "feishu_identity_unavailable", "飞书未返回真实机器人身份");
  const account = {
    platform_identity: safeIdentifier(response.bot.open_id, "飞书机器人身份"),
    display_name: safeIdentifier(response.bot.app_name ?? response.bot.open_id, "飞书机器人名称"),
  };
  if (typeof response.bot.tenant_key === "string" && response.bot.tenant_key) {
    account.tenant_id = response.bot.tenant_key;
  }
  return account;
}

async function identityFromClient(client, signal) {
  abortError(signal);
  const response = await client.request({ url: "/open-apis/bot/v3/info", method: "GET" });
  abortError(signal);
  return verifiedIdentity(response);
}

export async function verifyFeishuCredentials({
  credentials: raw, proxyUrl, signal, runtimeLogger, sdk: suppliedSdk, domain = "feishu",
}) {
  const value = credentials({ app_id: raw.appId, app_secret: raw.appSecret });
  const secrets = feishuSecrets(value, proxyUrl);
  try {
    const sdk = suppliedSdk ?? await loadSdk();
    const { http } = createFeishuHttp({ proxyUrl, signal });
    const client = new sdk.Client({
      appId: value.appId,
      appSecret: value.appSecret,
      domain: sdkDomain(sdk, domain),
      httpInstance: http,
      logger: sdkLogger(runtimeLogger, secrets),
      loggerLevel: sdk.LoggerLevel.info,
      source: "backyard",
    });
    return { account: await identityFromClient(client, signal), parameters: { domain } };
  } catch (error) {
    throw providerError(error, { secrets, code: "feishu_authorization_failed" });
  }
}

function registrationUrl(value) {
  const url = new URL(value);
  requireValue(url.protocol === "https:" && !url.username && !url.password && !url.port
    && ["open.feishu.cn", "open.larksuite.com", "accounts.feishu.cn", "accounts.larksuite.com"].includes(url.hostname),
  "feishu_qr_invalid", "飞书扫码地址不可信");
  for (const key of ["from", "tp", "source", "createOnly"]) url.searchParams.delete(key);
  url.searchParams.set("from", "sdk");
  url.searchParams.set("tp", "sdk");
  url.searchParams.set("source", "node-sdk/backyard");
  url.searchParams.set("createOnly", "true");
  return url.href;
}

async function registrationPost(http, domain, fields, signal) {
  const result = await http.post(`${REGISTRATION_DOMAINS[domain]}${REGISTRATION_ENDPOINT}`,
    new URLSearchParams(fields).toString(), {
      headers: { "content-type": "application/x-www-form-urlencoded" },
      validateStatus: status => status >= 200 && status < 500,
      signal,
    });
  requireValue(result && typeof result === "object" && !Array.isArray(result),
    "feishu_registration_invalid", "飞书注册接口返回无效结构");
  return result;
}

export async function createFeishuQr({ flow, proxyUrl, signal, runtimeLogger, sdk }) {
  const controller = new AbortController();
  const combined = AbortSignal.any([signal, controller.signal]);
  const { http } = createFeishuHttp({ proxyUrl, signal: combined });
  let domain = "feishu";
  let interval = 5000;
  let deviceCode;
  let nextPollAt = 0;
  const init = await registrationPost(http, domain, { action: "init" }, combined);
  requireValue(Array.isArray(init.supported_auth_methods) && init.supported_auth_methods.includes("client_secret"),
    "feishu_registration_unavailable", "飞书 PersonalAgent 注册不支持 client_secret");
  const begin = await registrationPost(http, domain, {
    action: "begin",
    archetype: "PersonalAgent",
    auth_method: "client_secret",
    request_user_info: "open_id",
  }, combined);
  deviceCode = safeIdentifier(begin.device_code, "飞书注册 device_code");
  interval = (Number.isSafeInteger(begin.interval) ? Math.min(60, Math.max(1, begin.interval)) : 5) * 1000;
  flow.expiresAt = Date.now()
    + (Number.isSafeInteger(begin.expires_in) ? Math.min(3600, Math.max(1, begin.expires_in)) : 600) * 1000;
  flow.authorizationUri = registrationUrl(begin.verification_uri_complete);
  flow.qrCodeData = await qrCodeData(flow.authorizationUri);
  nextPollAt = Date.now() + interval;
  flow.nextPollAt = nextPollAt;
  flow.cancel = () => {
    controller.abort(new Error("飞书扫码注册已取消"));
    deviceCode = undefined;
    flow.material = undefined;
  };
  flow.poll = async pollSignal => {
    if (flow.status !== "waiting") return;
    if (Date.now() >= flow.expiresAt) {
      flow.status = "expired";
      flow.nextAction = "done";
      flow.cancel();
      return;
    }
    if (Date.now() < nextPollAt) return;
    requireValue(deviceCode, "feishu_registration_invalid", "飞书注册操作缺少 device_code");
    const pollCombined = AbortSignal.any([combined, pollSignal]);
    const result = await registrationPost(http, domain,
      { action: "poll", device_code: deviceCode }, pollCombined);
    abortError(pollCombined);
    if (result.user_info?.tenant_brand === "lark" && domain !== "lark") {
      domain = "lark";
      nextPollAt = Date.now();
      flow.nextPollAt = nextPollAt;
      return;
    }
    if (typeof result.client_id === "string" && typeof result.client_secret === "string"
        && result.client_id && result.client_secret) {
      const verified = await verifyFeishuCredentials({
        credentials: { appId: result.client_id, appSecret: result.client_secret },
        proxyUrl,
        signal: pollCombined,
        runtimeLogger,
        sdk,
        domain,
      });
      flow.status = "save_ready";
      flow.nextAction = "confirm";
      flow.material = {
        account: verified.account,
        parameters: verified.parameters,
        credentials: { app_id: result.client_id, app_secret: result.client_secret },
      };
      deviceCode = undefined;
      return;
    }
    if (result.error === "authorization_pending") {
      nextPollAt = Date.now() + interval;
    } else if (result.error === "slow_down") {
      interval = Math.min(60_000, interval + 5000);
      nextPollAt = Date.now() + interval;
    } else if (result.error === "access_denied") {
      flow.status = "rejected";
      flow.nextAction = "done";
      flow.cancel();
      return;
    } else if (result.error === "expired_token") {
      flow.status = "expired";
      flow.nextAction = "done";
      flow.cancel();
      return;
    } else {
      throw failure("feishu_registration_failed",
        result.error_description ?? result.error ?? "飞书注册接口返回未知失败");
    }
    flow.nextPollAt = nextPollAt;
  };
}

export function parseTextMessage(packet, botOpenId) {
  const envelope = packet?.event ?? packet;
  const message = envelope?.message;
  const sender = envelope?.sender;
  if (!message || !sender || ["app", "bot"].includes(sender.sender_type)) return null;
  if (message.message_type !== "text" || !["p2p", "group"].includes(message.chat_type)) return null;
  const mentions = Array.isArray(message.mentions) ? message.mentions : [];
  const mentioned = mentions.some(item => item?.id?.open_id === botOpenId);
  if (message.chat_type === "group" && !mentioned) return null;
  let body;
  try { body = JSON.parse(message.content); }
  catch { throw failure("feishu_message_invalid", "飞书文本消息 content 不是合法 JSON"); }
  if (typeof body?.text !== "string" || !body.text.trim()) return null;
  const senderId = sender.sender_id?.open_id ?? sender.sender_id?.user_id;
  if (senderId === botOpenId) return null;
  const sourceMessageId = safeIdentifier(message.message_id, "飞书消息身份");
  const occurredAt = isoTime(Number(message.create_time));
  return {
    eventId: packet?.header?.event_id ?? packet?.event_id ?? sourceMessageId,
    sourceMessageId,
    occurredAt,
    conversationId: safeIdentifier(message.chat_id, "飞书会话身份"),
    conversationKind: message.chat_type === "p2p" ? "direct" : "group",
    topicId: message.thread_id ? safeIdentifier(message.root_id ?? message.message_id, "飞书话题根消息") : undefined,
    tenantId: packet?.header?.tenant_key ?? packet?.tenant_key ?? sender.tenant_key,
    senderId: safeIdentifier(senderId, "飞书发送者身份"),
    senderName: sender.sender_name ?? senderId,
    text: boundedText(body.text, 20_000),
    mentioned,
  };
}

export class FeishuAccountConnection {
  constructor({ account, proxyUrl, runtimeLogger, emit, sdk }) {
    this.account = account;
    this.proxyUrl = proxyUrl;
    this.runtimeLogger = runtimeLogger;
    this.emit = emit;
    this.sdk = sdk;
    this.controller = new AbortController();
    this.ws = null;
    this.client = null;
    this.identity = null;
  }

  secrets() {
    const value = credentials(this.account.credentials);
    return feishuSecrets(value, this.proxyUrl);
  }

  async start(signal) {
    const value = credentials(this.account.credentials);
    const secrets = feishuSecrets(value, this.proxyUrl);
    const domain = this.account.parameters?.domain === "lark" ? "lark" : "feishu";
    const combined = AbortSignal.any([signal, this.controller.signal]);
    try {
      const sdk = this.sdk ?? await loadSdk();
      const logger = sdkLogger(this.runtimeLogger, secrets);
      const { http, agent } = createFeishuHttp({ proxyUrl: this.proxyUrl, signal: combined });
      const client = new sdk.Client({
        appId: value.appId,
        appSecret: value.appSecret,
        domain: sdkDomain(sdk, domain),
        httpInstance: http,
        logger,
        loggerLevel: sdk.LoggerLevel.info,
        source: "backyard",
      });
      this.client = client;
      this.identity = await identityFromClient(client, combined);
      requireValue(this.identity.platform_identity === this.account.platform_identity,
        "platform_identity_changed", "飞书凭据对应的机器人身份与保存账号不一致");
      const dispatcher = new sdk.EventDispatcher({ logger, loggerLevel: sdk.LoggerLevel.info }).register({
        "im.message.receive_v1": async packet => {
          try {
            const message = parseTextMessage(packet, this.identity.platform_identity);
            if (message) await this.receive(message);
            return { code: 0 };
          } catch (error) {
            logger.error("飞书消息处理失败", error);
            throw error;
          }
        },
      });
      let resolveReady;
      let rejectReady;
      const ready = new Promise((resolve, reject) => { resolveReady = resolve; rejectReady = reject; });
      const ws = new sdk.WSClient({
        appId: value.appId,
        appSecret: value.appSecret,
        domain: sdkDomain(sdk, domain),
        httpInstance: http,
        agent,
        logger,
        loggerLevel: sdk.LoggerLevel.info,
        autoReconnect: true,
        handshakeTimeoutMs: 10_000,
        source: "backyard",
        onReady: () => resolveReady(),
        onError: error => {
          const safe = providerError(error, { secrets, code: "feishu_connection_failed", retryable: true });
          rejectReady(safe);
          void this.emitStatus("failed", safe).catch(statusError => logger.error("飞书状态发布失败", statusError));
        },
        onReconnecting: () => void this.emitStatus("connecting")
          .catch(error => logger.error("飞书状态发布失败", error)),
        onReconnected: () => void this.emitStatus("connected")
          .catch(error => logger.error("飞书状态发布失败", error)),
      });
      this.ws = ws;
      const started = Promise.all([ws.start({ eventDispatcher: dispatcher }), ready]);
      await new Promise((resolve, reject) => {
        const finish = (callback, value) => { cleanup(); callback(value); };
        const abort = () => finish(reject,
          combined.reason ?? new Error("飞书账号连接已取消"));
        const timer = setTimeout(() => finish(reject,
          failure("feishu_connection_timeout", "飞书连接建立超时", true)), 15_000);
        const cleanup = () => {
          clearTimeout(timer);
          combined.removeEventListener("abort", abort);
        };
        started.then(value => finish(resolve, value), error => finish(reject, error));
        combined.addEventListener("abort", abort, { once: true });
        if (combined.aborted) abort();
      });
      requireValue(ws.getConnectionStatus().state === "connected",
        "feishu_connection_failed", "飞书长连接未进入 connected", true);
    } catch (error) {
      this.ws?.close({ force: true });
      this.ws = null;
      this.client = null;
      throw providerError(error, { secrets, code: "feishu_connection_failed", retryable: true });
    }
  }

  async receive(message) {
    await this.emit({
      event_id: safeIdentifier(String(message.eventId), "飞书事件身份"),
      occurred_at: message.occurredAt,
      kind: "message",
      account_id: this.account.account_id,
      message: {
        source_message_id: message.sourceMessageId,
        platform_event_type: "im.message.receive_v1",
        occurred_at: message.occurredAt,
        conversation: {
          ...(message.tenantId ? { tenant_id: message.tenantId } : {}),
          conversation_kind: message.conversationKind,
          conversation_id: message.conversationId,
          ...(message.topicId ? { topic_id: message.topicId } : {}),
          display_name: message.conversationId,
        },
        sender: {
          sender_id: message.senderId,
          display_name: message.senderName,
          is_self: false,
          is_bot: false,
        },
        text: message.text,
        trigger_kind: message.conversationKind === "direct" ? "direct_text" : "group_mention_text",
        mention_verified: message.conversationKind === "group" && message.mentioned,
        historical: false,
      },
    });
  }

  async emitStatus(connectionState, error) {
    await this.emit({
      event_id: randomUUID(),
      occurred_at: new Date().toISOString(),
      kind: "account_status",
      account_id: this.account.account_id,
      account_status: {
        account_id: this.account.account_id,
        connection_state: connectionState,
        ...(error ? { failure: {
          code: error.code ?? "feishu_connection_failed",
          message: error.message,
          retryable: !!error.retryable,
        } } : {}),
      },
    });
  }

  async send(request, signal) {
    abortError(signal);
    requireValue(this.ws?.getConnectionStatus().state === "connected",
      "account_not_connected", "飞书账号当前未连接", false, "failed");
    const chatId = safeIdentifier(request.conversation?.conversation_id, "飞书会话身份");
    try {
      const data = {
        content: JSON.stringify({ text: request.segment.text }),
        msg_type: "text",
        uuid: deliveryUuid(request.segment),
      };
      // 话题必须保持原话题归属；普通聊天直接按 chat_id 发送，允许持续通知。
      const response = await sendSignal.run(signal, () => request.conversation?.topic_id
        ? this.client.im.v1.message.reply({
          path: { message_id: safeIdentifier(request.conversation.topic_id, "飞书话题根消息") },
          data: { ...data, reply_in_thread: true },
        })
        : this.client.im.v1.message.create({
          params: { receive_id_type: "chat_id" }, data: { ...data, receive_id: chatId },
        }));
      if (response?.code !== 0) {
        throw failure("feishu_rejected", rejectionMessage(response, "飞书拒绝发送"), false, "failed");
      }
      return safeIdentifier(response?.data?.message_id, "飞书发送回执");
    } catch (error) {
      const responseStatus = error?.response?.status;
      const deterministic = error?.deliveryOutcome === "failed"
        || (Number.isInteger(responseStatus) && responseStatus >= 400 && responseStatus < 500);
      const normalized = deterministic && error?.response?.data
        ? failure(
          "feishu_rejected",
          rejectionMessage(error.response.data, "飞书拒绝发送"),
          false,
          "failed",
        )
        : error;
      throw providerError(normalized, {
        secrets: this.secrets(),
        code: deterministic ? "feishu_rejected" : "feishu_send_unknown",
        retryable: !deterministic,
        deliveryOutcome: deterministic ? "failed" : "unknown",
      });
    }
  }

  async close() {
    this.controller.abort(new Error("飞书账号连接正在停止"));
    this.ws?.close({ force: true });
    this.ws = null;
    this.client = null;
  }
}

export const feishuTextLimits = Object.freeze({
  max_segment_characters: 20_000,
});
