import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import type { TimelineItem } from "../timeline/timelineTypes";
import { isRecord, toolBusinessValue } from "../../utils/jsonDisplay";
import { truncateDisplayText } from "../../utils/displayText";
import type { WorkspaceFileDownloadTarget } from "../../api/workspaceFilesystem";

type AggregatedToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

const ROUTINE_INTERNAL_TOOL_NAMES = new Set([
  "glob",
  "grep",
  "ls",
  "read_file",
]);

function parseJsonRecord(value: unknown): Record<string, unknown> | null {
  if (isRecord(value)) {
    return value;
  }
  if (typeof value !== "string") {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed.startsWith("{")) {
    return null;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return null;
  }
  return isRecord(parsed) ? parsed : null;
}

function toolInputRecord(item: AggregatedToolItem): Record<string, unknown> {
  return parseJsonRecord(item.inputText) ??
    parseJsonRecord(item.rawStart.args) ??
    {};
}

function toolResultRecord(item: AggregatedToolItem): Record<string, unknown> {
  const envelope = parseJsonRecord(item.resultText) ?? parseJsonRecord(item.rawEnd.result);
  const result = toolBusinessValue(envelope);
  return isRecord(result) ? result : envelope ?? {};
}

function fieldText(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (value === null || value === undefined || value === "") {
    return "";
  }
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return JSON.stringify(value);
}

function fieldTextList(record: Record<string, unknown>, key: string): string[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

function markdownCode(value: string): string {
  return `\`${value.replace(/`/g, "\\`")}\``;
}

function toolFieldLines(rows: Array<[label: string, value: string]>): string {
  return rows
    .filter(([, value]) => value.trim().length > 0)
    .map(([label, value]) => `- ${label}：${value}`)
    .join("\n");
}

function terminalReceiptStatus(result: Record<string, unknown>): string {
  if (Object.prototype.hasOwnProperty.call(result, "exit_code")) return t("chat.tool.commandCompleted");
  if (result.status === "interactive") return t("chat.tool.interactiveTerminal");
  return fieldText(result, "session_id") ? t("chat.tool.commandRunning") : "";
}

function compactInline(value: string, maxLength = 120): string {
  const text = value.replace(/\s+/g, " ").trim();
  if (text.length <= maxLength) {
    return text;
  }
  return `${truncateDisplayText(text, maxLength)}...`;
}

function isTerminalToolItem(item: AggregatedToolItem): boolean {
  return item.toolName === "exec_command" || item.toolName === "write_stdin";
}

export function terminalResultResourceId(receipt: unknown): string | undefined {
  const id = parseJsonRecord(receipt)?.terminal_id;
  return typeof id === "string" && /^term_[a-zA-Z0-9_-]+$/.test(id) ? id : undefined;
}

export function terminalToolTarget(item: TimelineItem): { itemId: string; resourceId?: string; singleCommand: boolean } | undefined {
  if (item.kind !== "aggregated_tool" || !isTerminalToolItem(item)) return undefined;
  const result = item.responseSources?.find(part => part.kind === "tool_result");
  const itemId = result?.source.item_id;
  if (!itemId) return undefined;
  const receipt = toolResultRecord(item);
  const resourceId = terminalResultResourceId(receipt) ?? terminalResultResourceId(item.rawEnd.result);
  if (!resourceId && result?.projection !== "summary") return undefined;
  const singleCommand = item.toolName === "exec_command" || receipt.status === "running" || typeof receipt.exit_code === "number";
  return { itemId, resourceId, singleCommand };
}

function formatTerminalToolContent(
  inputRecord: Record<string, unknown>,
  resultRecord: Record<string, unknown>,
  status: string,
  failure: string,
): ToolDetails {
  const runningSessionId = fieldText(resultRecord, "session_id");
  const terminalId = terminalResultResourceId(resultRecord) || runningSessionId;
  const inputTerminalId = fieldText(inputRecord, "session_id");
  const exitCode = fieldText(resultRecord, "exit_code");
  const output = fieldText(resultRecord, "output");

  const input = [
    t("chat.tool.inputHeading"),
    toolFieldLines([
      [t("chat.tool.command"), fieldText(inputRecord, "cmd")],
      [t("chat.tool.terminalId"), inputTerminalId && inputTerminalId !== terminalId ? markdownCode(inputTerminalId) : ""],
      [t("chat.tool.characters"), fieldText(inputRecord, "chars")],
      [t("chat.tool.wait"), fieldText(inputRecord, "yield_time_ms")],
      [t("chat.tool.outputLimit"), fieldText(inputRecord, "max_output_tokens")],
      [t("chat.tool.cwd"), fieldText(inputRecord, "workdir")],
      ["Shell", fieldText(inputRecord, "shell")],
      ["PTY", fieldText(inputRecord, "tty")],
      ["Login shell", fieldText(inputRecord, "login")],
    ]),
  ].filter(Boolean).join("\n\n");
  const result = [
    t("chat.tool.resultHeading"),
    toolFieldLines([
      [t("chat.tool.commandStatus"), status],
      [t("chat.tool.terminalId"), terminalId ? markdownCode(terminalId) : ""],
      [t("chat.tool.exitCode"), exitCode],
      [t("chat.tool.outputChunkId"), fieldText(resultRecord, "chunk_id")],
      [t("chat.tool.originalTokens"), fieldText(resultRecord, "original_token_count")],
      [t("chat.tool.duration"), fieldText(resultRecord, "wall_time_seconds")],
    ]),
    failure ? t("chat.tool.outputBody", failure) : "",
    output ? t("chat.tool.outputContent", output) : "",
  ].filter((part) => part.trim().length > 0).join("\n\n");

  return { input, result };
}

function skillNames(item: AggregatedToolItem): string[] {
  return fieldTextList(item.rawStart, "skill_names");
}

function invocationToolName(item: AggregatedToolItem): string {
  return fieldText(item.rawStart, "invocation_tool_name") ||
    fieldText(item.rawEnd, "invocation_tool_name");
}

function invocationLabel(item: AggregatedToolItem): string {
  const invocation = invocationToolName(item);
  return invocation ? `${invocation} -> ${item.toolName}` : item.toolName;
}

export function isSkillInternalToolItem(item: AggregatedToolItem): boolean {
  return item.toolName === "skill_load" || skillNames(item).length > 0;
}

export function isRoutineInternalToolItem(item: AggregatedToolItem): boolean {
  return ROUTINE_INTERNAL_TOOL_NAMES.has(item.toolName);
}

interface ToolDetails { input: string; result: string; rawResult?: boolean }

function formatCustomToolCardContent(item: AggregatedToolItem): ToolDetails {
  const names = skillNames(item);
  const invocation = invocationToolName(item);
  return {
    input: [
      names.length ? t("chat.tool.skillContent", names.map(markdownCode).join(t("chat.nameSeparator"))) : "",
      invocation ? t("chat.tool.invocationContent", markdownCode(invocation), markdownCode(item.toolName)) : "",
      item.inputText ? t("chat.tool.inputBody", item.inputText) : "",
    ].filter(Boolean).join("\n\n"),
    result: item.resultText ? t("chat.tool.outputBody", item.resultText) : "",
  };
}

export interface McpToolReference {
  gatewayId: string;
  workspaceId: string;
  serverId: string;
  registrationId: string;
  displayName: string;
  persistent: boolean;
}

export interface ToolRowDisplay {
  mcp?: McpToolReference;
  toolLabel?: string;
  previewText: string;
  /** 悬停显示的完整调用参数；无可读参数时为 undefined。 */
  parametersText?: string;
  detailsContent: ToolDetails | null;
  download?: WorkspaceFileDownloadTarget;
}

const PARAMETER_TOOLTIP_LIMIT = 1200;

function toolParametersText(
  inputRecord: Record<string, unknown>,
  rawInput: string | undefined,
): string | undefined {
  const text = Object.keys(inputRecord).length > 0
    ? JSON.stringify(inputRecord, null, 2)
    : rawInput?.trim();
  if (!text) {
    return undefined;
  }
  return text.length > PARAMETER_TOOLTIP_LIMIT
    ? `${truncateDisplayText(text, PARAMETER_TOOLTIP_LIMIT)}…`
    : text;
}

export function deriveToolRowDisplay(
  item: AggregatedToolItem,
  includeExpandedContent: boolean,
): ToolRowDisplay {
  // 参数解析只做一次：悬停参数、预览与详情共用同一调用输入记录。
  const inputRecord = toolInputRecord(item);
  const display = deriveToolRowDisplayFields(item, includeExpandedContent, inputRecord);
  // 悬停卡只在折叠行出现；展开时正文已含参数，不再重复格式化。
  const parametersText = includeExpandedContent ? undefined : toolParametersText(inputRecord, item.inputText);
  return parametersText ? { ...display, parametersText } : display;
}

function deriveToolRowDisplayFields(
  item: AggregatedToolItem,
  includeExpandedContent: boolean,
  inputRecord: Record<string, unknown>,
): ToolRowDisplay {
  const invocationInput = item.toolName === "invoke_extension_tool" ? inputRecord : null;
  if (item.toolName === "list_debug_configurations" ||
      invocationInput?.tool_name === "list_debug_configurations") {
    const result = toolResultRecord(item);
    const configurations = result.configurations;
    const summary = Array.isArray(configurations) ? t("debug.config.count", formatNumber(configurations.length)) : "";
    return {
      toolLabel: t("chat.tool.listDebugConfigurations"),
      previewText: item.outcomeUnknown ? t("chat.tool.unconfirmed")
        : item.declared ? t("chat.tool.executionUnavailable")
        : item.failed || result.ok === false ? compactInline(
          fieldText(parseJsonRecord(result.error) ?? {}, "message") || fieldText(result, "error")
            || (!Object.keys(result).length ? item.resultText : ""),
          80,
        ) : result.ok === true ? summary : "",
      detailsContent: includeExpandedContent ? {
        input: item.inputText ? t("chat.tool.inputBody", item.inputText) : "",
        result: item.resultText,
        rawResult: true,
      } : null,
    };
  }
  if (item.outcomeUnknown) {
    return {
      previewText: t("chat.tool.unconfirmed"),
      detailsContent: includeExpandedContent ? formatCustomToolCardContent(item) : null,
    };
  }
  const resultRecord = toolResultRecord(item);
  if ((item.toolName === "connections.manage" || invocationInput?.tool_name === "connections.manage")
      && !item.failed && !item.active && resultRecord.authorization_layer === "server"
      && isRecord(resultRecord.target) && isRecord(resultRecord.registration)) {
    const { gateway_id, workspace_id } = resultRecord.target;
    const { server_id, registration_id, display_name, persistent, action } = resultRecord.registration;
    if (action !== "remove" && typeof gateway_id === "string" && typeof workspace_id === "string"
        && typeof server_id === "string" && typeof registration_id === "string" && registration_id
        && typeof display_name === "string" && typeof persistent === "boolean") {
      return {
        previewText: display_name,
        mcp: { gatewayId: gateway_id, workspaceId: workspace_id, serverId: server_id, registrationId: registration_id,
          displayName: display_name, persistent },
        detailsContent: includeExpandedContent ? formatCustomToolCardContent(item) : null,
      };
    }
  }
  if (item.toolName === "workspace_file_transfer" && !item.failed
      && resultRecord.state === "awaiting_user_confirmation" && isRecord(resultRecord.download)) {
    const { path, name, gateway_id, workspace_id } = resultRecord.download;
    if (typeof path === "string" && typeof name === "string"
        && typeof gateway_id === "string" && typeof workspace_id === "string") {
      return {
        previewText: t("fileTree.menu.download") + " " + name,
        detailsContent: includeExpandedContent ? { input: "", result: "" } : null,
        download: { path, name, gateway_id, workspace_id },
      };
    }
  }
  const failure = item.failed
    ? fieldText(parseJsonRecord(resultRecord.error) ?? {}, "message") ||
      fieldText(resultRecord, "error") || fieldText(resultRecord, "result") ||
      (Object.keys(resultRecord).length === 0 ? item.resultText : "")
    : "";
  if (isTerminalToolItem(item)) {
    const exitCode = fieldText(resultRecord, "exit_code");
    const status = item.failed ? t("chat.tool.commandFailed") : terminalReceiptStatus(resultRecord);
    const previewText = item.failed ? compactInline(failure, 80) ||
      (exitCode ? `${t("chat.tool.exitCode")} ${exitCode}` : status)
      : item.declared ? t("chat.tool.executionUnavailable")
        : item.active ? t("chat.tool.running", item.toolName) : status || t("chat.tool.commandReturned");
    return {
      previewText,
      detailsContent: includeExpandedContent
        ? formatTerminalToolContent(inputRecord, resultRecord, status, failure)
        : null,
    };
  }

  const path = fieldText(inputRecord, "file_path") || fieldText(inputRecord, "path");
  const names = skillNames(item);
  const prefix = names.length > 0
    ? t("chat.tool.recorded", names.join(t("chat.nameSeparator")), invocationLabel(item))
    : invocationLabel(item);
  const result = failure ||
    fieldText(resultRecord, "stdout") ||
    fieldText(resultRecord, "result") ||
    fieldText(resultRecord, "content") ||
    item.resultText;
  return {
    previewText: item.declared ? t("chat.tool.executionUnavailable") : result.trim()
      ? t("chat.tool.returned", prefix, compactInline(result, 80))
      : path.trim()
        ? t("chat.tool.processing", prefix, compactInline(path, 80))
        : t("chat.tool.done", prefix),
    detailsContent: includeExpandedContent
      ? formatCustomToolCardContent(item)
      : null,
  };
}
