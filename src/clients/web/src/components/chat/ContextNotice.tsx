import TranscriptSourceDisclosure from "./TranscriptSourceDisclosure";
import { contextNoticeGroups } from "../../state/timeline/responseItems";
import { contextNode, nodeAttributes, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import React from "react";
import { formatNumber, t } from "../../../../shared/core/i18n/index.js";
import type { TurnResponseItem } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import { TranscriptInsertionContext } from "./TranscriptViewContext";
import { ContextNoticeContinuationContext } from "./itemContextMenu";
import { errorMessage } from "../../utils/errorMessage";
import { failureSummary } from "../../../../shared/core/failurePresentation";

function noticePresentation(notice: TurnResponseItem, taskTrigger: ConversationView["taskTrigger"]) {
  const kind = notice.context_kind ?? "";
  // 这些内置来源由 CSM 持续维护。协议正文、按次冻结的目录和可选跟踪的 Skill 不是这个展示类别。
  const tracked = (name: string) => ({ name, tracked: true });
  const named = (name: string) => ({ name, tracked: false });
  switch (kind) {
    case "csm_protocol": return named(t("chat.contextNotice.sourceProtocol"));
    case "agent_instructions": return tracked(t("chat.contextNotice.agentInstructions"));
    case "runtime_identity": return tracked(t("chat.contextNotice.runtimeIdentity"));
    case "todo-list":
    case "todo_list": return tracked(t("chat.contextNotice.todoRules"));
    case "filesystem-rules":
    case "filesystem_rules": return tracked(t("chat.contextNotice.filesystemRules"));
    case "compact-tool-usage":
    case "compact_tool_usage": return tracked(t("chat.contextNotice.compactionRules"));
    case "skill_catalog_metadata": return tracked(t("chat.contextNotice.skillCatalog"));
    case "mcp_tool_catalog": return named(t("chat.contextNotice.toolCatalog"));
    case "workspace_agents": return tracked(t("chat.contextNotice.workspaceInstructions"));
    case "team_coordination_policy": return tracked(t("chat.contextNotice.teamRules"));
    case "skill": return named(t("chat.contextNotice.skill"));
    case "goal_control_policy": return named(t("chat.contextNotice.goalRules"));
    case "goal_state":
    case "goal_objective_updated":
    case "goal_budget_limited": return named(t("chat.contextNotice.goalState"));
    case "goal_advance":
    case "goal_continuation": return named(t("chat.contextNotice.goalAdvance"));
    case "task_input": return named(t(taskTrigger === "goal" ? "chat.contextNotice.goalAdvance" : "chat.contextNotice.task"));
    case "runtime_state":
      if (notice.context_source_id === "persistent-task:goal-control") return named(t("chat.contextNotice.goalState"));
      break;
  }
  if (kind === "checkpoint_reminder") return named(t("chat.contextNotice.interruption"));
  if (kind.endsWith("_retry")) return named(t("chat.contextNotice.retry"));
  if (kind.startsWith("persistent_task")) return named(t("chat.contextNotice.task"));
  if (kind === "terminal_execution_completed" || kind === "mcp_connection_completed") return named(t("chat.contextNotice.connection"));
  if (kind.startsWith("team_") || kind === "session_message") return named(t("chat.contextNotice.team"));
  return named(t("chat.contextNotice.runtimeNotice"));
}

interface LeadingContextProps {
  groups: ReturnType<typeof contextNoticeGroups>;
  taskTrigger?: ConversationView["taskTrigger"];
  rowRef?: React.RefObject<HTMLElement | null>;
}

class LeadingContextCommit extends React.Component<LeadingContextProps, Record<string, never>, (() => void) | null> {
  static contextType = TranscriptInsertionContext;
  declare context: React.ContextType<typeof TranscriptInsertionContext>;

  getSnapshotBeforeUpdate(previous: LeadingContextProps) {
    const { rowRef, groups } = this.props;
    if (!rowRef?.current || !groups.some(group => !previous.groups.some(old => old.id === group.id))) return null;
    return this.context?.(rowRef.current) ?? null;
  }

  componentDidUpdate(_previous: LeadingContextProps, _state: unknown, restore: (() => void) | null) {
    restore?.();
  }

  render() {
    const { groups, taskTrigger } = this.props;
    return groups.map(group => <ContextNotice key={group.id} notices={group.notices} taskTrigger={taskTrigger} />);
  }
}

export function TurnLeadingContext({ parts, taskTrigger, rowRef }: Omit<LeadingContextProps, "groups"> & {
  parts?: readonly TurnResponseItem[];
}): React.ReactNode {
  return <LeadingContextCommit taskTrigger={taskTrigger} rowRef={rowRef}
    groups={contextNoticeGroups(parts ?? [], "before_user_message")} />;
}

/** 悬停、菜单及展开仅消费元数据；只有明确复制／查看动作读取冻结正文。 */
export default function ContextNotice({ notices, parentNode, taskTrigger }: {
  notices: readonly TurnResponseItem[]; parentNode?: TranscriptNodeKey;
  taskTrigger?: ConversationView["taskTrigger"];
}): React.ReactNode {
  const key = contextNode(notices[0]);
  const loadMore = React.useContext(ContextNoticeContinuationContext);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const cursor = notices.find(notice => notice.context_cursor)?.context_cursor;
  const entries = notices.map(notice => {
    const reference = notice.context_content_ref;
    if (!reference) throw new Error(t("chat.contextNotice.unavailable"));
    const { name, tracked } = noticePresentation(notice, taskTrigger);
    // CSM 封存更新的身份明确区分 delta、首次激活及重建；不从哈希变化推断。
    const updateId = `source-update:${notice.context_source_id}:${notice.context_source_revision}:delta`;
    const updated = reference.kind === "sealed_contribution" &&
      (reference.contribution_id === updateId || reference.contribution_id?.startsWith(`${updateId}:`));
    const detail = [updated && t("chat.contextNotice.updated"), tracked && t("chat.contextNotice.csmTracking")]
      .filter(Boolean).join(" · ");
    return { id: notice.id, reference, name, detail };
  });
  const counts = new Map<string, number>();
  for (const { name } of entries) counts.set(name, (counts.get(name) ?? 0) + 1);
  const sources = entries.map(({ id, name, ...source }, index) => ({
    id, ...source, name: counts.get(name) === 1 ? name : t("chat.contextNotice.sourceTitle", name, formatNumber(index + 1)),
  }));
  const label = t("chat.contextNotice.groupTitle", formatNumber(entries.length));
  const tooltip = [label, ...[...counts.keys()].slice(0, 2), t("chat.contextNotice.expandHint")].join(" · ");
  return <TranscriptSourceDisclosure node={key} className="chat-context-notice" markerClass="chat-context-marker"
    markerAttributes={nodeAttributes(key, parentNode)} contextMarker={notices.map(notice => notice.id).join(" ")}
    contextTarget={{ contextSources: sources }} label={label} tooltip={tooltip} title={t("chat.contextNotice.title")}
    rule={<span className="chat-context-rule" aria-hidden="true" />}
    entries={sources.map(({ id, ...source }) => ({ id, label: source.name, detail: source.detail, target: { contextSources: [source] } }))}>
    {cursor ? <button type="button" disabled={!loadMore || loading} onClick={async () => {
      if (!loadMore) return;
      setLoading(true); setError(null);
      try { await loadMore(cursor); }
      catch (cause) { setError(errorMessage(cause)); }
      finally { setLoading(false); }
    }}>{t(loading ? "chat.contextNotice.loadingMore" : "chat.contextNotice.loadMore")}</button> : null}
    {error ? <div className="failure-summary bt-error-notice" role="alert">{failureSummary(error)}</div> : null}
  </TranscriptSourceDisclosure>;
}
