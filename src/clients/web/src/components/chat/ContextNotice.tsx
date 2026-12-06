import { useTranscriptDisclosure, useDisclosureFocus } from "./TranscriptViewContext";
import { contextNoticeGroups } from "../../state/timeline/responseItems";
import { contextNode, nodeAttributes, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import React from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import type { TurnResponseItem } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import { ContextNoticeContinuationContext, useChatItemMenu } from "./itemContextMenu";
import { errorMessage } from "../../utils/errorMessage";
import { failureSummary } from "../../../../shared/core/failurePresentation";

function noticeLabel(notice: TurnResponseItem, taskTrigger: ConversationView["taskTrigger"]): string {
  const kind = notice.context_kind ?? "";
  // 这些内置来源由 CSM 持续维护。协议正文、按次冻结的目录和可选跟踪的 Skill 不是这个展示类别。
  const tracked = (purpose: string) => t("chat.contextNotice.csmTracking", purpose);
  switch (kind) {
    case "csm_protocol": return t("chat.contextNotice.sourceProtocol");
    case "agent_instructions": return tracked(t("chat.contextNotice.agentInstructions"));
    case "runtime_identity": return tracked(t("chat.contextNotice.runtimeIdentity"));
    case "todo-list":
    case "todo_list": return tracked(t("chat.contextNotice.todoRules"));
    case "filesystem-rules":
    case "filesystem_rules": return tracked(t("chat.contextNotice.filesystemRules"));
    case "compact-tool-usage":
    case "compact_tool_usage": return tracked(t("chat.contextNotice.compactionRules"));
    case "skill_catalog_metadata": return tracked(t("chat.contextNotice.skillCatalog"));
    case "mcp_tool_catalog": return t("chat.contextNotice.toolCatalog");
    case "workspace_agents": return tracked(t("chat.contextNotice.workspaceInstructions"));
    case "team_coordination_policy": return tracked(t("chat.contextNotice.teamRules"));
    case "goal_control_policy": return t("chat.contextNotice.goalRules");
    case "goal_state":
    case "goal_objective_updated":
    case "goal_budget_limited": return t("chat.contextNotice.goalState");
    case "goal_advance":
    case "goal_continuation": return t("chat.contextNotice.goalAdvance");
    case "task_input": return t(taskTrigger === "goal" ? "chat.contextNotice.goalAdvance" : "chat.contextNotice.task");
    case "runtime_state":
      if (notice.context_source_id === "persistent-task:goal-control") return t("chat.contextNotice.goalState");
      break;
  }
  if (kind === "checkpoint_reminder") return t("chat.contextNotice.interruption");
  if (kind.endsWith("_retry")) return t("chat.contextNotice.retry");
  if (kind.startsWith("persistent_task")) return t("chat.contextNotice.task");
  if (kind === "terminal_execution_completed" || kind === "mcp_connection_completed") return t("chat.contextNotice.connection");
  if (kind.startsWith("team_") || kind === "session_message") return t("chat.contextNotice.team");
  return notice.context_kind && notice.context_kind !== "runtime_notice"
    ? notice.context_kind : notice.context_source_id ?? t("chat.contextNotice.title");
}

export function TurnLeadingContext({ parts, taskTrigger }: {
  parts?: readonly TurnResponseItem[];
  taskTrigger?: ConversationView["taskTrigger"];
}): React.ReactNode {
  return contextNoticeGroups(parts ?? [], "before_user_message")
    .map(group => <ContextNotice key={group.id} notices={group.notices} taskTrigger={taskTrigger} />);
}

/** 悬停、菜单及展开仅消费元数据；只有明确复制／查看动作读取冻结正文。 */
export default function ContextNotice({ notices, parentNode, taskTrigger }: {
  notices: readonly TurnResponseItem[]; parentNode?: TranscriptNodeKey;
  taskTrigger?: ConversationView["taskTrigger"];
}): React.ReactNode {
  const first = notices[0];
  const key = contextNode(first);
  const [expanded, setExpanded] = useTranscriptDisclosure(key);
  const focus = useDisclosureFocus(expanded);
  const loadMore = React.useContext(ContextNoticeContinuationContext);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const cursor = notices.find(notice => notice.context_cursor)?.context_cursor;
  const sources = notices.map(notice => {
    if (!notice.context_content_ref) throw new Error(t("chat.contextNotice.unavailable"));
    return { reference: notice.context_content_ref, name: noticeLabel(notice, taskTrigger) };
  });
  const menu = useChatItemMenu(() => [
    { id: "toggleContext", label: t(expanded ? "chat.contextNotice.collapse" : "chat.contextNotice.expand"),
      tooltip: t(expanded ? "chat.contextNotice.collapseHint" : "chat.contextNotice.expandHint"), run: () => setExpanded(!expanded) },
  ], true, () => ({ contextSources: sources }));
  const label = t("chat.contextNotice.hint", [...new Set(sources.map(source => source.name))].join(" · "), formatNumber(sources.length));
  return <section ref={focus.root} className={`chat-context-notice${expanded ? " is-expanded" : ""}`} {...menu}
    data-context-marker={notices.map(notice => notice.id).join(" ")}>
    <button ref={focus.header} type="button" className="chat-context-marker" {...menu} {...nodeAttributes(key, parentNode)} aria-label={label} title={label}
      aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
      <span className="chat-context-rule" aria-hidden="true" />
    </button>
    {expanded ? <div className="chat-context-details" role="region" aria-label={t("chat.contextNotice.title")}>
      {notices.map((notice, index) => <div className="chat-context-source" key={notice.id}>
        <span className="chat-context-heading">{t("chat.contextNotice.sourceTitle", index + 1, sources[index].name)}</span>
      </div>)}
    </div> : null}
    {cursor ? <button type="button" disabled={!loadMore || loading} onClick={async () => {
      if (!loadMore) return;
      setLoading(true); setError(null);
      try { await loadMore(cursor); }
      catch (cause) { setError(errorMessage(cause)); }
      finally { setLoading(false); }
    }}>{t(loading ? "chat.contextNotice.loadingMore" : "chat.contextNotice.loadMore")}</button> : null}
    {error ? <div className="failure-summary" role="alert">{failureSummary(error)}</div> : null}
  </section>;
}
