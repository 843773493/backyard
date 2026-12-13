import { t } from "../../../../../shared/core/i18n/index.js";
import type { ResourceAction, TerminalAppearanceChange, WorkspaceResourceDTO } from "../../../api/workspaceResources";
import type { PanelToolbarControl } from "./PanelToolbar";
import { terminalName, type TerminalViewerHandle } from "./TerminalViewer";

type TerminalAction = Extract<PanelToolbarControl, { kind: "action" }>;

interface TerminalActions {
  viewer: TerminalViewerHandle | null;
  runFrame: TerminalViewerHandle["run"];
  refresh: () => void | Promise<void>;
  busy: boolean;
  targetUnavailable?: boolean;
  runResource: (action: ResourceAction) => void | Promise<void>;
  changeAppearance: (change: TerminalAppearanceChange) => Promise<void>;
  inputName: (name: string) => Promise<string | undefined>;
  pickIcon: () => Promise<string | undefined>;
}

export function terminalDeleteReason(entry: WorkspaceResourceDTO, busy: boolean, targetUnavailable?: boolean) {
  return entry.thread_associations.length ? t("bottom.terminal.detachBeforeDelete")
    : busy ? t("resources.errors.operationInProgress")
    : targetUnavailable ? t("bottom.terminal.attach.threadTargetUnavailable")
    : !entry.available_actions.includes("delete")
      ? entry.error || t("workbench.resource.actionUnavailable", t("bottom.terminal.deleteTitle"))
      : undefined;
}

export function terminalKeepAction(entry: WorkspaceResourceDTO, disabled: boolean, run: TerminalAction["run"]): TerminalAction {
  const singleCommand = typeof entry.metadata?.last_command === "string";
  return { id: "keep", kind: "action", icon: "pinned",
    label: t(singleCommand ? "resources.keepTerminalExecution" : "resources.keep"),
    tooltip: t(singleCommand ? "resources.keepTerminalExecutionHint" : "resources.keepInteractiveTerminalHint"),
    disabled, run };
}

export function terminalActions(entry: WorkspaceResourceDTO, actions: TerminalActions): TerminalAction[] {
  const { viewer, runFrame, refresh, busy, targetUnavailable, runResource, changeAppearance, inputName, pickIcon } = actions;
  const can = (action: ResourceAction) => !busy && !targetUnavailable && entry.available_actions.includes(action);
  const controls: TerminalAction[] = viewer?.hasFrame
    ? (["connect", "disconnect", "search", "refresh"] as const).map(command => ({
      id: command, kind: "action", label: t(command === "refresh" ? "bottom.terminal.refreshSnapshot" : `bottom.terminal.${command}`),
      disabled: !viewer.ready, run: () => runFrame(entry.resource_id, command),
    }))
    : [{ id: "refresh", kind: "action", label: t("bottom.terminal.refresh"), run: refresh }];
  const canEditAppearance = !busy && entry.available_actions.includes("terminal-appearance");
  controls.push({ id: "rename", kind: "action", label: t("bottom.terminal.rename"), disabled: !canEditAppearance, run: async () => {
    const name = terminalName(entry);
    const title = (await inputName(name))?.trim();
    if (title && title !== name) await changeAppearance({ title });
  } }, { id: "changeIcon", kind: "action", label: t("bottom.terminal.changeIcon"), disabled: !canEditAppearance, run: async () => {
    const icon = await pickIcon();
    if (icon !== undefined && icon !== (entry.metadata?.icon ?? "")) await changeAppearance({ icon });
  } });
  if (entry.retention_scope === "thread") controls.push(terminalKeepAction(entry, !can("promote"), () => runResource("promote")));
  const deleteReason = terminalDeleteReason(entry, busy, targetUnavailable);
  controls.push({ id: "attach", kind: "action", label: t("resources.attachThread"),
    disabled: !can("attach"), run: () => runResource("attach") },
  { id: "detach", kind: "action", label: t("bottom.terminal.detach"),
    disabled: !can("detach") || entry.thread_associations.length === 0, run: () => runResource("detach") },
  { id: "stop", kind: "action", label: t("bottom.terminal.stop"),
    disabled: !can("stop"), run: () => runResource("stop") },
  { id: "delete", kind: "action", label: t("bottom.terminal.delete"),
    tooltip: deleteReason, disabled: Boolean(deleteReason), run: () => runResource("delete") });
  return controls;
}
