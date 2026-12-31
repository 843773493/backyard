import { t } from "../../../../../shared/core/i18n/index.js";
import type { ResourceAction, TerminalAppearanceChange, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import { gatewayWorkspaceOwner, workspaceOwnerFromKey, runtimeResourceUri, type WorkspaceRequestSelection } from "../../../api/workspaceIdentity";
import { copyTextToClipboard } from "../../../utils/clipboard";
import type { PanelToolbarControl } from "./PanelToolbar";
import type { TerminalViewerHandle } from "./TerminalViewer";

type TerminalAction = Extract<PanelToolbarControl, { kind: "action" }>;

interface TerminalActions {
  workspace: WorkspaceRequestSelection | null;
  viewer: TerminalViewerHandle | null;
  runFrame: TerminalViewerHandle["run"];
  refresh: () => void | Promise<void>;
  busy: boolean;
  targetUnavailable?: boolean;
  runResource: (action: ResourceAction) => void | Promise<void>;
  changeAppearance: (change: TerminalAppearanceChange) => Promise<void>;
  rename: TerminalAction["run"];
  pickIcon: () => Promise<string | undefined>;
}

export function terminalDeleteReason(entry: WorkspaceResourceDTO, busy: boolean, targetUnavailable?: boolean) {
  return busy ? t("resources.errors.operationInProgress")
    : targetUnavailable ? t("bottom.terminal.attach.threadTargetUnavailable")
    : !entry.available_actions.includes("delete")
      ? entry.error || t("workbench.resource.actionUnavailable", t("bottom.terminal.deleteTitle"))
      : undefined;
}

export function terminalCopyAction(owner: Parameters<typeof runtimeResourceUri>[0], entry: WorkspaceResourceDTO): TerminalAction {
  return { id: "copyUri", kind: "action", label: t("navigation.clipboard.copyUri"),
    run: () => copyTextToClipboard(runtimeResourceUri(owner, "terminal", entry.resource_id)) };
}

export function terminalKeepAction(entry: WorkspaceResourceDTO, disabled: boolean, run: TerminalAction["run"]): TerminalAction {
  const singleCommand = typeof entry.metadata?.last_command === "string";
  return { id: "keep", group: 3, kind: "action", icon: "pinned",
    label: t(singleCommand ? "resources.keepTerminalExecution" : "resources.keep"),
    tooltip: t(singleCommand ? "resources.keepTerminalExecutionHint" : "resources.keepInteractiveTerminalHint"),
    disabled, run };
}

export function terminalStopActions(entry: WorkspaceResourceDTO, disabled: boolean, run: TerminalAction["run"]): TerminalAction[] {
  return entry.available_actions.includes("stop")
    ? [{ id: "stop", group: 3, kind: "action", label: t("bottom.terminal.stop"), disabled, run }] : [];
}

export function canEditTerminalAppearance(entry: WorkspaceResourceDTO, busy: boolean) {
  return !busy && entry.available_actions.includes("terminal-appearance");
}

export function terminalActions(entry: WorkspaceResourceDTO, actions: TerminalActions): TerminalAction[] {
  const { viewer, runFrame, refresh, busy, targetUnavailable, runResource, changeAppearance, rename, pickIcon } = actions;
  const can = (action: ResourceAction) => !busy && !targetUnavailable && entry.available_actions.includes(action);
  const controls: TerminalAction[] = viewer?.hasFrame
    ? ([viewer.connected ? "disconnect" : "connect", "search", "refresh"] as const).map(command => ({
      id: command, group: 1, kind: "action", label: t(command === "refresh" ? "bottom.terminal.refreshSnapshot" : `bottom.terminal.${command}`),
      disabled: !viewer.ready, run: () => runFrame(entry.resource_id, command),
    }))
    : [{ id: "refresh", group: 1, kind: "action", label: t("bottom.terminal.refreshSnapshot"), run: refresh }];
  const { workspace } = actions;
  const owner = !workspace ? null : typeof workspace === "string" ? workspaceOwnerFromKey(workspace) : gatewayWorkspaceOwner(workspace);
  if (owner && owner.workspaceId === entry.workspace_id && entry.status !== "deleted") {
    controls.unshift(terminalCopyAction(owner, entry));
  }
  const canEditAppearance = canEditTerminalAppearance(entry, busy);
  controls.push({ id: "rename", group: 2, kind: "action", label: t("bottom.terminal.rename"), disabled: !canEditAppearance, run: rename },
  { id: "changeIcon", group: 2, kind: "action", label: t("bottom.terminal.changeIcon"), disabled: !canEditAppearance, run: async () => {
    const icon = await pickIcon();
    if (icon !== undefined && icon !== (entry.metadata?.icon ?? "")) await changeAppearance({ icon });
  } });
  if (entry.retention_scope === "thread") controls.push(terminalKeepAction(entry, !can("promote"), () => runResource("promote")));
  const deleteReason = terminalDeleteReason(entry, busy, targetUnavailable);
  controls.push(...terminalStopActions(entry, busy || !!targetUnavailable, () => runResource("stop")),
    { id: "delete", group: 3, kind: "action", label: t("bottom.terminal.delete"),
    tooltip: deleteReason, disabled: Boolean(deleteReason), run: () => runResource("delete") });
  return controls;
}
