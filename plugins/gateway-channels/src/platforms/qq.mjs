import { randomUUID } from "node:crypto";

import axios from "axios";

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


function qqSecrets(value, proxyUrl) {
  return [value.appId, value.appSecret, proxyUrl].filter(Boolean);
}

function verifiedIdentity(value) {
  const id = value?.id ?? value?.openid ?? value?.user_openid;
  const name = value?.username ?? value?.name ?? value?.nick;
  return {
    platform_identity: safeIdentifier(String(id ?? ""), "QQ 机器人身份"),
    display_name: safeIdentifier(String(name ?? id ?? ""), "QQ 机器人名称"),
  };
}

async function loadSdk() {
  return import("@tencent-connect/qqbot-nodejs");
}

export async function verifyQqCredentials({
  credentials: raw, proxyUrl, signal, runtimeLogger, sdk: suppliedSdk,
}) {
  const value = credentials({ app_id: raw.appId, app_secret: raw.appSecret });
  if (proxyUrl) {
    throw failure("proxy_not_supported", "QQ 官方 SDK 不支持显式代理，未发起任何平台请求");
  }
  const secrets = qqSecrets(value);
  try {
    abortError(signal);
    const sdk = suppliedSdk ?? await loadSdk();
    const bot = new sdk.QQBot({
      appId: value.appId,
      appSecret: value.appSecret,
      tokenPrefetch: "sync",
      reconnect: { maxAttempts: 0 },
      logger: sdkLogger(runtimeLogger, secrets),
    });
    const identity = verifiedIdentity(await bot.api.get("/users/@me"));
    abortError(signal);
    return { account: identity, parameters: {} };
  } catch (error) {
    throw providerError(error, { secrets, code: "qq_authorization_failed" });
  }
}

export async function createQqQr({ flow, proxyUrl, signal, runtimeLogger, sdk: suppliedSdk }) {
  if (proxyUrl) {
    throw failure("proxy_not_supported", "QQ 官方扫码 SDK 不支持显式代理，未发起任何平台请求");
  }
  abortError(signal);
  const controller = new AbortController();
  const sdk = suppliedSdk ?? await import("@tencent-connect/qqbot-connector");
  abortError(signal);
  let resolveFirstUpdate;
  const firstUpdate = new Promise(resolve => { resolveFirstUpdate = resolve; });
  const wake = () => resolveFirstUpdate();
  const finish = async (appId, appSecret) => {
    const verified = await verifyQqCredentials({
      credentials: { appId, appSecret }, signal, runtimeLogger,
    });
    flow.status = "save_ready";
    flow.nextAction = "confirm";
    flow.material = {
      account: verified.account,
      parameters: verified.parameters,
      credentials: { app_id: appId, app_secret: appSecret },
    };
  };
  const dispose = sdk.startQrConnect({
    onQrDisplayed(url) {
      try {
        const parsed = new URL(url);
        requireValue(parsed.protocol === "https:" && parsed.hostname === "q.qq.com"
          && parsed.pathname === "/qqbot/openclaw/connect.html" && !parsed.username && !parsed.password,
        "qq_qr_invalid", "QQ 扫码地址不可信");
        void qrCodeData(parsed.href).then(data => {
          flow.authorizationUri = parsed.href;
          flow.qrCodeData = data;
          wake();
        }, error => {
          flow.error = providerError(error, { code: "qq_qr_encoding_failed" });
          controller.abort(flow.error);
          wake();
        });
        return;
      } catch (error) {
        flow.error = providerError(error, { code: "qq_qr_invalid" });
        controller.abort(flow.error);
      }
      wake();
    },
    onQrExpired() {
      flow.status = "expired";
      flow.nextAction = "done";
      flow.material = undefined;
      controller.abort();
      wake();
    },
    onSuccess(values) {
      if (!Array.isArray(values) || values.length !== 1) {
        flow.error = failure("qq_qr_credentials_invalid", "QQ 扫码未返回唯一应用凭据");
        wake();
        return;
      }
      const [{ appId, appSecret }] = values;
      void finish(appId, appSecret).catch(error => { flow.error = error; }).finally(wake);
    },
    onFailure(error) {
      if (!controller.signal.aborted) flow.error = providerError(error, { code: "qq_qr_failed" });
      wake();
    },
  }, {
    source: "backyard",
    signal: AbortSignal.any([controller.signal, signal]),
    displayQrCodeToConsole: false,
  });
  flow.expiresAt = Date.now() + 5 * 60_000;
  flow.cancel = () => { dispose(); controller.abort(); wake(); };
  flow.poll = async (pollSignal) => {
    abortError(pollSignal);
    if (flow.error) throw flow.error;
  };
  abortError(signal);
  await new Promise((resolve, reject) => {
    const abort = () => { cleanup(); reject(signal.reason ?? new Error("QQ 扫码注册已取消")); };
    const cleanup = () => signal.removeEventListener("abort", abort);
    firstUpdate.then(() => { cleanup(); resolve(); });
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
  if (flow.error) throw flow.error;
}

export class QqAccountConnection {
  constructor({ account, proxyUrl, runtimeLogger, emit, sdk }) {
    this.account = account;
    this.proxyUrl = proxyUrl;
    this.runtimeLogger = runtimeLogger;
    this.emit = emit;
    this.sdk = sdk;
    this.controller = new AbortController();
    this.startTask = null;
    this.bot = null;
    this.identity = null;
    this.http = axios.create({ proxy: false, timeout: 15_000 });
  }

  secrets() {
    const value = credentials(this.account.credentials);
    return qqSecrets(value, this.proxyUrl);
  }

  async start(signal) {
    const value = credentials(this.account.credentials);
    const secrets = qqSecrets(value, this.proxyUrl);
    if (this.proxyUrl) {
      throw failure("proxy_not_supported", "QQ 官方 SDK 不支持显式代理，未发起任何平台请求");
    }
    try {
      const sdk = this.sdk ?? await loadSdk();
      const logger = sdkLogger(this.runtimeLogger, secrets);
      const publish = (state, error) => {
        void this.emitStatus(state, error)
          .catch(statusError => logger.error("QQ 状态发布失败", statusError));
      };
      const bot = new sdk.QQBot({
        appId: value.appId,
        appSecret: value.appSecret,
        accountId: this.account.account_id,
        tokenPrefetch: "sync",
        reconnect: { maxAttempts: 8 },
        logger,
      });
      this.bot = bot;
      this.identity = verifiedIdentity(await bot.api.get("/users/@me"));
      requireValue(this.identity.platform_identity === this.account.platform_identity,
        "platform_identity_changed", "QQ 凭据对应的机器人身份与保存账号不一致");
      bot.on("message", (_context, message) => {
        void this.receive(message).catch(error => {
          logger.error("QQ 消息处理失败", error);
        });
      });
      bot.on("connection", state => {
        if (this.controller.signal.aborted) return;
        if (state === "connected") publish("connected");
        else if (["connecting", "resuming"].includes(state)) publish("connecting");
        else if (state === "disconnected") publish("failed",
          failure("qq_connection_lost", "QQ 接收连接已断开", true));
      });
      bot.on("error", error => {
        logger.error("QQ SDK 连接错误", error);
        if (!this.controller.signal.aborted) publish("failed",
          providerError(error, { secrets, code: "qq_connection_failed", retryable: true }));
      });
      const combined = AbortSignal.any([signal, this.controller.signal]);
      this.startTask = bot.start(combined).catch(error => {
        if (!combined.aborted) {
          logger.error("QQ SDK 运行任务失败", error);
          publish("failed", providerError(error, {
            secrets, code: "qq_connection_failed", retryable: true,
          }));
        }
      });
      await this.waitForConnected(combined);
    } catch (error) {
      this.bot?.stop();
      this.bot = null;
      throw providerError(error, { secrets, code: "qq_connection_failed", retryable: true });
    }
  }

  async waitForConnected(signal) {
    if (this.bot?.connectionState === "connected") return;
    await new Promise((resolve, reject) => {
      const ready = () => { cleanup(); resolve(); };
      const failed = error => { cleanup(); reject(error); };
      const abort = () => failed(signal.reason ?? new Error("QQ 账号连接已取消"));
      const timer = setTimeout(() => failed(
        failure("qq_connection_timeout", "QQ 连接建立超时", true)), 15_000);
      const cleanup = () => {
        clearTimeout(timer);
        this.bot?.off("ready", ready);
        this.bot?.off("error", failed);
        signal.removeEventListener("abort", abort);
      };
      this.bot.on("ready", ready);
      this.bot.on("error", failed);
      signal.addEventListener("abort", abort, { once: true });
      if (signal.aborted) abort();
    });
  }

  async receive(message) {
    if (this.controller.signal.aborted) return;
    if (!message || !["C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"].includes(message.rawEventType)) return;
    if (!message.author?.id || message.author.isBot || message.senderIsBot
        || message.author.id === this.identity?.platform_identity) return;
    const direct = message.rawEventType === "C2C_MESSAGE_CREATE" && message.kind === "c2c";
    const group = message.rawEventType === "GROUP_AT_MESSAGE_CREATE" && message.kind === "group";
    if (!direct && !group) return;
    const occurredAt = isoTime(message.timestamp);
    const occurredAtMs = Date.parse(occurredAt);
    const conversationId = direct ? message.author.id : safeIdentifier(message.groupOpenid, "QQ 群聊身份");
    const sourceMessageId = safeIdentifier(message.messageId, "QQ 消息身份");
    await this.emit({
      event_id: sourceMessageId,
      occurred_at: occurredAt,
      kind: "message",
      account_id: this.account.account_id,
      message: {
        source_message_id: sourceMessageId,
        platform_event_type: message.rawEventType,
        occurred_at: occurredAt,
        conversation: {
          conversation_kind: direct ? "direct" : "group",
          conversation_id: conversationId,
          display_name: direct ? (message.author.name ?? message.author.id) : conversationId,
        },
        sender: {
          sender_id: message.author.id,
          display_name: message.author.name ?? message.author.id,
          is_self: false,
          is_bot: false,
        },
        text: boundedText(message.content, 32_000),
        trigger_kind: direct ? "direct_text" : "group_mention_text",
        mention_verified: group,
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
          code: error.code ?? "qq_connection_failed",
          message: error.message,
          retryable: !!error.retryable,
        } } : {}),
      },
    });
  }

  async send(request, signal) {
    abortError(signal);
    requireValue(this.bot?.connectionState === "connected",
      "account_not_connected", "QQ 账号当前未连接", false, "failed");
    const targetId = safeIdentifier(request.conversation?.conversation_id, "QQ 会话身份");
    const scope = request.conversation?.conversation_kind === "direct" ? "users" : "groups";
    const sourceMessageId = request.source_message_id;
    if (sourceMessageId) {
      requireValue(Number.isSafeInteger(request.segment.source_sequence) && request.segment.source_sequence > 0,
        "source_sequence_required", "QQ 来源回复缺少原来源发送序号", false, "failed");
    }
    try {
      // SDK 继续管理账号和 token；sendText 没有单次取消入口，文本 POST 用公开 REST 合同。
      const token = await this.bot.api.getToken();
      abortError(signal);
      const response = await this.http.post(
        `https://api.sgroup.qq.com/v2/${scope}/${encodeURIComponent(targetId)}/messages`,
        { content: request.segment.text, msg_type: 0,
          ...(sourceMessageId ? { msg_id: safeIdentifier(sourceMessageId, "QQ 来源消息"),
            msg_seq: request.segment.source_sequence } : {}) },
        { headers: { Authorization: `QQBot ${token}` },
          signal: signal ? AbortSignal.any([signal, this.controller.signal]) : this.controller.signal },
      );
      return safeIdentifier(response.data?.id, "QQ 发送回执");
    } catch (error) {
      const status = error?.response?.status;
      const deterministic = Number.isInteger(status) && status >= 400 && status < 500;
      const normalized = deterministic ? failure("qq_rejected",
        `QQ 拒绝发送: HTTP ${status}, code=${error.response.data?.code ?? "unknown"}, `
          + `message=${String(error.response.data?.message ?? error.message).slice(0, 512)}`,
        false, "failed") : error;
      throw providerError(normalized, {
        secrets: this.secrets(),
        code: deterministic ? "qq_rejected" : "qq_send_unknown",
        retryable: !deterministic,
        deliveryOutcome: deterministic ? "failed" : "unknown",
      });
    }
  }

  async close() {
    this.controller.abort(new Error("QQ 账号连接正在停止"));
    this.bot?.stop();
    await this.startTask;
    this.bot = null;
  }
}

export const qqTextLimits = Object.freeze({
  max_segment_characters: 5000,
});
