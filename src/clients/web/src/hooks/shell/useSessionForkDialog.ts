import { t } from '../../../../shared/core/i18n/index.js';
import { useEffect, useRef, useState } from "react";
import { getSessionForkSourcePoint } from "../../api/session/sessions";
import { HttpRequestError } from "../../api/http";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type {
  SessionForkMode,
  SessionForkRequest,
  SessionForkResult,
  SessionForkSourcePoint,
} from "../../types/backend";
import type { QuickForkDestination } from "../../types/frontend";
import { errorMessage } from "../../utils/errorMessage";

interface SafeForkAnchor {
  source_view_id: string;
  anchor_item_id: string;
  anchor_mode: "before";
  anchor_kind: string;
  anchor_preview: string;
}

export function forkAnchorLabel(anchor: { anchor_kind?: string | null; anchor_preview?: string | null } | null): string {
  if (anchor?.anchor_preview) return anchor.anchor_preview;
  const kind = anchor?.anchor_kind;
  return t(`navigation.fork.anchorKind.${
    kind === "user_input" || kind === "assistant_output" || kind === "tool_call" || kind === "tool_result"
      ? kind : "other"
  }`);
}

export interface SessionForkDialogState {
  sourceWorkspaceId: string;
  sourceSessionId: string;
  sourceThreadId: string | undefined;
  sourceAnchorItemId: string | null;
  mode: SessionForkMode;
  anchorMode: "inclusive" | "before";
  targetContainerUri: string;
  idempotencyKey: string;
  sourcePoint: SessionForkSourcePoint | null;
  frozenRequest: SessionForkRequest | null;
  publishedTitle?: string;
  loading: boolean;
  submitting: boolean;
  error: string | null;
  safeAnchor?: SafeForkAnchor;
  targetAgentError?: string;
}

export type SessionForkDialogSelection = Pick<SessionForkDialogState, "mode" | "anchorMode" | "targetContainerUri"> & {
  useSafeAnchor?: true;
};

export interface SessionForkSourceSelection {
  threadId?: string; turnId?: string; itemId?: string; upperBoundItemId?: string; groupItemIds?: readonly string[];
  sourceViewId?: string; sourceViewRevision?: number;
  quickDestination?: QuickForkDestination;
}

export interface SessionForkDialogInput {
  apiPort: number;
  forkSessionContext: (workspaceId: string, sourceSessionId: string, request: SessionForkRequest) => Promise<SessionForkResult>;
  readSessionSelectionIntent: () => number;
  onForkCreated?: (workspaceId: string, result: SessionForkResult, selectionIntent: number, notice?: string) => Promise<void>;
  invalidateSessionCatalog: (workspaceId: string) => void;
}

function forkPreflightFailure(error: unknown, sourceViewId?: string): Pick<SessionForkDialogState, "error" | "safeAnchor"> {
  if (error instanceof HttpRequestError && error.status === 409
    && typeof error.detail === "object" && error.detail !== null && "code" in error.detail
    && error.detail.code === "tool-protocol-boundary-conflict") {
    const anchor = "safe_anchor" in error.detail ? error.detail.safe_anchor : undefined;
    if (typeof anchor === "object" && anchor !== null
      && "source_view_id" in anchor && typeof anchor.source_view_id === "string" && anchor.source_view_id
      && (sourceViewId === undefined || anchor.source_view_id === sourceViewId)
      && "anchor_item_id" in anchor && typeof anchor.anchor_item_id === "string" && anchor.anchor_item_id
      && "anchor_mode" in anchor && anchor.anchor_mode === "before"
      && "anchor_kind" in anchor && typeof anchor.anchor_kind === "string"
      && "anchor_preview" in anchor && typeof anchor.anchor_preview === "string") {
      return { error: t('navigation.fork.incompleteTools'), safeAnchor: {
        source_view_id: anchor.source_view_id, anchor_item_id: anchor.anchor_item_id,
        anchor_mode: anchor.anchor_mode, anchor_kind: anchor.anchor_kind, anchor_preview: anchor.anchor_preview,
      } };
    }
  }
  return { error: errorMessage(error), safeAnchor: undefined };
}

/** 管理 fork 来源读取、复制范围选择和提交对话框的状态流。 */
export function useSessionForkDialog({
  apiPort,
  forkSessionContext,
  readSessionSelectionIntent,
  onForkCreated,
  invalidateSessionCatalog,
}: SessionForkDialogInput) {
  const [forkDialog, setForkDialog] = useState<SessionForkDialogState | null>(null);
  const dialogRequestVersion = useRef(0);
  // 命令只在原对话框存续期间持有身份检查，不复制 fork 状态或提交链。
  const command = useRef<{ assertAccess?: () => void; complete: () => void }>();
  useEffect(() => () => {
    dialogRequestVersion.current += 1;
    command.current?.complete();
  }, []);

  const publishFork = async (workspaceId: string, result: SessionForkResult, intent: number, notice?: string) => {
    if (result.creation_kind === "new_session_main") {
      invalidateSessionCatalog(gatewayWorkspaceKey({
        gateway_id: result.target_gateway_id, workspace_id: result.session.workspace_id,
      }));
    }
    await onForkCreated?.(workspaceId, result, intent, notice);
  };

  const forkSession = async (
    workspaceId: string,
    sourceSessionId: string,
    sourceSelection: SessionForkSourceSelection = {},
    invocation?: { assertAccess: () => void },
  ) => {
    if (forkDialog?.submitting) throw new Error(t('navigation.fork.submittingWait'));
    invocation?.assertAccess();
    const { quickDestination, ...selection } = sourceSelection;
    if (quickDestination) {
      const initialIntent = readSessionSelectionIntent();
      const point = await getSessionForkSourcePoint(apiPort, sourceSessionId, { ...selection, quick: true }, workspaceId);
      invocation?.assertAccess();
      if (!point.anchor_item_id || point.resource_mode !== "view_prefix_fork"
        || (sourceSelection.sourceViewId && sourceSelection.sourceViewId !== point.source_view_id)
        || (sourceSelection.itemId && (point.anchor_item_id !== sourceSelection.itemId || point.resource_anchor_mode !== "inclusive"))
        || (sourceSelection.groupItemIds && (!sourceSelection.groupItemIds.includes(point.anchor_item_id)
          || point.resource_anchor_mode !== "inclusive"))) {
        throw new Error(t('navigation.fork.sourceReceiptMismatch'));
      }
      const shouldOpen = readSessionSelectionIntent() === initialIntent;
      const operation = forkSessionContext(workspaceId, sourceSessionId, {
        idempotency_key: crypto.randomUUID(),
        source_uri: point.source_uri, source_view_id: point.source_view_id, source_view_revision: point.source_view_revision,
        anchor_item_id: point.anchor_item_id, mode: point.resource_mode, anchor_mode: point.resource_anchor_mode,
        target_container_uri: point.child_container_uri,
        creation_kind: quickDestination === "child_thread" ? "new_child_thread" : "new_session_main",
        naming_intent: "after_publish",
        branch_context: {},
        resources: point.resources.filter(resource => !resource.required_for_context)
          .map(resource => ({ resource_uri: resource.resource_uri, action: "omit" })),
      });
      const intent = shouldOpen ? readSessionSelectionIntent() : -1;
      const notice = t(
        point.resource_anchor_mode === "before" ? "chat.itemMenu.forkCreatedBefore" : "chat.itemMenu.forkCreatedThrough",
        forkAnchorLabel(point),
      );
      await publishFork(workspaceId, await operation, intent, notice);
      return;
    }
    command.current?.complete();
    const closed = new Promise<void>((complete) => { command.current = { assertAccess: invocation?.assertAccess, complete }; });
    const requestVersion = ++dialogRequestVersion.current;
    setForkDialog({
      sourceWorkspaceId: workspaceId, sourceSessionId,
      sourceThreadId: sourceSelection.threadId, sourceAnchorItemId: sourceSelection.itemId ?? null,
      mode: "view_prefix_fork", anchorMode: "inclusive", targetContainerUri: "",
      idempotencyKey: crypto.randomUUID(), sourcePoint: null, frozenRequest: null,
      loading: true, submitting: false, error: null,
    });
    void getSessionForkSourcePoint(apiPort, sourceSessionId, selection, workspaceId).then((sourcePoint) => {
      if (dialogRequestVersion.current !== requestVersion) return;
      command.current?.assertAccess?.();
      if (sourceSelection.sourceViewId !== undefined && (
        sourcePoint.source_view_id !== sourceSelection.sourceViewId
        || sourceSelection.itemId !== undefined && sourcePoint.anchor_item_id !== sourceSelection.itemId
        || sourceSelection.groupItemIds && (!sourcePoint.anchor_item_id
          || !sourceSelection.groupItemIds.includes(sourcePoint.anchor_item_id))
      )) throw new Error(t('navigation.fork.sourceReceiptMismatch'));
      setForkDialog((currentDialog) => currentDialog ? {
        ...currentDialog, sourcePoint,
        sourceAnchorItemId: sourcePoint.anchor_item_id ?? null,
        targetContainerUri: sourcePoint.child_container_uri, loading: false,
      } : null);
    }).catch((error: unknown) => {
      if (dialogRequestVersion.current !== requestVersion) return;
      setForkDialog((currentDialog) => currentDialog
        ? { ...currentDialog, loading: false, ...forkPreflightFailure(error, selection.sourceViewId) }
        : null);
    });
    await closed;
  };

  const updateForkDialogSelection = async ({ useSafeAnchor, ...selectionChange }: Partial<SessionForkDialogSelection>) => {
    if (!forkDialog || forkDialog.submitting || forkDialog.frozenRequest) return;
    const safeAnchor = useSafeAnchor ? forkDialog.safeAnchor : undefined;
    if (!safeAnchor && (useSafeAnchor || !forkDialog.sourcePoint)) return;
    if (!safeAnchor && selectionChange.mode === undefined && selectionChange.anchorMode === undefined) {
      setForkDialog(current => current && { ...current, ...selectionChange });
      return;
    }
    const frozenSourcePoint = forkDialog.sourcePoint;
    const nextDialog: SessionForkDialogState = {
      ...forkDialog, ...selectionChange, loading: true, error: null, safeAnchor: undefined,
      ...(safeAnchor ? { mode: "view_prefix_fork", anchorMode: safeAnchor.anchor_mode } : {}),
    };
    const sourceViewId = safeAnchor?.source_view_id ?? frozenSourcePoint?.source_view_id;
    const anchorItemId = safeAnchor?.anchor_item_id ?? forkDialog.sourceAnchorItemId;
    const requestVersion = ++dialogRequestVersion.current;
    setForkDialog(nextDialog);
    try {
      command.current?.assertAccess?.();
      const sourcePoint = await getSessionForkSourcePoint(apiPort, forkDialog.sourceSessionId, {
        threadId: forkDialog.sourceThreadId,
        itemId: nextDialog.mode === "view_prefix_fork" ? anchorItemId ?? undefined : undefined,
        sourceViewId,
        sourceViewRevision: frozenSourcePoint?.source_view_revision,
        mode: nextDialog.mode, anchorMode: nextDialog.anchorMode,
      }, forkDialog.sourceWorkspaceId);
      if (dialogRequestVersion.current !== requestVersion) return;
      command.current?.assertAccess?.();
      if ((sourceViewId !== undefined && sourcePoint.source_view_id !== sourceViewId)
        || (frozenSourcePoint && (sourcePoint.source_uri !== frozenSourcePoint.source_uri
        || nextDialog.mode !== "view_prefix_fork" && sourcePoint.source_view_revision !== frozenSourcePoint.source_view_revision))
        || nextDialog.mode === "view_prefix_fork" && (sourcePoint.anchor_item_id ?? null) !== anchorItemId
        || nextDialog.mode === "full_rollout_copy" && sourcePoint.anchor_item_id != null
        || sourcePoint.resource_mode !== nextDialog.mode
        || sourcePoint.resource_anchor_mode !== nextDialog.anchorMode) {
        throw new Error(t('navigation.fork.attachmentReceiptMismatch'));
      }
      setForkDialog(current => current && {
        ...current, sourcePoint, loading: false,
        sourceAnchorItemId: anchorItemId,
        targetContainerUri: current.targetContainerUri || (frozenSourcePoint ? "" : sourcePoint.child_container_uri),
      });
    } catch (error) {
      if (dialogRequestVersion.current !== requestVersion) return;
      setForkDialog(current => current && {
        ...current, loading: false, ...forkPreflightFailure(error, sourceViewId),
      });
    }
  };

  const closeForkDialog = () => {
    if (forkDialog?.submitting) return;
    dialogRequestVersion.current += 1;
    setForkDialog(null);
    command.current?.complete();
    command.current = undefined;
  };

  const submitForkDialog = async (request: SessionForkRequest) => {
    if (!forkDialog?.sourcePoint || forkDialog.submitting || forkDialog.loading
      || (!forkDialog.frozenRequest && (forkDialog.error
        || forkDialog.mode === "view_prefix_fork" && !forkDialog.sourcePoint.anchor_item_id
        || forkDialog.sourcePoint.resource_mode !== forkDialog.mode
        || forkDialog.sourcePoint.resource_anchor_mode !== forkDialog.anchorMode))) return;
    const submittedDialog = forkDialog;
    let frozenRequest = submittedDialog.frozenRequest;
    let publishedTitle = submittedDialog.publishedTitle;
    try {
      command.current?.assertAccess?.();
      frozenRequest ??= submittedDialog.targetAgentError ? { ...request, idempotency_key: crypto.randomUUID() } : request;
      setForkDialog({ ...submittedDialog, frozenRequest, submitting: true, error: null, targetAgentError: undefined });
      const operation = forkSessionContext(submittedDialog.sourceWorkspaceId, submittedDialog.sourceSessionId, frozenRequest);
      const selectionIntent = readSessionSelectionIntent();
      const forkResult = await operation;
      if (publishedTitle === undefined) {
        publishedTitle = forkResult.title;
        await publishFork(submittedDialog.sourceWorkspaceId, forkResult, selectionIntent);
      }
      const unavailable = forkResult.resources.filter(resource =>
        resource.owner_reference && resource.action !== "omit" && resource.availability === "unavailable");
      const pendingTasks = Object.values(forkResult.pending_persistent_tasks ?? {});
      const warning = [
        unavailable.length ? t('navigation.fork.createdResourcesUnavailable', forkResult.thread_id, unavailable.map(resource =>
          `${resource.owner_reference!.resource_id}：${resource.reason ?? t('navigation.fork.ownerUnverified')}`).join(t('navigation.errorSeparator'))) : null,
        pendingTasks.length ? t('navigation.fork.taskCopyFailed', pendingTasks.join(t('navigation.errorSeparator'))) : null,
      ].filter(Boolean).join(t('navigation.errorSeparator'));
      if (warning) {
        setForkDialog({ ...submittedDialog, frozenRequest, publishedTitle, submitting: false, error: warning });
        return;
      }
      setForkDialog(null);
      command.current?.complete();
      command.current = undefined;
    } catch (error) {
      const selectionRejected = error instanceof HttpRequestError && error.status === 409
        && typeof error.detail === "object" && error.detail !== null && "code" in error.detail
        && error.detail.code === "fork_target_agent_unavailable";
      setForkDialog({ ...submittedDialog, frozenRequest: selectionRejected ? null : frozenRequest,
        publishedTitle,
        submitting: false, error: selectionRejected ? null : errorMessage(error),
        targetAgentError: selectionRejected ? errorMessage(error) : undefined });
    }
  };

  return { forkDialog, forkSession, updateForkDialogSelection, closeForkDialog, submitForkDialog };
}
