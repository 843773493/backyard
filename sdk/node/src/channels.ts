import type { IncomingMessage, ServerResponse } from "node:http";
import type { DescMessage, JsonValue } from "@bufbuild/protobuf";
import type { PluginRuntimeIdentity } from "./runtime.js";
import type { PluginChannelDescriptor } from "@backyard/plugin-sdk/generated-json/backyard/gateway/v2/service_plugin.js";
import type {
  ChannelAccountReconcileRequest,
  ChannelAccountRuntimeStatus,
  ChannelCredentialField,
  ChannelFailureDTO,
  ChannelProviderIdentity,
  ChannelProviderRegistration,
  ChannelProviderRegistrationsDTO,
  ChannelRegistrationFlowCallRequest,
  ChannelRegistrationFlowCallResult,
  ChannelRuntimeEventDTO,
  ChannelSendRequest,
  ChannelTextLimits,
} from "@backyard/plugin-sdk/generated-json/backyard/gateway/v2/channels.js";

import { randomUUID } from "node:crypto";
import { fromJson, toJson } from "@bufbuild/protobuf";
import { failureMessage, formatFailureDiagnostic } from "./failures.js";
import { PluginChannelDescriptorSchema } from "@backyard/plugin-sdk/generated/backyard/gateway/v2/service_plugin_pb.js";
import {
  ChannelAccountReconcileRequestSchema,
  ChannelAccountReconcileResultSchema,
  ChannelAccountRuntimeStatusSchema,
  ChannelProviderRegistrationsDTOSchema,
  ChannelRegistrationFlowCallRequestSchema,
  ChannelRegistrationFlowCallResultSchema,
  ChannelRuntimeEventDTOSchema,
  ChannelSendEventDTOSchema,
  ChannelSendRequestSchema,
  ChannelTextLimitsSchema,
} from "@backyard/plugin-sdk/generated/backyard/gateway/v2/channels_pb.js";

const CHANNEL_PATHS = new Set([
  "/internal/plugin/channels",
  "/internal/plugin/channels/registration-flows",
  "/internal/plugin/channels/accounts/reconcile",
  "/internal/plugin/channels/send",
  "/internal/plugin/channels/events",
]);

function protocol<T>(schema: DescMessage, value: unknown): T {
  return toJson(schema, fromJson(schema, value as JsonValue), {
    useProtoFieldName: true,
    alwaysEmitImplicit: true,
  }) as T;
}

function reject(message: string, statusCode = 409): never {
  throw Object.assign(new Error(message), { statusCode });
}

function sendJson(response: ServerResponse, statusCode: number, value: unknown): void {
  const body = JSON.stringify(value);
  response.writeHead(statusCode, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}

async function writeLine(response: ServerResponse, value: unknown): Promise<void> {
  if (response.destroyed || response.writableEnded) throw new Error("通道事件连接已断开");
  await new Promise<void>((resolve, rejectWrite) => {
    response.write(`${JSON.stringify(value)}\n`, error => error ? rejectWrite(error) : resolve());
  });
}

function credentialSecrets(
  fields: readonly ChannelCredentialField[], value: Record<string, string> | undefined,
): string[] {
  return fields.flatMap(field => {
    const entry = value?.[field.key];
    return field.secret && entry ? [entry] : [];
  });
}

function checkCredentials(fields: readonly ChannelCredentialField[], value: Record<string, string>): void {
  const keys = new Set(fields.map(field => field.key));
  if (Object.keys(value).some(key => !keys.has(key) || !value[key])
      || fields.some(field => field.required && !Object.hasOwn(value, field.key))) {
    reject("通道凭据输入缺少必填字段或包含未声明字段", 422);
  }
}

function operationSignal(request: IncomingMessage, response: ServerResponse) {
  const controller = new AbortController();
  const abort = () => controller.abort(new Error("原通道调用连接已断开；结果不得自动重放"));
  request.once("aborted", abort);
  response.once("close", abort);
  return {
    signal: controller.signal,
    close() {
      request.removeListener("aborted", abort);
      response.removeListener("close", abort);
    },
  };
}

export type PluginChannelRuntimeEvent = Omit<ChannelRuntimeEventDTO,
  "instance_id" | "registration_id" | "provider_id" | "stream_id" | "sequence">;

export interface PluginChannelProviderContext {
  readonly identity: PluginRuntimeIdentity;
  readonly providerIdentity: Readonly<ChannelProviderIdentity>;
  readonly registration: Readonly<ChannelProviderRegistration>;
  readonly parameters: Readonly<Record<string, unknown>>;
  readonly signal: AbortSignal;
  emit(event: PluginChannelRuntimeEvent): Promise<void>;
}

export interface PluginChannelProviderHandler {
  readonly textLimits: Readonly<ChannelTextLimits>;
  registrationFlow(
    request: Readonly<ChannelRegistrationFlowCallRequest>,
    context: PluginChannelProviderContext,
  ): Promise<ChannelRegistrationFlowCallResult>;
  reconcileAccounts(
    request: Readonly<ChannelAccountReconcileRequest>,
    context: PluginChannelProviderContext,
  ): Promise<readonly ChannelAccountRuntimeStatus[]>;
  send(
    request: Readonly<ChannelSendRequest>,
    context: PluginChannelProviderContext,
  ): Promise<string | undefined>;
}

export type PluginChannelHandlers = Readonly<Record<string, PluginChannelProviderHandler>>;

export type PluginChannelDeliveryOutcome = "failed" | "unknown";

export interface PluginChannelErrorOptions extends ErrorOptions {
  /** 仅用于 send：只有平台明确拒绝时才能声明 failed；其余情况必须保持 unknown。 */
  deliveryOutcome?: PluginChannelDeliveryOutcome;
}

export class PluginChannelError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly deliveryOutcome: PluginChannelDeliveryOutcome;

  constructor(code: string, message: string, retryable = false, options?: PluginChannelErrorOptions) {
    if (!code.trim()) throw new TypeError("通道错误 code 必须是非空字符串");
    super(message, options);
    this.name = "PluginChannelError";
    this.code = code;
    this.retryable = retryable;
    this.deliveryOutcome = options?.deliveryOutcome ?? "unknown";
  }
}

interface ProviderOwner {
  handler: PluginChannelProviderHandler;
  identity: Readonly<ChannelProviderIdentity>;
  registration: Readonly<ChannelProviderRegistration>;
}

interface EventStream {
  response: ServerResponse;
  streamId: string;
  sequence: number;
  tail: Promise<void>;
}

interface ActiveOperation {
  controller: AbortController;
  settled: Promise<void>;
  finish(): void;
}

function failure(error: unknown, secrets: readonly string[]): ChannelFailureDTO {
  return {
    code: error instanceof PluginChannelError ? error.code : "handler_failed",
    message: failureMessage(error, { secrets }),
    retryable: error instanceof PluginChannelError && error.retryable,
  };
}

function sanitizedFailure(value: ChannelFailureDTO, secrets: readonly string[]): ChannelFailureDTO {
  return { ...value, message: failureMessage(value.message, { secrets }) };
}

function checkedRequestId(request: IncomingMessage): string {
  const value = request.headers["x-request-id"];
  if (typeof value !== "string" || !value.trim()) reject("通道调用缺少 request_id", 422);
  return value;
}

function sameProviderIdentity(left: ChannelProviderIdentity | undefined, right: ChannelProviderIdentity): boolean {
  return !!left && (["package_id", "package_version", "plugin_id", "provider_id"] as const)
    .every(field => left[field] === right[field]);
}

export function createPluginChannels(
  identity: PluginRuntimeIdentity,
  providedHandlers: PluginChannelHandlers = {},
  parameters: Readonly<Record<string, unknown>> = {},
  logger: { error(...values: unknown[]): void },
) {
  const raw = JSON.parse(process.env.BACKYARD_PLUGIN_CHANNELS ?? "[]");
  if (!Array.isArray(raw)) throw new TypeError("BACKYARD_PLUGIN_CHANNELS 必须是数组");
  const declarations = raw.map(value => toJson(PluginChannelDescriptorSchema,
    fromJson(PluginChannelDescriptorSchema, value, { ignoreUnknownFields: true }),
    { useProtoFieldName: true, alwaysEmitImplicit: true }) as unknown as PluginChannelDescriptor);
  const handlers = Object.freeze({ ...providedHandlers });
  const declaredIds = new Set(declarations.map(item => item.id));
  if (declaredIds.size !== declarations.length
      || Object.keys(handlers).length !== declarations.length
      || Object.keys(handlers).some(providerId => !declaredIds.has(providerId))) {
    throw new TypeError("实际通道 handler 与插件清单不一致");
  }
  if (declarations.length && (identity.instance_scope !== "gateway" || identity.workspace_id !== null)) {
    throw new TypeError("通道 handler 只能由 Gateway 范围插件注册");
  }

  const providers = new Map<string, ProviderOwner>();
  for (const declaration of declarations) {
    if (declaration.contract_version !== 1) throw new TypeError(`通道 ${declaration.id} 的合同版本不受支持`);
    const service = identity.services.find(item => item.service_id === declaration.service_id);
    if (!service || service.service_type !== "channel" || service.protocol !== "http") {
      throw new TypeError(`通道 ${declaration.id} 没有匹配的 channel/http 服务声明`);
    }
    const handler = handlers[declaration.id];
    if (!handler || typeof handler.registrationFlow !== "function"
        || typeof handler.reconcileAccounts !== "function" || typeof handler.send !== "function") {
      throw new TypeError(`通道 ${declaration.id} 必须实现注册、账号协调和发送 handler`);
    }
    const textLimits = protocol<ChannelTextLimits>(ChannelTextLimitsSchema, handler.textLimits);
    if (!Number.isSafeInteger(textLimits.max_segment_characters) || textLimits.max_segment_characters <= 0) {
      throw new TypeError(`通道 ${declaration.id} 的文本限制必须是正整数`);
    }
    const providerIdentity = Object.freeze({
      package_id: identity.package_id,
      package_version: identity.package_version,
      plugin_id: identity.plugin_id,
      provider_id: declaration.id,
    });
    const registration = Object.freeze({
      provider_id: declaration.id,
      service_id: declaration.service_id,
      registration_id: randomUUID(),
      registration_methods: Object.freeze([...declaration.registration_methods]),
      capabilities: Object.freeze([...declaration.capabilities]),
      credential_fields: declaration.credential_fields ?? [],
      text_limits: Object.freeze(textLimits),
    }) as unknown as Readonly<ChannelProviderRegistration>;
    providers.set(declaration.id, { handler, identity: providerIdentity, registration });
  }

  const registrations = protocol<ChannelProviderRegistrationsDTO>(ChannelProviderRegistrationsDTOSchema, {
    instance_id: identity.instance_id,
    providers: [...providers.values()].map(item => item.registration),
  });
  registrations.providers ??= [];
  let eventStream: EventStream | null = null;
  const operations = new Set<ActiveOperation>();
  let closing = false;
  let closeTask: Promise<void> | null = null;

  function beginOperation(request: IncomingMessage, response: ServerResponse): ActiveOperation & { signal: AbortSignal } {
    if (closing) reject("插件通道运行实例正在关闭", 503);
    const connection = operationSignal(request, response);
    const controller = new AbortController();
    let resolveSettled!: () => void;
    let finished = false;
    const operation: ActiveOperation & { signal: AbortSignal } = {
      controller,
      signal: AbortSignal.any([connection.signal, controller.signal]),
      settled: new Promise(resolve => { resolveSettled = resolve; }),
      finish() {
        if (finished) return;
        finished = true;
        operations.delete(operation);
        connection.close();
        resolveSettled();
      },
    };
    operations.add(operation);
    return operation;
  }

  function checkedProvider(target: ChannelRegistrationFlowCallRequest["target"]): ProviderOwner {
    if (!target) reject("通道调用缺少运行实例目标", 422);
    for (const field of ["gateway_id", "package_id", "package_version", "plugin_id", "instance_id"] as const) {
      if (target[field] !== identity[field]) reject("通道调用不属于原插件实例");
    }
    const provider = providers.get(target.provider_id);
    if (!provider || target.service_id !== provider.registration.service_id
        || target.registration_id !== provider.registration.registration_id) {
      reject("通道 provider 注册已经失效");
    }
    return provider;
  }

  function emit(provider: ProviderOwner, event: PluginChannelRuntimeEvent): Promise<void> {
    const stream = eventStream;
    if (!stream || stream.response.destroyed || stream.response.writableEnded) {
      return Promise.reject(new PluginChannelError("event_stream_unavailable", "Gateway 通道事件流当前不可用", true));
    }
    const pending = stream.tail.then(async () => {
      if (stream.response.destroyed || stream.response.writableEnded) {
        throw new PluginChannelError("event_stream_unavailable", "Gateway 通道事件流已断开", true);
      }
      const sequence = stream.sequence + 1;
      const normalized = protocol<ChannelRuntimeEventDTO>(ChannelRuntimeEventDTOSchema, {
        ...event,
        instance_id: identity.instance_id,
        registration_id: provider.registration.registration_id,
        provider_id: provider.registration.provider_id,
        stream_id: stream.streamId,
        sequence,
      });
      if (!normalized.event_id || !normalized.account_id || !normalized.occurred_at
          || !["message", "account_status"].includes(normalized.kind)
          || (normalized.kind === "message") !== !!normalized.message
          || (normalized.kind === "account_status") !== !!normalized.account_status
          || (normalized.account_status && normalized.account_status.account_id !== normalized.account_id)) {
        reject("通道事件不符合类型与归属合同", 422);
      }
      await writeLine(stream.response, normalized);
      stream.sequence = sequence;
    });
    stream.tail = pending.catch(() => undefined);
    return pending;
  }

  function context(provider: ProviderOwner, signal: AbortSignal): PluginChannelProviderContext {
    return Object.freeze({
      identity,
      providerIdentity: provider.identity,
      registration: provider.registration,
      parameters,
      signal,
      emit: (event: PluginChannelRuntimeEvent) => emit(provider, event),
    });
  }

  async function invoke<T>(
    request: IncomingMessage,
    response: ServerResponse,
    secrets: readonly string[],
    call: (signal: AbortSignal) => Promise<T>,
  ): Promise<T> {
    const operation = beginOperation(request, response);
    try {
      return await call(operation.signal);
    } catch (error) {
      logger.error("插件通道 handler 失败", formatFailureDiagnostic(error, { secrets }));
      const safe = new Error(failureMessage(error, { secrets }));
      Object.assign(safe, { statusCode: Number.isInteger((error as { statusCode?: unknown })?.statusCode)
        ? (error as { statusCode: number }).statusCode : 502 });
      throw safe;
    } finally {
      operation.finish();
    }
  }

  return {
    registrations,
    handles(pathname: string) {
      return CHANNEL_PATHS.has(pathname);
    },
    async handle(
      request: IncomingMessage,
      response: ServerResponse,
      pathname: string,
      readJson: (request: AsyncIterable<Uint8Array>) => Promise<unknown>,
    ): Promise<void> {
      if (closing) reject("插件通道运行实例正在关闭", 503);
      if (pathname === "/internal/plugin/channels") {
        if (request.method !== "GET") reject("通道注册表只接受 GET", 405);
        sendJson(response, 200, registrations);
        return;
      }
      if (pathname === "/internal/plugin/channels/events") {
        if (request.method !== "GET") reject("通道事件流只接受 GET", 405);
        const previous = eventStream;
        const stream: EventStream = {
          response,
          streamId: randomUUID(),
          sequence: 0,
          tail: Promise.resolve(),
        };
        eventStream = stream;
        response.writeHead(200, {
          "content-type": "application/x-ndjson",
          "cache-control": "no-store",
          connection: "keep-alive",
        });
        response.flushHeaders();
        response.once("close", () => {
          if (eventStream === stream) eventStream = null;
        });
        if (previous && !previous.response.destroyed && !previous.response.writableEnded) {
          // 同一插件实例在 Gateway 正常换代时由新观察原子接管。切换前已经排入旧 tail
          // 的事件仍在旧流结算；切换后的事件只进入新流，旧流退出不能反向关闭新流。
          void previous.tail.finally(() => {
            if (!previous.response.destroyed && !previous.response.writableEnded) previous.response.end();
          });
        }
        return;
      }
      if (request.method !== "POST") reject("通道操作只接受 POST", 405);
      const requestId = checkedRequestId(request);
      const payload = await readJson(request);

      if (pathname === "/internal/plugin/channels/registration-flows") {
        const value = protocol<ChannelRegistrationFlowCallRequest>(ChannelRegistrationFlowCallRequestSchema, payload);
        const provider = checkedProvider(value.target);
        const fields = provider.registration.credential_fields ?? [];
        if (value.action === "begin" && value.registration_method === "credentials") {
          checkCredentials(fields, value.credentials ?? {});
        }
        const secrets = credentialSecrets(fields, value.credentials);
        if (value.network_proxy?.proxy_url) secrets.push(value.network_proxy.proxy_url);
        const result = await invoke(request, response, secrets, signal =>
          provider.handler.registrationFlow(Object.freeze(value), context(provider, signal)));
        const normalized = protocol<ChannelRegistrationFlowCallResult>(ChannelRegistrationFlowCallResultSchema, result);
        if (!normalized.flow || normalized.flow.flow_id !== value.flow_id
            || !sameProviderIdentity(normalized.flow.provider, provider.identity)
            || (normalized.material !== undefined && value.action !== "confirm")) {
          reject("通道注册 flow 回执与原调用不匹配", 502);
        }
        if (normalized.flow.failure) normalized.flow.failure = sanitizedFailure(normalized.flow.failure, secrets);
        sendJson(response, 200, normalized);
        return;
      }

      if (pathname === "/internal/plugin/channels/accounts/reconcile") {
        const value = protocol<ChannelAccountReconcileRequest>(ChannelAccountReconcileRequestSchema, payload);
        const provider = checkedProvider(value.target);
        value.accounts ??= [];
        if (!value.configuration_revision || value.accounts.some(account => account.provider_id !== provider.registration.provider_id)
            || new Set(value.accounts.map(account => account.account_id)).size !== value.accounts.length) {
          reject("通道账号协调必须提供单 provider 的完整唯一账号集合", 422);
        }
        const fields = provider.registration.credential_fields ?? [];
        const secrets = value.accounts.flatMap(account => credentialSecrets(fields, account.credentials));
        if (value.network_proxy?.proxy_url) secrets.push(value.network_proxy.proxy_url);
        const statuses = await invoke(request, response, secrets, signal =>
          provider.handler.reconcileAccounts(Object.freeze(value), context(provider, signal)));
        const normalizedStatuses = statuses.map(status => {
          const normalized = protocol<ChannelAccountRuntimeStatus>(ChannelAccountRuntimeStatusSchema, status);
          if (normalized.failure) normalized.failure = sanitizedFailure(normalized.failure, secrets);
          return normalized;
        });
        const expectedIds = [...value.accounts.map(account => account.account_id)].sort();
        const actualIds = [...normalizedStatuses.map(status => status.account_id)].sort();
        if (new Set(actualIds).size !== actualIds.length || JSON.stringify(actualIds) !== JSON.stringify(expectedIds)) {
          reject("通道账号协调回执必须完整覆盖原期望账号", 502);
        }
        const result = protocol<import("@backyard/plugin-sdk/generated-json/backyard/gateway/v2/channels.js").ChannelAccountReconcileResult>(
          ChannelAccountReconcileResultSchema, {
          instance_id: identity.instance_id,
          registration_id: provider.registration.registration_id,
          provider_id: provider.registration.provider_id,
          configuration_revision: value.configuration_revision,
          accounts: normalizedStatuses,
        });
        result.accounts ??= [];
        sendJson(response, 200, result);
        return;
      }

      const value = protocol<ChannelSendRequest>(ChannelSendRequestSchema, payload);
      const provider = checkedProvider(value.target);
      if (!value.segment || !value.segment.delivery_id || !value.account_id || !value.conversation
          || !value.segment.text || [...value.segment.text].length > provider.registration.text_limits!.max_segment_characters) {
        reject("通道发送 segment 缺少必要字段或超过 provider 限制", 422);
      }
      const operation = beginOperation(request, response);
      response.writeHead(200, { "content-type": "application/x-ndjson", "cache-control": "no-store" });
      const base = {
        instance_id: identity.instance_id,
        registration_id: provider.registration.registration_id,
        provider_id: provider.registration.provider_id,
        delivery_id: value.segment.delivery_id,
        request_id: requestId,
      };
      try {
        await writeLine(response, protocol(ChannelSendEventDTOSchema, { ...base, sequence: 1, kind: "started" }));
        operation.signal.throwIfAborted();
        const platformMessageId = await provider.handler.send(Object.freeze(value), context(provider, operation.signal));
        if (platformMessageId !== undefined && !platformMessageId.trim()) {
          throw new TypeError("平台消息回执 ID 必须是非空字符串或省略");
        }
        await writeLine(response, protocol(ChannelSendEventDTOSchema, {
          ...base, sequence: 2, kind: "sent", platform_message_id: platformMessageId,
        }));
      } catch (error) {
        logger.error("插件通道发送失败", formatFailureDiagnostic(error));
        if (error instanceof PluginChannelError && error.deliveryOutcome === "failed"
            && !response.destroyed && !response.writableEnded) {
          await writeLine(response, protocol(ChannelSendEventDTOSchema, {
            ...base, sequence: 2, kind: "failed", failure: failure(error, []),
          }));
        }
      } finally {
        operation.finish();
        response.end();
      }
    },
    close(reason: Error = new Error("插件通道运行实例正在关闭")): Promise<void> {
      if (closeTask) return closeTask;
      closing = true;
      const active = [...operations];
      for (const operation of active) operation.controller.abort(reason);
      if (eventStream && !eventStream.response.writableEnded) eventStream.response.end();
      eventStream = null;
      closeTask = Promise.allSettled(active.map(operation => operation.settled)).then(() => undefined);
      return closeTask;
    },
  };
}
