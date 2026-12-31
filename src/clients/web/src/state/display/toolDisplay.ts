import { t } from "../../../../shared/core/i18n/index.js";
import type { TimelineItem } from "../timeline/timelineTypes";
import { isRecord, toolBusinessValue } from "../../utils/jsonDisplay";
import { activityName, programLabel } from "./toolActivity";
import type { WorkspaceFileDownloadTarget } from "../../api/workspaceFilesystem";

type AggregatedToolItem = Extract<TimelineItem, { kind: "aggregated_tool" }>;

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

export function terminalToolTarget(item: TimelineItem) {
  if (item.kind !== "aggregated_tool" || item.active || item.outcomeUnknown) return undefined;
  const terminal = item.ui?.terminal;
  return terminal ? { resourceId: terminal.resource_id, singleCommand: terminal.single_command } : undefined;
}

function formatTerminalToolContent(
  inputRecord: Record<string, unknown>,
  resultRecord: Record<string, unknown>,
  status: string,
  failure: string,
): ToolDetails {
  const runningSessionId = fieldText(resultRecord, "session_id");
  const terminalId = fieldText(resultRecord, "terminal_id") || runningSessionId;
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
  detailsContent: ToolDetails | null;
  download?: WorkspaceFileDownloadTarget;
}

export function deriveToolRowDisplay(item: AggregatedToolItem, includeExpandedContent: boolean): ToolRowDisplay {
  const activity = item.ui?.activity;
  const toolLabel = activity?.category ? activityName(activity.category) : undefined;
  const previewText = item.ui?.program ? programLabel(item.ui.program) : activity?.target ?? "";
  const actions = item.active || item.failed || item.outcomeUnknown ? undefined : item.ui;
  const registration = actions?.mcp;
  const mcp = registration ? {
    gatewayId: registration.gateway_id, workspaceId: registration.workspace_id,
    serverId: registration.server_id, registrationId: registration.registration_id,
    displayName: registration.display_name, persistent: registration.persistent,
  } : undefined;
  return {
    toolLabel, previewText, mcp, download: actions?.download,
    detailsContent: includeExpandedContent ? toolDetails(item) : null,
  };
}

function toolDetails(item: AggregatedToolItem): ToolDetails {
  if (item.outcomeUnknown) return formatCustomToolCardContent(item);
  switch (item.ui?.presentation) {
    case "raw":
      return { input: item.inputText ? t("chat.tool.inputBody", item.inputText) : "", result: item.resultText, rawResult: true };
    case "terminal": {
      const result = toolResultRecord(item);
      const failure = item.failed ? fieldText(parseJsonRecord(result.error) ?? {}, "message")
        || fieldText(result, "error") || fieldText(result, "result") || item.resultText : "";
      const status = item.failed ? t("chat.tool.commandFailed") : terminalReceiptStatus(result);
      return formatTerminalToolContent(toolInputRecord(item), result, status, failure);
    }
    default:
      return formatCustomToolCardContent(item);
  }
}
