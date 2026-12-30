import type { IncomingMessage, ServerResponse } from "node:http";
import type {
  PluginRuntimeIdentity as GeneratedPluginRuntimeIdentity,
  PluginServiceDescriptor,
} from "@backyard/plugin-sdk/generated-json/backyard/gateway/v2/service_plugin.js";
import type { PluginCommandHandlers } from "./commands.js";
import type { PluginChannelHandlers } from "./channels.js";
export type PluginServiceDeclaration = PluginServiceDescriptor;
export type PluginRuntimeIdentity = Omit<GeneratedPluginRuntimeIdentity, "workspace_id" | "services"> & {
  workspace_id: string | null;
  services: readonly PluginServiceDeclaration[];
};
export interface PluginRuntimeEnvironment {
  port: number;
  token: string;
  identity: PluginRuntimeIdentity;
  parameters: Record<string, unknown>;
}
export interface PluginRuntimeManagement {
  readonly port: number;
  readonly token: string;
  readonly identity: PluginRuntimeIdentity;
  readonly parameters: Readonly<Record<string, unknown>>;
  handleRequest(request: IncomingMessage, response: ServerResponse, pathname: string): Promise<boolean>;
}
import { fromJson, toJson } from "@bufbuild/protobuf";
import { PluginRuntimeIdentitySchema } from "@backyard/plugin-sdk/generated/backyard/gateway/v2/service_plugin_pb.js";
import {
  handleRuntimeLoggingRequest,
  verifyLocalRuntimeControlRequest,
  verifyRuntimeControlToken,
} from "./control.js";
import { runtimeLoggingState } from "./logging.js";
import { createPluginCommands } from "./commands.js";
import { createPluginChannels } from "./channels.js";
import { createRuntimeObservation } from "./observation.js";

function invalidEnvironment(name: string, detail: string): never {
  throw new TypeError(`${name} ${detail}`);
}

function parseInstanceIdentity(raw: string): PluginRuntimeIdentity {
  let value;
  try {
    value = JSON.parse(raw);
  } catch (cause) {
    throw new TypeError("BACKYARD_PLUGIN_INSTANCE 必须是合法 JSON", { cause });
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "必须是对象");
  }
  let identity;
  try {
    identity = toJson(PluginRuntimeIdentitySchema,
      fromJson(PluginRuntimeIdentitySchema, value, { ignoreUnknownFields: true }),
      { useProtoFieldName: true }) as unknown as GeneratedPluginRuntimeIdentity;
  } catch (cause) {
    throw new TypeError("BACKYARD_PLUGIN_INSTANCE 不符合生成的插件管理合同", { cause });
  }
  if (!Array.isArray(value.services)) invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "services 必须是数组");
  for (const field of ["gateway_id", "package_id", "plugin_id", "package_version", "instance_id"] as const) {
    if (typeof identity[field] !== "string" || !identity[field].trim()) {
      invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", `${field} 必须是非空字符串`);
    }
  }
  if (identity.workspace_id !== undefined && (typeof identity.workspace_id !== "string" || !identity.workspace_id.trim())) {
    invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "workspace_id 必须是非空字符串或省略");
  }
  if (!(identity.instance_scope === "gateway" || identity.instance_scope === "workspace")
      || ((identity.instance_scope === "workspace") !== (identity.workspace_id !== undefined))) {
    invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "instance_scope 与 workspace_id 不匹配");
  }
  if (identity.management_protocol_version !== 1 || identity.extension_contract_version !== 1) {
    invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "管理或扩展合同版本不受支持");
  }
  const services = identity.services ?? [];
  const ids = new Set<string>();
  const protocols: Readonly<Record<string, readonly string[]>> = {
    mcp: ["streamable-http"], terminal: ["http", "websocket"],
    browser: ["http", "websocket"], debug: ["dap"], channel: ["http"], hook: ["http"],
  };
  for (const service of services) {
    if (typeof service.service_id !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(service.service_id)
        || ids.has(service.service_id)) {
      invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "运行服务标识无效或重复");
    }
    ids.add(service.service_id);
    if (!protocols[service.service_type]?.includes(service.protocol)) {
      invalidEnvironment("BACKYARD_PLUGIN_INSTANCE", "服务协议与 service_type 不匹配");
    }
  }
  return Object.freeze({
    ...identity,
    workspace_id: identity.workspace_id ?? null,
    services: Object.freeze(services.map((service) => Object.freeze(service))),
  });
}

function readRequiredEnvironment(name: string): string {
  const value = process.env[name];
  if (typeof value !== "string" || !value.trim()) invalidEnvironment(name, "必须提供");
  return value;
}

function readPluginRuntimeEnvironment(): PluginRuntimeEnvironment {
  const portText = readRequiredEnvironment("BACKYARD_PLUGIN_PORT");
  if (!/^[0-9]+$/.test(portText)) invalidEnvironment("BACKYARD_PLUGIN_PORT", "必须是 1–65535 的端口");
  const port = Number(portText);
  if (!Number.isSafeInteger(port) || port < 1 || port > 65535) {
    invalidEnvironment("BACKYARD_PLUGIN_PORT", "必须是 1–65535 的端口");
  }
  return Object.freeze({
    port,
    token: readRequiredEnvironment("BACKYARD_RUNTIME_CONTROL_TOKEN"),
    identity: parseInstanceIdentity(readRequiredEnvironment("BACKYARD_PLUGIN_INSTANCE")),
    parameters: JSON.parse(process.env.BACKYARD_PLUGIN_PARAMETERS ?? "{}"),
  });
}

function sendJson(response: ServerResponse, statusCode: number, value: unknown) {
  const body = JSON.stringify(value);
  response.writeHead(statusCode, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}

/**
 * 为受管 Node 插件提供统一管理合同；监听、业务路由和关闭时的资源核实仍归服务自身。
 * @param {{ service: string, logger: { error(...values: unknown[]): void }, readJson: (request: AsyncIterable<Uint8Array>) => Promise<unknown>, shutdown: () => void | Promise<void> }} options
 */
export function createPluginRuntimeManagement(options: {
  service: string;
  logger: { error(...values: unknown[]): void };
  readJson: (request: AsyncIterable<Uint8Array>) => Promise<unknown>;
  shutdown: () => void | Promise<void>;
  commands?: PluginCommandHandlers;
  channels?: PluginChannelHandlers;
}): PluginRuntimeManagement {
  const environment = readPluginRuntimeEnvironment();
  if (typeof options.service !== "string" || !options.service.trim()) {
    throw new TypeError("插件服务名必须是非空字符串");
  }
  if (typeof options.shutdown !== "function") throw new TypeError("插件必须提供原服务关闭函数");
  if (!environment.parameters || typeof environment.parameters !== "object" || Array.isArray(environment.parameters)) {
    invalidEnvironment("BACKYARD_PLUGIN_PARAMETERS", "必须是 JSON 对象");
  }
  const commands = createPluginCommands(environment.identity, options.commands, environment.parameters);
  const channels = createPluginChannels(
    environment.identity, options.channels, environment.parameters, options.logger,
  );
  const observation = createRuntimeObservation(environment.identity.instance_id, options.service,
    JSON.parse(readRequiredEnvironment("BACKYARD_RUNTIME_OBSERVATION")));

  let stopping = false;
  let shutdownPending = false;
  return Object.freeze({
    ...environment,
    async handleRequest(request: IncomingMessage, response: ServerResponse, pathname: string) {
      observation.observeHttp(response);
      if (await handleRuntimeLoggingRequest(request, response, {
        pathname, service: options.service, readJson: options.readJson, token: environment.token,
      })) return true;
      if (stopping && !["/internal/plugin/status", "/internal/plugin/shutdown",
        "/internal/plugin/commands/cancel"].includes(pathname)) {
        sendJson(response, 503, { detail: "插件正在关闭" });
        return true;
      }
      if (channels.handles(pathname)) {
        verifyLocalRuntimeControlRequest(request);
        verifyRuntimeControlToken(request.headers["x-local-token"], environment.token);
        await channels.handle(request, response, pathname, options.readJson);
        return true;
      }
      if (pathname !== "/internal/plugin/status" && pathname !== "/internal/plugin/shutdown"
          && pathname !== "/internal/plugin/observation"
          && !["/internal/plugin/commands", "/internal/plugin/commands/call", "/internal/plugin/commands/cancel"].includes(pathname)) return false;

      verifyLocalRuntimeControlRequest(request);
      verifyRuntimeControlToken(request.headers["x-local-token"], environment.token);
      if (pathname === "/internal/plugin/observation") {
        if (!["GET", "POST"].includes(request.method ?? "")) {
          throw Object.assign(new Error("插件诊断只接受 GET 或 POST"), { statusCode: 405 });
        }
        sendJson(response, 200, request.method === "GET"
          ? observation.status() : observation.apply(await options.readJson(request)));
        return true;
      }
      if (pathname.startsWith("/internal/plugin/commands")) {
        await commands.handle(request, response, pathname, options.readJson, options.logger);
        return true;
      }
      if (pathname === "/internal/plugin/status") {
        if (request.method !== "GET") {
          throw Object.assign(new Error("插件状态只接受 GET"), { statusCode: 405 });
        }
        sendJson(response, 200, {
          ...environment.identity,
          status: stopping ? "stopping" : "ready",
          process_id: process.pid,
          capabilities: ["status", "shutdown", "observation",
            ...(commands.registrations.commands.length ? ["commands"] : []),
            ...(channels.registrations.providers.length ? ["channels"] : [])],
          log_sink: runtimeLoggingState(options.service).log_sink,
        });
        return true;
      }

      if (request.method !== "POST") {
        throw Object.assign(new Error("插件关闭只接受 POST"), { statusCode: 405 });
      }
      const body = await options.readJson(request);
      if (body === null || typeof body !== "object" || Array.isArray(body) || Object.keys(body).length !== 0) {
        throw Object.assign(new TypeError("插件关闭不接受请求载荷"), { statusCode: 400 });
      }
      const receipt = { accepted: true, process_id: process.pid, instance_id: environment.identity.instance_id };
      response.once("finish", () => {
        if (shutdownPending) return;
        const first = !stopping;
        stopping = true;
        shutdownPending = true;
        void Promise.resolve().then(async () => {
          if (first) {
            observation.close();
            await channels.close();
          }
          await options.shutdown();
        }).catch((error) => {
          try {
            options.logger.error("插件关闭任务失败", error);
          } finally {
            process.exit(1);
          }
        }).finally(() => { shutdownPending = false; });
      });
      sendJson(response, 200, receipt);
      return true;
    },
  });
}

export { readPluginRuntimeEnvironment };
