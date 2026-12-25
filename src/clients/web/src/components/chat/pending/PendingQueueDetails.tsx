import { formatDate, t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import { errorMessage } from "../../../utils/errorMessage";
import type { Message } from "../../../types/backend";
import type { ConversationView } from "../../../types/frontend";
import { ComposerDiagnosticsContext } from "../../composer/ComposerDiagnosticsContext";
import AnchoredOverlay from "../../overlays/AnchoredOverlay";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import PendingAttachmentBadge from "./PendingAttachmentBadge";

const QUEUE_DRAG_TYPE = "application/x-backyard-pending-message";
type QueueEditAction = {
  run: (message: Message, operationId?: string) => Promise<void>;
  pickModel?: () => Promise<void>;
  unavailable?: string;
};

function pendingMessageId(row: ConversationView): string {
  return row.userMessage?.message_id ?? row.conversationId;
}

const PendingQueueItem = React.memo(function PendingQueueItem({
  conversation,
  onRemove,
  onSteer,
  editAction,
  reorder,
  operationFeedback,
}: {
  reorder?: { disabled: boolean; start: () => void; end: () => void; drop: () => void; move: (direction: number) => void };
  conversation: ConversationView;
  onRemove?: (messageId: string) => Promise<void>;
  editAction?: QueueEditAction;
  operationFeedback?: readonly { label: string; message: string }[];
  onSteer?: (messageId: string, expectedThreadRevision: number) => Promise<void>;
}): React.ReactNode {
  const userMessage = conversation.userMessage;
  const preview = userMessage ?? conversation.queueSourcePreview;
  const messageId = pendingMessageId(conversation);
  const sourceLabel = conversation.taskTrigger ? t(`chat.turn.source.${conversation.taskTrigger}`) : undefined;
  const [menu, setMenu] = React.useState<"more" | null>(null);
  const [actionRunning, setActionRunning] = React.useState(false);
  const [error, setError] = React.useState(false);
  const moreAnchor = React.useRef<HTMLButtonElement>(null);
  const closeMenu = React.useCallback(() => setMenu(null), []);
  const report = React.useContext(ComposerDiagnosticsContext);

  React.useEffect(() => {
    setMenu(null);
    setError(false);
  }, [preview?.content, messageId]);

  if (!preview) {
    return null;
  }
  const content = preview.content || sourceLabel || "";
  const recoverable = conversation.steeringNotApplied;
  const modelWait = conversation.modelWait;
  const status = modelWait ? modelWait.retryAt
    ? t("chat.pending.modelRetryAt", formatDate(new Date(modelWait.retryAt), { hour: "numeric", minute: "2-digit", second: "2-digit" }))
    : t("chat.pending.modelProbing")
    : t(recoverable ? "composer.steer.notApplied" : conversation.pendingSteering ? "composer.steer.pending" : "chat.pending.queued");
  const messageLabel = content || t("chat.pending.attachment");
  const revision = conversation.queueThreadRevision;
  const moreLabel = t("composer.status.more");
  const pickModel = modelWait && userMessage ? editAction?.pickModel : undefined;
  const hasMenu = recoverable ? Boolean(onRemove) : Boolean(editAction && userMessage && !pickModel);

  const runAction = async (action: () => Promise<void>) => {
    if (actionRunning) return;
    closeMenu();
    setActionRunning(true);
    setError(false);
    try {
      await action();
    } catch (actionError) {
      setError(true);
      report(`message_id=${messageId}: ${errorMessage(actionError)}`);
    } finally {
      setActionRunning(false);
    }
  };

  return (
    <div
      className="chat-pending-composer-item"
      role="listitem"
      data-message-id={messageId}
      data-turn-id={conversation.turnId}
      data-operation-id={conversation.queueOperationId}
      aria-label={recoverable ? `${messageLabel} · ${status}`
        : t("chat.pending.item", conversation.enqueueSequence ?? conversation.pendingPosition ?? "", messageLabel)}
      onKeyDown={event => {
        if (!menu || event.key !== "Escape" || event.nativeEvent.isComposing) return;
        event.preventDefault();
        event.stopPropagation();
        closeMenu();
        moreAnchor.current?.focus({ preventScroll: true });
      }}
      onDragOver={event => {
        if (reorder && !reorder.disabled && event.dataTransfer.types.includes(QUEUE_DRAG_TYPE)) {
          event.preventDefault(); event.dataTransfer.dropEffect = "move";
        }
      }}
      onDrop={event => {
        if (!reorder || reorder.disabled || !event.dataTransfer.types.includes(QUEUE_DRAG_TYPE)) return;
        event.preventDefault(); event.stopPropagation(); reorder.drop();
      }}
    >
      <div className="chat-pending-composer-item-row">
        {reorder ? <TooltipButton type="button" className="chat-pending-drag-handle"
          draggable={!reorder.disabled} disabled={reorder.disabled}
          tooltip={t("chat.pending.reorder")}
          tooltipPlacement="right"
          aria-label={t("chat.pending.reorder")}
          onDragStart={event => { event.stopPropagation(); event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData(QUEUE_DRAG_TYPE, messageId); reorder.start(); }}
          onDragEnd={reorder.end} onKeyDown={event => {
            if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
              event.preventDefault(); event.stopPropagation(); reorder.move(event.key === "ArrowUp" ? -1 : 1);
            }
          }}><span className="codicon codicon-gripper" aria-hidden="true" /></TooltipButton> : null}
        <PendingAttachmentBadge attachments={preview.attachments} />
        <TooltipText className="chat-pending-composer-item-content" tooltip={content || undefined}>
          {content}
        </TooltipText>
        {error ? <TooltipText className="chat-pending-error needs-attention" role="alert" aria-label={t("composer.operationFailed")} tooltip={t("composer.operationFailed")}>
          <span className="codicon codicon-warning" aria-hidden="true" />
        </TooltipText> : null}
        {operationFeedback?.map(({ label, message }) => <TooltipText key={label}
          className="chat-pending-error needs-attention" role="alert" tabIndex={0} aria-label={label}
          tooltip={`${label}: ${message}`}>
          <span className="codicon codicon-warning" aria-hidden="true" />
        </TooltipText>)}
        <TooltipText className={`chat-pending-state${recoverable ? " chat-pending-state-unapplied" : ""}${modelWait ? " chat-pending-model-wait" : ""}`} aria-label={status}
          tooltipPlacement={recoverable ? "top-end" : undefined}
          tooltip={recoverable ? t("composer.steer.notAppliedHint")
            : [sourceLabel, status, conversation.waitingReason].filter(Boolean).join("\n")}>
          {!recoverable && <span className={`codicon ${modelWait ? "codicon-clock" : "codicon-list-ordered"}`} aria-hidden="true" />}
          <span className="chat-pending-state-label">{status}</span>
        </TooltipText>
        {onSteer && !modelWait && conversation.queueSteerable && revision !== undefined ? <TooltipButton
          type="button" className="chat-pending-direction-button" disabled={actionRunning}
          aria-label={t("composer.steer.action")} tooltip={t("composer.steer.hint")} tooltipPlacement="top-end"
          onClick={() => void runAction(() => onSteer(messageId, revision))}>
          <span className="codicon codicon-send chat-pending-policy-icon" aria-hidden="true" />
          <span className="chat-pending-compact-label">{t("composer.steer.action")}</span>
        </TooltipButton> : null}
        {pickModel && editAction && userMessage ? <TooltipButton type="button" className="chat-pending-direction-button"
          aria-label={t("chat.pending.changeModel")} tooltip={editAction.unavailable ?? t("chat.pending.changeModelHint")}
          aria-disabled={Boolean(editAction.unavailable) || actionRunning}
          onClick={() => {
            if (!editAction.unavailable) void runAction(async () => {
              await editAction.run(userMessage, conversation.queueOperationId);
              await pickModel();
            });
          }}>
          <span className="codicon codicon-edit chat-pending-policy-icon" aria-hidden="true" />
          <span className="chat-pending-compact-label">{t("chat.pending.changeModel")}</span>
        </TooltipButton> : null}
        {editAction && recoverable && userMessage ? <TooltipButton type="button" className="composer-submission-action"
          aria-label={t("composer.steer.recover")} tooltip={editAction.unavailable ?? t("composer.steer.recoverHint")}
          aria-disabled={Boolean(editAction.unavailable) || actionRunning}
          onClick={() => { if (!editAction.unavailable) void runAction(() => editAction.run(userMessage, conversation.queueOperationId)); }}>
          <span className="codicon codicon-edit" aria-hidden="true" />
        </TooltipButton> : null}
        {hasMenu ? <TooltipButton type="button" className="composer-submission-action"
          ref={moreAnchor} aria-label={moreLabel} tooltip={moreLabel}
          aria-haspopup="menu" aria-expanded={menu === "more"} aria-disabled={actionRunning}
          onClick={() => { if (!actionRunning) setMenu(open => open === "more" ? null : "more"); }}>
          <span className="codicon codicon-ellipsis" aria-hidden="true" />
        </TooltipButton> : null}
        {onRemove && !recoverable ? <TooltipButton type="button" className="composer-submission-action"
          aria-label={t("chat.pending.withdraw")} tooltip={t("chat.pending.withdraw")}
          disabled={actionRunning} onClick={() => void runAction(() => onRemove(messageId))}>
          <span className="codicon codicon-trash" aria-hidden="true" />
        </TooltipButton> : null}
      </div>
      {hasMenu ? <AnchoredOverlay open={menu === "more"} anchorRef={moreAnchor} placement="top-end" manageFocus onClose={closeMenu}>
        <div className="composer-view-menu chat-pending-direction-menu chat-pending-more-menu" role="menu" aria-label={moreLabel}>
          {recoverable && onRemove ? <TooltipButton type="button" role="menuitem"
            onClick={() => void runAction(() => onRemove(messageId))}>
            <span className="codicon codicon-trash" aria-hidden="true" />
            {t("composer.steer.discard")}
          </TooltipButton> : editAction && userMessage ? <TooltipButton type="button" role="menuitem" aria-disabled={Boolean(editAction.unavailable)}
            aria-description={editAction.unavailable} tooltip={editAction.unavailable ?? t("chat.pending.editHint")}
            onClick={() => { if (!editAction.unavailable) void runAction(() => editAction.run(userMessage, conversation.queueOperationId)); }}>
            <span className="codicon codicon-edit" aria-hidden="true" />
            {t("chat.pending.edit")}
          </TooltipButton> : null}
        </div>
      </AnchoredOverlay> : null}
    </div>
  );
});

interface PendingQueueRowsProps {
  queued: readonly ConversationView[];
  recoverable?: readonly ConversationView[];
  onReorder?: (messageIds: string[], expectedThreadRevision: number) => Promise<void>;
  onRemove?: (messageId: string) => Promise<void>;
  onDiscard?: (target: { messageId: string; operationId?: string }) => Promise<void>;
  editAction?: QueueEditAction;
  feedbackByMessage?: ReadonlyMap<string, readonly { label: string; message: string }[]>;
  onSteer?: (messageId: string, expectedThreadRevision: number) => Promise<void>;
}

function PendingQueueRows({ queued, recoverable = [], onRemove, onDiscard, onSteer, onReorder, editAction, feedbackByMessage }: PendingQueueRowsProps): React.ReactNode {
  const [optimistic, setOptimistic] = React.useState<{ ids: string[]; revision: number }>();
  const dragging = React.useRef<string>();
  const revision = queued[0]?.queueThreadRevision;
  const movable = new Map(queued.filter(item => item.queueReorderable).map(item => [pendingMessageId(item), item]));
  const ids = [...movable.keys()];
  const applicable = optimistic && revision === optimistic.revision && ids.length === optimistic.ids.length
    && optimistic.ids.every(id => movable.has(id));
  let slot = 0;
  const ordered = applicable ? queued.map(item => {
    if (!item.queueReorderable) return item;
    const messageId = optimistic.ids[slot++];
    return movable.get(messageId)!;
  }) : queued;
  const reorder = (from: string, to: number) => {
    if (!onReorder || revision === undefined || applicable || to < 0 || to >= ids.length) return;
    const next = [...ids], old = next.indexOf(from);
    if (old < 0 || old === to) return;
    next.splice(old, 1); next.splice(to, 0, from);
    const intent = { ids: next, revision };
    setOptimistic(intent);
    void onReorder(next, revision).catch(cause => report(errorMessage(cause)))
      .finally(() => setOptimistic(current => current === intent ? undefined : current));
    // 乐观顺序只属于展示；对账失败也恢复最近的权威快照，由原实时订阅继续同步。
  };
  const report = React.useContext(ComposerDiagnosticsContext);

  return [...ordered, ...recoverable].map(conversation => <PendingQueueItem
    key={conversation.queueOperationId ?? conversation.conversationId}
    conversation={conversation}
    reorder={onReorder && !conversation.steeringNotApplied && conversation.queueReorderable && ids.length > 1 ? {
      disabled: Boolean(applicable) || revision === undefined,
      start: () => { dragging.current = pendingMessageId(conversation); },
      end: () => { dragging.current = undefined; },
      drop: () => { if (dragging.current) reorder(dragging.current, ids.indexOf(pendingMessageId(conversation))); dragging.current = undefined; },
      move: direction => reorder(pendingMessageId(conversation), ids.indexOf(pendingMessageId(conversation)) + direction),
    } : undefined}
    onRemove={conversation.steeringNotApplied
      ? onDiscard && (messageId => onDiscard({ messageId, operationId: conversation.queueOperationId }))
      : conversation.queueWithdrawable ? onRemove : undefined}
    onSteer={conversation.steeringNotApplied ? undefined : onSteer}
    editAction={conversation.userMessage && (conversation.queueEditable || conversation.steeringNotApplied) ? editAction : undefined}
    operationFeedback={feedbackByMessage?.get(pendingMessageId(conversation))}
  />);
}

class PendingQueueList extends React.Component<React.PropsWithChildren<{ queued: readonly ConversationView[] }>> {
  private readonly list = React.createRef<HTMLDivElement>();
  private motions: Animation[] = [];

  getSnapshotBeforeUpdate(): ReadonlyMap<string, number> | null {
    const list = this.list.current;
    if (!list || !this.props.queued.length) return null;
    const localIds = new Set(Array.from(list.querySelectorAll(":scope > .composer-submission-row[data-operation-id]"),
      row => row.getAttribute("data-operation-id")));
    if (!localIds.size || !this.props.queued.some(row => row.queueOperationId && localIds.has(row.queueOperationId))) return null;
    if (!list.getClientRects().length || list.ownerDocument.defaultView?.matchMedia("(prefers-reduced-motion: reduce)").matches) return null;

    const top = list.getBoundingClientRect().top;
    return new Map(Array.from(list.querySelectorAll<HTMLElement>(":scope > [data-operation-id]"),
      row => [row.dataset.operationId!, row.getBoundingClientRect().top - top]));
  }

  componentDidUpdate(_previous: typeof this.props, _state: unknown, before: ReadonlyMap<string, number> | null): void {
    const list = this.list.current;
    if (!list || !before || !list.getClientRects().length) return;
    this.motions.forEach(motion => motion.cancel());
    const top = list.getBoundingClientRect().top;
    // 接纳前后的行按原操作身份匹配。只移动绘制位置，列表和按钮直接采用最终布局。
    const moves = Array.from(list.querySelectorAll<HTMLElement>(":scope > [data-operation-id]")).flatMap(row => {
      const previousTop = before.get(row.dataset.operationId!);
      if (previousTop === undefined) return [];
      const dy = previousTop - (row.getBoundingClientRect().top - top);
      return Math.abs(dy) > 0.5 ? [{ row, dy }] : [];
    });
    this.motions = moves.map(({ row, dy }) => row.animate(
      [{ transform: `translateY(${dy}px)` }, { transform: "translateY(0)" }],
      { duration: 180, easing: "ease-out" },
    ));
  }

  componentWillUnmount(): void {
    this.motions.forEach(motion => motion.cancel());
  }

  render(): React.ReactNode {
    return <div ref={this.list} role="list">{this.props.children}</div>;
  }
}

export default function PendingQueueDetails({ queued, recoverable, readOnly = false, recoveryRows, feedback, ...actions }: PendingQueueRowsProps & {
  readOnly?: boolean;
  recoveryRows?: readonly React.ReactNode[];
  feedback?: React.ReactNode;
}): React.ReactNode {
  if (!queued.length && !recoverable?.length && !recoveryRows?.length) return null;

  return (
    <div
      className="chat-pending-composer-bar"
      data-queue-size={queued.length}
    >
      {feedback}
      <PendingQueueList queued={queued}>
        {/* 写入资格变化时重置后端队列的瞬时交互，本机恢复草稿继续保留。 */}
        <PendingQueueRows key={readOnly ? "read-only" : "writable"} queued={queued} recoverable={recoverable}
          {...(!readOnly ? actions : undefined)} />
        {recoveryRows}
      </PendingQueueList>
    </div>
  );
}
