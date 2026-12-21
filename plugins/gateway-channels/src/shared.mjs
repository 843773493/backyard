import { formatWithOptions } from "node:util";

import { PluginChannelError } from "@backyard/plugin-sdk/channels";
import {
  failureMessage,
  formatFailureDiagnostic,
  redactFailureText,
} from "@backyard/plugin-sdk/failures";
import QRCode from "qrcode";

export const failure = (code, message, retryable = false, deliveryOutcome = "unknown") =>
  new PluginChannelError(code, message, retryable, { deliveryOutcome });

export function requireValue(condition, code, message, retryable = false, deliveryOutcome = "unknown") {
  if (!condition) throw failure(code, message, retryable, deliveryOutcome);
}

export function safeIdentifier(value, name) {
  requireValue(typeof value === "string" && value.length > 0 && value.length <= 2048,
    "invalid_platform_event", `${name} 缺少有效平台标识`);
  return value;
}

export function isoTime(value = Date.now()) {
  const date = value instanceof Date ? value : new Date(value);
  requireValue(Number.isFinite(date.valueOf()), "invalid_platform_event", "平台事件时间无效");
  return date.toISOString();
}

export function boundedText(value, maximum, field = "文本") {
  requireValue(typeof value === "string" && value.trim().length > 0,
    "unsupported_message", `${field}为空或不是文本`);
  requireValue([...value].length <= maximum, "platform_text_too_long", `${field}超过平台限制`);
  return value;
}

export async function qrCodeData(value) {
  requireValue(typeof value === "string" && value.length > 0,
    "registration_qr_invalid", "平台注册没有返回有效二维码内容");
  return QRCode.toDataURL(value, { type: "image/png", errorCorrectionLevel: "M", margin: 2, width: 256 });
}

export function credentials(value) {
  requireValue(value && typeof value.app_id === "string" && value.app_id.length > 0
    && typeof value.app_secret === "string" && value.app_secret.length > 0,
  "authorization_required", "账号缺少 App ID 或 App Secret");
  return { appId: value.app_id, appSecret: value.app_secret };
}

export function providerError(error, {
  secrets = [], code = "platform_operation_failed", retryable = false, deliveryOutcome = "unknown",
} = {}) {
  const inheritedOutcome = error instanceof PluginChannelError ? error.deliveryOutcome : undefined;
  return new PluginChannelError(
    error instanceof PluginChannelError ? error.code : code,
    failureMessage(error, { secrets }),
    error instanceof PluginChannelError ? error.retryable : retryable,
    { deliveryOutcome: inheritedOutcome === "failed" ? "failed" : deliveryOutcome },
  );
}

export function accountStatus(accountId, connectionState, error, secrets = []) {
  return {
    account_id: accountId,
    connection_state: connectionState,
    ...(error ? { failure: {
      code: error instanceof PluginChannelError ? error.code : "platform_connection_failed",
      message: failureMessage(error, { secrets }),
      retryable: error instanceof PluginChannelError && error.retryable,
    } } : {}),
  };
}

function diagnostic(value, secrets) {
  if (value instanceof Error) return formatFailureDiagnostic(value, { secrets });
  return redactFailureText(formatWithOptions({ colors: false, depth: 4 }, value), secrets);
}

/** 将第三方 SDK 日志收敛到受管 runtime logger，并在进入日志 owner 前移除账号秘密。 */
export function sdkLogger(runtimeLogger, secrets = []) {
  const write = (level, values) => runtimeLogger[level](...values.map(value => diagnostic(value, secrets)));
  return Object.freeze({
    debug: (...values) => write("debug", values),
    info: (...values) => write("info", values),
    warn: (...values) => write("warning", values),
    warning: (...values) => write("warning", values),
    error: (...values) => write("error", values),
    trace: (...values) => write("debug", values),
  });
}

export function registrationIdentity(context) {
  return {
    package_id: context.providerIdentity.package_id,
    package_version: context.providerIdentity.package_version,
    plugin_id: context.providerIdentity.plugin_id,
    provider_id: context.providerIdentity.provider_id,
  };
}

export function abortError(signal) {
  if (signal?.aborted) throw signal.reason ?? new Error("操作已取消");
}

export function combineSignals(...signals) {
  const active = signals.filter(Boolean);
  return active.length === 1 ? active[0] : AbortSignal.any(active);
}
