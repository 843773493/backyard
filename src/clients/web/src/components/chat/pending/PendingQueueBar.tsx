import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { errorMessage } from "../../../utils/errorMessage";
import {
  QUEUE_DISPATCH_POLICIES,
  QUEUE_DISPATCH_POLICY_LABELS,
} from "../../queueDispatchPolicyPresentation";

import type { ComposerDelivery } from "../../../types/backend";
import type { ConversationView } from "../../../types/frontend";
import { queuedThreadMessages } from "../../../state/threadStatus";
import { ComposerDiagnosticsContext } from "../../composer/ComposerDiagnosticsContext";
import AnchoredOverlay from "../../overlays/AnchoredOverlay";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";

const PendingQueueItem = React.memo(function PendingQueueItem({
  conversation,
  onRemove,
  onChangePolicy,
  reorder,
}: {
  reorder?: { disabled: boolean; failed: boolean; start: () => void; end: () => void; drop: () => void; move: (direction: number) => void };
  conversation: ConversationView;
  onRemove: (messageId: string) => Promise<void>;
  onChangePolicy: (
    messageId: string,
    policy: ComposerDelivery,
    expectedThreadRevision?: number,
  ) => Promise<void>;
}): React.ReactNode {
  const userMessage = conversation.userMessage;
  const [menuOpen, setMenuOpen] = React.useState(false);
  const [actionRunning, setActionRunning] = React.useState(false);
  const [error, setError] = React.useState(false);
  const menuAnchor = React.useRef<HTMLButtonElement>(null);
  const closeMenu = React.useCallback(() => setMenuOpen(false), []);
  const report = React.useContext(ComposerDiagnosticsContext);

  React.useEffect(() => {
    setMenuOpen(false);
    setError(false);
  }, [userMessage?.content, userMessage?.message_id]);

  if (!userMessage || !conversation.queueDispatchPolicy) {
    return null;
  }
  const policyLabel = QUEUE_DISPATCH_POLICY_LABELS[conversation.queueDispatchPolicy];
  const deliveryLabel = t("chat.pending.direction", policyLabel);

  const runAction = async (action: () => Promise<void>) => {
    if (actionRunning) return;
    closeMenu();
    setActionRunning(true);
    setError(false);
    try {
      await action();
    } catch (actionError) {
      setError(true);
      report(`message_id=${userMessage.message_id}: ${errorMessage(actionError)}`);
    } finally {
      setActionRunning(false);
    }
  };

  return (
    <div
      className="chat-pending-composer-item"
      role="listitem"
      data-message-id={userMessage.message_id}
      data-turn-id={conversation.turnId}
      aria-label={t("chat.pending.item", conversation.enqueueSequence ?? conversation.pendingPosition ?? "", userMessage.content)}
      onKeyDown={event => {
        if (!menuOpen || event.key !== "Escape" || event.nativeEvent.isComposing) return;
        event.preventDefault();
        event.stopPropagation();
        closeMenu();
        menuAnchor.current?.focus({ preventScroll: true });
      }}
      onDragOver={event => { if (reorder && !reorder.disabled) { event.preventDefault(); event.dataTransfer.dropEffect = "move"; } }}
      onDrop={event => { event.preventDefault(); event.stopPropagation(); reorder?.drop(); }}
    >
      <div className="chat-pending-composer-item-row">
        {reorder ? <TooltipButton type="button" className={`chat-pending-drag-handle${reorder.failed ? " needs-attention" : ""}`}
          draggable={!reorder.disabled} disabled={reorder.disabled}
          tooltip={t(reorder.failed ? "thread.status.reorderFailed" : "chat.pending.reorder")}
          aria-label={t(reorder.failed ? "thread.status.reorderFailed" : "chat.pending.reorder")}
          onDragStart={event => { event.stopPropagation(); event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("application/x-boxteam-pending-message", userMessage.message_id); reorder.start(); }}
          onDragEnd={reorder.end} onKeyDown={event => {
            if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
              event.preventDefault(); event.stopPropagation(); reorder.move(event.key === "ArrowUp" ? -1 : 1);
            }
          }}><span className={`codicon ${reorder.failed ? "codicon-warning" : "codicon-gripper"}`} aria-hidden="true" />
          {reorder.failed ? <span className="visually-hidden" role="alert">{t("thread.status.reorderFailed")}</span> : null}</TooltipButton> : null}
        <TooltipText className="chat-pending-composer-item-content" tooltip={userMessage.content || undefined}>
          {userMessage.content || t("chat.pending.attachment")}
        </TooltipText>
        {error ? <TooltipText className="chat-pending-error needs-attention" role="alert" tooltip={t("composer.operationFailed")}>
          <span className="codicon codicon-warning" aria-hidden="true" />
          <span>{t("composer.operationFailed")}</span>
        </TooltipText> : null}
        <TooltipButton
          ref={menuAnchor}
          type="button"
          className="chat-pending-direction-button"
          aria-disabled={actionRunning}
          aria-busy={actionRunning}
          aria-label={deliveryLabel}
          tooltip={conversation.waitingReason ? `${deliveryLabel}\n${conversation.waitingReason}` : deliveryLabel}
          aria-expanded={menuOpen}
          aria-haspopup="menu"
          onClick={() => { if (!actionRunning) setMenuOpen(open => !open); }}
        >
          <span className="chat-pending-compact-label">{policyLabel}</span>
          <span className={`codicon ${conversation.queueDispatchPolicy === "supplement" ? "codicon-send" : conversation.queueDispatchPolicy === "after_execution" ? "codicon-clock" : "codicon-debug-pause"} chat-pending-policy-icon`} aria-hidden="true" />
          <span className={`codicon ${actionRunning ? "codicon-loading codicon-modifier-spin" : "codicon-chevron-down"}`} aria-hidden="true" />
        </TooltipButton>
      </div>
      <AnchoredOverlay open={menuOpen} anchorRef={menuAnchor} placement="top-end" manageFocus onClose={closeMenu}>
        <div className="composer-view-menu chat-pending-direction-menu" role="menu" aria-label={t("chat.pending.directionMenu")}
          onKeyDown={event => {
            const { key } = event;
            if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return;
            event.preventDefault();
            event.stopPropagation();
            const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button:not(:disabled)"));
            const index = items.indexOf(event.target as HTMLButtonElement);
            const next = key === "Home" ? 0 : key === "End" ? items.length - 1
              : (index + (key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
            items[next]?.focus();
          }}>
          {QUEUE_DISPATCH_POLICIES.map((policy) => (
            <button
              key={policy}
              type="button"
              role="menuitemradio"
              aria-checked={conversation.queueDispatchPolicy === policy}
              disabled={Boolean(conversation.jobId && policy === "supplement")}
              onClick={() => {
                if (conversation.queueDispatchPolicy === policy) closeMenu();
                else void runAction(() => onChangePolicy(
                  userMessage.message_id,
                  policy,
                  conversation.queueThreadRevision,
                ));
              }}
            >
              <span className="codicon codicon-check" aria-hidden="true" />
              {QUEUE_DISPATCH_POLICY_LABELS[policy]}
            </button>
          ))}
          <div className="chat-pending-menu-separator" role="separator" />
          <button type="button" role="menuitem" onClick={() => void runAction(() => onRemove(userMessage.message_id))}>
            <span className="codicon codicon-trash" aria-hidden="true" />{t("chat.pending.withdraw")}
          </button>
        </div>
      </AnchoredOverlay>
    </div>
  );
});

export default function PendingQueueBar({
  conversations,
  onRemove,
  onChangePolicy,
  onReorder,
}: {
  onReorder?: (messageIds: string[], expectedThreadRevision: number) => Promise<void>;
  conversations: ConversationView[];
  onRemove: (messageId: string) => Promise<void>;
  onChangePolicy: (
    messageId: string,
    policy: ComposerDelivery,
    expectedThreadRevision?: number,
  ) => Promise<void>;
}): React.ReactNode {
  const queued = React.useMemo(
    () => queuedThreadMessages(conversations),
    [conversations],
  );
  const [optimistic, setOptimistic] = React.useState<{ ids: string[]; revision: number }>();
  const [failedReorder, setFailedReorder] = React.useState<string>();
  const dragging = React.useRef<string>();
  const revision = queued[0]?.queueThreadRevision;
  const movable = queued.filter(item => item.queueReorderable);
  const ids = movable.map(item => item.userMessage!.message_id);
  const applicable = optimistic && revision === optimistic.revision && ids.length === optimistic.ids.length
    && ids.every(id => optimistic.ids.includes(id));
  let slot = 0;
  const ordered = applicable ? queued.map(item => {
    if (!item.queueReorderable) return item;
    const messageId = optimistic.ids[slot++];
    return movable.find(value => value.userMessage!.message_id === messageId)!;
  }) : queued;
  const reorder = (from: string, to: number) => {
    if (!onReorder || revision === undefined || applicable || to < 0 || to >= ids.length) return;
    const next = [...ids], old = next.indexOf(from);
    if (old < 0 || old === to) return;
    next.splice(old, 1); next.splice(to, 0, from);
    const intent = { ids: next, revision };
    setOptimistic(intent);
    setFailedReorder(undefined);
    void onReorder(next, revision).catch(cause => { setFailedReorder(from); report(errorMessage(cause)); })
      .finally(() => setOptimistic(current => current === intent ? undefined : current));
    // 乐观顺序只属于展示；对账失败也恢复最近的权威快照，由原实时订阅继续同步。
  };
  const report = React.useContext(ComposerDiagnosticsContext);

  if (queued.length === 0) {
    return null;
  }

  return (
    <div
      className="chat-pending-composer-bar"
      aria-label={t("chat.pending.count", queued.length)}
      data-queue-size={queued.length}
    >
      <div role="list">
        {ordered.map((conversation) => (
          <PendingQueueItem
            key={conversation.conversationId}
            conversation={conversation}
            reorder={onReorder && conversation.queueReorderable && ids.length > 1 ? {
              disabled: Boolean(applicable) || revision === undefined,
              failed: failedReorder === conversation.userMessage!.message_id,
              start: () => { dragging.current = conversation.userMessage!.message_id; },
              end: () => { dragging.current = undefined; },
              drop: () => { if (dragging.current) reorder(dragging.current, ids.indexOf(conversation.userMessage!.message_id)); dragging.current = undefined; },
              move: direction => reorder(conversation.userMessage!.message_id, ids.indexOf(conversation.userMessage!.message_id) + direction),
            } : undefined}
            onRemove={onRemove}
            onChangePolicy={onChangePolicy}
          />
        ))}
      </div>
    </div>
  );
}
