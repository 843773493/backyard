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

/** 注入来源的简短标题；来源种类来自后端 structured_prompt_kind，不在前端推断。 */
const NOTICE_NAMES: Readonly<Record<string, string>> = {
  csm_protocol: "sourceProtocol",
  agent_instructions: "agentInstructions",
  runtime_identity: "runtimeIdentity",
  "todo-list": "todoRules",
  todo_list: "todoRules",
  "filesystem-rules": "filesystemRules",
  filesystem_rules: "filesystemRules",
  "compact-tool-usage": "compactionRules",
  compact_tool_usage: "compactionRules",
  skill_catalog_metadata: "skillCatalog",
  mcp_tool_catalog: "toolCatalog",
  workspace_agents: "workspaceInstructions",
  team_coordination_policy: "teamRules",
  skill: "skill",
  persistent_task_policy: "persistentTaskRules",
  goal_control_policy: "goalRules",
  goal_state: "goalState",
  goal_objective_updated: "goalState",
  goal_budget_limited: "goalState",
  goal_advance: "goalAdvance",
  goal_continuation: "goalAdvance",
  task_input: "task",
  generated_session_result: "taskResult",
  delegated_task: "delegatedTask",
  persistent_task: "persistentTask",
  persistent_task_check: "persistentTaskCheck",
  session_message: "sessionMessage",
  team_membership: "teamMembership",
  team_task_assignment: "teamTask",
  team_task_update: "teamTaskUpdate",
  team_task_steer: "teamTaskSteer",
  terminal_execution_completed: "terminalCompleted",
  mcp_connection_completed: "mcpCompleted",
  execution_resume: "executionResume",
  channel_message_source: "channelMessage",
  runtime_state_changed: "runtimeStateChanged",
  debug_user_action: "debugAction",
  checkpoint_reminder: "interruption",
};

function noticeName(notice: TurnResponseItem, taskTrigger: ConversationView["taskTrigger"]) {
  const kind = notice.context_kind ?? "";
  const name = NOTICE_NAMES[kind];
  if (name) return t(`chat.contextNotice.${name}`);
  if (kind === "runtime_state" && notice.context_source_id === "persistent-task:goal-control") {
    return t("chat.contextNotice.goalState");
  }
  if (kind === "task_input") return t(taskTrigger === "goal" ? "chat.contextNotice.goalAdvance" : "chat.contextNotice.task");
  if (kind.endsWith("_retry")) return t("chat.contextNotice.retry");
  if (kind.startsWith("persistent_task")) return t("chat.contextNotice.persistentTask");
  if (kind.startsWith("team_") || kind === "session_message") return t("chat.contextNotice.team");
  return t("chat.contextNotice.runtimeNotice");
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
    const name = noticeName(notice, taskTrigger);
    const tracked = notice.context_source_tracking_at_seal === "tracked";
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
