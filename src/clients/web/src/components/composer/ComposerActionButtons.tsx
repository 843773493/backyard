import { t } from "../../../../shared/core/i18n/index.js";
import { useContext, useState } from "react";
import type { ExecutionControlAction } from "../../api/jobs";
import type { QueueDispatchPolicy } from "../../types/backend";
import { ChatItemMenuContext, type ChatItemMenuAction } from "../chat/itemContextMenu";
import { ComposerSendButton } from "./ComposerInput";

const STOP_DEFAULTS = ["pause", "interrupt"] as const;
type ComposerStopDefault = (typeof STOP_DEFAULTS)[number];
const ENTER_DEFAULTS = [
  { value: "queue", labelKey: "composer.actions.send.after_execution" },
  { value: "steer", labelKey: "composer.steer.action" },
] as const;
const ORDINARY_DELIVERY = [
  { value: "after_execution", labelKey: "queueDispatch.afterExecution" },
  { value: "after_execution_interrupt", labelKey: "queueDispatch.afterExecutionInterrupt" },
] as const;
type ComposerEnterDefault = (typeof ENTER_DEFAULTS)[number]["value"];
const CONTROL_DECORATION = {
  pause: { icon: "debug-pause", tone: "control" },
  resume: { icon: "debug-continue", tone: "control" },
  interrupt: { icon: "debug-stop", tone: "warning" },
  stop: { icon: "stop-circle", tone: "danger" },
} as const satisfies Record<ExecutionControlAction, NonNullable<ChatItemMenuAction["decoration"]>>;

export default function ComposerActionButtons({
  hasContent, sendBlocked, slashSubmitLabel, hasActiveJob, stopPending, pausing, canResume,
  controlReady, defaultStopAction, onSetDefaultStopAction, onControl, onRefreshControl,
  defaultEnterAction, onSetDefaultEnterAction, ordinaryDelivery, onSetOrdinaryDelivery, onSend, onSupplement, backendBlocked,
}: {
  hasContent: boolean;
  sendBlocked: boolean;
  backendBlocked?: boolean;
  slashSubmitLabel?: string;
  hasActiveJob: boolean;
  stopPending: boolean;
  pausing: boolean;
  canResume: boolean;
  controlReady: boolean;
  defaultStopAction: ComposerStopDefault;
  onSetDefaultStopAction?: (action: ComposerStopDefault) => void;
  defaultEnterAction: ComposerEnterDefault;
  onSetDefaultEnterAction?: (action: ComposerEnterDefault) => void;
  ordinaryDelivery: QueueDispatchPolicy;
  onSetOrdinaryDelivery: (policy: QueueDispatchPolicy) => void;
  onControl: (action: ExecutionControlAction) => void;
  onRefreshControl: () => void;
  onSend: () => void;
  onSupplement: () => void;
}) {
  const showMenu = useContext(ChatItemMenuContext);
  const [menuOpen, setMenuOpen] = useState(false);
  const controlDisabled = !controlReady || stopPending;
  const canSend = hasContent && !sendBlocked;
  const busy = !backendBlocked && (stopPending || pausing);
  const action = backendBlocked ? "send" : canResume && !pausing ? "resume" : hasActiveJob ? defaultStopAction : "send";
  const sendLabel = slashSubmitLabel ?? t("composer.actions.send");
  const passiveDelivery = ordinaryDelivery === "after_execution_interrupt";
  const label = busy ? t(pausing ? "composer.execution.pausing" : "composer.execution.applying")
    : action === "send" ? hasContent ? sendLabel : t("composer.actions.emptySend")
      : t(`composer.execution.${action}`);
  const primaryEnabled = !backendBlocked && !busy && (action === "send" ? canSend : !controlDisabled);
  const hasExecutionMenu = Boolean(onSetDefaultStopAction || hasActiveJob || canResume);
  const menuAvailable = !backendBlocked && Boolean(showMenu && (hasExecutionMenu || hasContent));
  const primaryHint = busy || action === "send"
    ? (canSend && !busy ? t("composer.execution.sendHint", label) : label)
    : t(`composer.execution.hint.${action}`);

  const openMenu = (source: HTMLButtonElement) => {
    if (!showMenu) return;
    const queuesMessage = hasActiveJob && !slashSubmitLabel;
    const emptyDraftHint = t("composer.actions.emptySend");
    const actions: ChatItemMenuAction[] = [{
      id: "send", label: queuesMessage ? t(passiveDelivery ? "queueDispatch.afterExecutionInterrupt" : "composer.actions.send.after_execution") : sendLabel,
      decoration: { icon: queuesMessage ? "list-ordered" : "send" },
      tooltip: !hasContent ? emptyDraftHint
        : queuesMessage ? t(passiveDelivery ? "composer.execution.passiveDeliveryHint" : "composer.actions.sendHint.after_execution")
          : t("composer.execution.sendHint", sendLabel),
      enabled: canSend, run: onSend,
    }];
    if (!slashSubmitLabel) actions.unshift({
      id: "steer", label: t("composer.steer.action"), decoration: { icon: "send" },
      tooltip: hasContent ? t("composer.steer.hint") : emptyDraftHint,
      enabled: canSend, run: onSupplement,
    });
    if (hasExecutionMenu) {
      const controls: { value: ExecutionControlAction; available: boolean }[] = [
        { value: canResume ? "resume" : "pause", available: canResume ? !pausing : hasActiveJob },
        { value: "interrupt", available: hasActiveJob },
      ];
      if (onSetDefaultStopAction) controls.push({ value: "stop", available: true });
      actions.push(...controls.map(({ value, available }, index) => ({
        id: value, label: t(`composer.execution.${value}`), tooltip: t(`composer.execution.hint.${value}`),
        decoration: CONTROL_DECORATION[value],
        enabled: available && !controlDisabled, separatorBefore: index === 0, run: () => onControl(value),
      })));
    }
    const submenus = onSetDefaultStopAction && onSetDefaultEnterAction ? [{
      id: "composerDefaults", label: t("composer.execution.settings"),
      tooltip: t("composer.execution.settingsHint"),
      actions: [
        ...STOP_DEFAULTS.map(value => ({
          id: `default.${value}`, label: t("composer.execution.defaultAction", t(`composer.execution.${value}`)),
          tooltip: "", checked: defaultStopAction === value, run: () => onSetDefaultStopAction(value),
        })),
        ...ENTER_DEFAULTS.map(({ value, labelKey }, index) => ({
          id: `enter.${value}`, label: t("composer.execution.defaultEnter", t(labelKey)),
          tooltip: "", separatorBefore: index === 0, checked: defaultEnterAction === value,
          run: () => onSetDefaultEnterAction(value),
        })),
        ...ORDINARY_DELIVERY.map(({ value, labelKey }, index) => ({
          id: `delivery.${value}`, label: t("composer.execution.defaultDelivery", t(labelKey)),
          tooltip: "", separatorBefore: index === 0, checked: ordinaryDelivery === value,
          run: () => onSetOrdinaryDelivery(value),
        })),
      ],
    }] : undefined;
    showMenu({ source, anchor: source, label: t("composer.execution.menu"), compact: true, actions, submenus, onVisibilityChange: setMenuOpen });
    if (!controlReady) onRefreshControl();
  };

  return (
    <ComposerSendButton
      id={action === "pause" || action === "interrupt" ? "interruptButton" : "sendButton"}
      data-testid="composer-send"
      type="button"
      label={label}
      tooltip={menuOpen ? "" : menuAvailable ? t("composer.execution.menuHint", primaryHint) : primaryHint}
      aria-disabled={!primaryEnabled}
      aria-busy={busy}
      aria-haspopup={menuAvailable ? "menu" : undefined}
      aria-expanded={menuAvailable ? menuOpen : undefined}
      onContextMenu={event => {
        if (!menuAvailable) return;
        event.preventDefault();
        openMenu(event.currentTarget);
      }}
      onKeyDown={event => {
        if (!menuAvailable || !(event.key === "ContextMenu" || event.shiftKey && event.key === "F10")) return;
        event.preventDefault();
        openMenu(event.currentTarget);
      }}
      onClick={() => {
        if (!primaryEnabled) return;
        if (action === "send") onSend();
        else onControl(action);
      }}>
      {busy ? <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" /> :
        action === "send" ? null : <span className={`codicon codicon-${CONTROL_DECORATION[action].icon}`} aria-hidden="true" />}
    </ComposerSendButton>
  );
}
