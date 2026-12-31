// 请求日志关键流转投影：聚合 Skill 加载回执、扩展工具入口与最终文本。

import type { LLMRequestLogRecord } from "../../types/backend";
import { isRecord } from "../../utils/jsonDisplay";
import {
  createSkillKeyFlowState,
  recordFinalText,
  recordSkillLoadResult,
  skillKeyFlowSnapshot,
} from "../skillKeyFlow";
import { customToolCallId, ExtensionRequests } from "../customTools/protocol";
import { compactPreview, responsePreview, stringifyContent } from "./messages";
import { requestToolNames } from "./tools";
import type { RequestLogKeyFlow } from "./types";

function uniquePush(items: string[], seen: Set<string>, value: string): void {
  if (!value || seen.has(value)) {
    return;
  }
  seen.add(value);
  items.push(value);
}

function* collectToolResultMessages(
  log: LLMRequestLogRecord,
): Iterable<{ toolName: string; toolCallId: string; resultText: string }> {
  const messages = Array.isArray(log.request.messages) ? log.request.messages : [];
  for (const message of messages) {
    if (!isRecord(message)) {
      continue;
    }
    const type = typeof message.type === "string" ? message.type : "";
    const role = typeof message.role === "string" ? message.role : "";
    const toolName = typeof message.name === "string" ? message.name : "";
    if (!toolName || toolName !== log.tool_diagnostics?.extension_entry
        || (type !== "tool" && role !== "tool")) {
      continue;
    }
    const resultText = stringifyContent(message.content, { includeReasoning: false });
    if (resultText) {
      yield {
        toolName,
        toolCallId: customToolCallId(message),
        resultText,
      };
    }
  }
}

export function buildRequestLogKeyFlow(
  logs: readonly LLMRequestLogRecord[],
): RequestLogKeyFlow {
  const orderedLogs = [...logs].sort((left, right) => left.timestamp - right.timestamp);
  return buildRequestLogKeyFlowFromOrderedLogs(orderedLogs);
}

/** 调用方已经按时间排序时复用该顺序，避免重复复制和排序。 */
export function buildRequestLogKeyFlowFromOrderedLogs(
  orderedLogs: readonly LLMRequestLogRecord[],
): RequestLogKeyFlow {
  const state = createSkillKeyFlowState();
  const customInvokerNames: string[] = [];
  const customToolResults: Array<{ toolName: string; invocationToolName: string; resultText: string }> = [];
  const seenCustomInvokers = new Set<string>();
  const seenResults = new Set<string>();
  const requests = new ExtensionRequests();

  for (const log of orderedLogs) {
    const diagnostics = log.tool_diagnostics;
    const entry = diagnostics?.extension_entry;
    if (entry && requestToolNames(log).includes(entry)) uniquePush(customInvokerNames, seenCustomInvokers, entry);
    requests.add(diagnostics);
    for (const skill of diagnostics?.loaded_skills ?? []) recordSkillLoadResult(state, skill);

    const responseText = responsePreview(log);
    if (responseText.trim()) {
      recordFinalText(state, responseText);
    }
  }

  for (const log of orderedLogs) {
    for (const result of collectToolResultMessages(log)) {
      const resultText = compactPreview(result.resultText, 120);
      const displayToolName = requests.target(result.toolName, result.toolCallId);
      const key = JSON.stringify([result.toolCallId, displayToolName, result.toolName, resultText]);
      if (seenResults.has(key)) {
        continue;
      }
      seenResults.add(key);
      customToolResults.push({
        toolName: displayToolName,
        invocationToolName: result.toolName,
        resultText,
      });
    }
  }
  const snapshot = skillKeyFlowSnapshot(state);

  return {
    acceptedSkillLoads: snapshot.acceptedSkillLoads,
    customInvokerNames,
    customToolNames: [...requests.names],
    customToolResults,
    finalText: snapshot.finalText,
  };
}
