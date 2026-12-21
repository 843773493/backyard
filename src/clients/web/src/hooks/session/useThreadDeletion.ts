import { useMemo, useSyncExternalStore } from "react";
import { HttpRequestError } from "../../api/http";
import { deleteThread, observeThreadSelection, readThreadDeletion } from "../../api/session/sessions";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import type { ThreadDeleteRequest, ThreadDeleteResultDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import { errorMessage } from "../../utils/errorMessage";
import { observeSessionCatalogChanges } from "../sessionEventStream/sessionCatalogObservation";

type DeleteTarget = { threadId: string; title: string; request: ThreadDeleteRequest };
type ParentReceiptListener = (receipt: ThreadDeleteResultDTO) => void;
type Deletion = DeleteTarget & {
  submitting: boolean;
  unknown?: boolean;
  receipt?: ThreadDeleteResultDTO;
  error?: string;
};

function awaitingReceipt(deletion: Deletion): boolean {
  const receipt = deletion.receipt;
  return !!deletion.unknown || receipt?.state === "deleting"
    || (receipt?.state === "parent_deletion" && receipt.parent_settlement === "pending");
}

/** 对账归工作台实例，分屏和重开的 Thread 编辑器消费同一份操作状态。 */
class ThreadDeletion {
  private current?: Deletion;
  private observer?: AbortController;
  private inFlight?: Promise<void>;
  private onParentReceipt?: ParentReceiptListener;
  private listeners = new Set<() => void>();

  constructor(private readonly workspace: string, private readonly session: string) {}

  getSnapshot = () => this.current;

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private publish(current: Deletion | undefined) {
    this.current = current;
    for (const listener of this.listeners) listener();
  }

  private accept(receipt: ThreadDeleteResultDTO) {
    const current = this.current;
    if (!current || receipt.thread_id !== current.threadId || receipt.operation_id !== current.request.operation_id) return;
    const previous = current.receipt;
    if (previous?.state === "parent_deletion") {
      if (receipt.state !== "parent_deletion" || receipt.parent_operation_id !== previous.parent_operation_id
        || (receipt.parent_receipt_revision ?? 0) <= (previous.parent_receipt_revision ?? 0)) return;
    } else if (previous && receipt.state !== "parent_deletion" && previous.receipt_revision >= receipt.receipt_revision) {
      return;
    }
    const next = { ...current, receipt, unknown: false, error: undefined };
    this.publish(next);
    const onParentReceipt = this.onParentReceipt;
    if (!awaitingReceipt(next)) {
      this.observer?.abort();
      this.observer = undefined;
      this.onParentReceipt = undefined;
    }
    if (receipt.state === "parent_deletion") onParentReceipt?.(receipt);
  }

  private reconcile(target: DeleteTarget, signal: AbortSignal) {
    if (signal.aborted || this.inFlight) return this.inFlight;
    const read = readThreadDeletion(0, this.workspace, this.session, target.threadId, target.request.operation_id, signal)
      .then(receipt => {
        if (!signal.aborted && receipt) {
          this.accept(receipt);
          const current = this.current;
          if (current?.request === target.request && current.error) this.publish({ ...current, error: undefined });
        }
      })
      .catch(error => {
        const current = this.current;
        if (!signal.aborted && current?.request === target.request) this.publish({ ...current, error: errorMessage(error) });
      })
      .finally(() => { if (this.inFlight === read) this.inFlight = undefined; });
    this.inFlight = read;
    return read;
  }

  private watch(target: DeleteTarget) {
    if (this.observer) return;
    const observer = this.observer = new AbortController();
    const child = new AbortController();
    let initial = true;
    let catalogRevision: number | undefined;
    const reportFailure = (error: unknown) => {
      const current = this.current;
      if (!observer.signal.aborted && current?.request === target.request) this.publish({ ...current, error: errorMessage(error) });
    };
    void observeSessionCatalogChanges(0, workspaceRequestTargetFromKey(this.workspace), {
      signal: observer.signal,
      onSnapshot: async snapshot => {
        const changed = catalogRevision === undefined || snapshot.catalog_revision > catalogRevision;
        catalogRevision = snapshot.catalog_revision;
        if (changed || this.current?.receipt?.state === "parent_deletion") {
          // 旧读取可能已经取样，再按本次目录通知读同一回执。
          await this.inFlight;
          await this.reconcile(target, observer.signal);
        }
        if (this.current?.receipt?.state === "parent_deletion") child.abort();
      },
      onError: reportFailure,
    });
    if (this.current?.receipt?.state === "parent_deletion") return;
    void observeThreadSelection(0, this.workspace, this.session, target.threadId,
      AbortSignal.any([observer.signal, child.signal]), frame => {
      const receipt = frame.thread_delete_operation;
      if (receipt?.operation_id === target.request.operation_id
        && (frame.thread_catalog_revision ?? 0) >= (receipt.committed_revision ?? Infinity)) {
        this.accept(receipt);
      } else if (initial) {
        void this.reconcile(target, observer.signal);
      }
      initial = false;
    }, () => { initial = true; }).catch(async error => {
      if (child.signal.aborted || observer.signal.aborted) return;
      await this.reconcile(target, observer.signal);
      if (this.current?.receipt?.state !== "parent_deletion") reportFailure(error);
    });
  }

  submit = async (target: DeleteTarget, onParentReceipt?: ParentReceiptListener) => {
    const current = this.current;
    if (current?.submitting || current?.unknown || (current && awaitingReceipt(current) && current.request !== target.request)) return;
    this.observer?.abort();
    this.observer = undefined;
    this.inFlight = undefined;
    if (current?.request !== target.request) this.onParentReceipt = onParentReceipt;
    this.publish({ ...target, submitting: true, receipt: current?.request === target.request ? current.receipt : undefined });
    try {
      this.accept(await deleteThread(0, this.workspace, this.session, target.threadId, target.request));
    } catch (cause) {
      const active = this.current!;
      const unknown = !active.receipt && !(cause instanceof HttpRequestError && cause.status < 500);
      this.publish({ ...active, unknown, error: errorMessage(cause) });
    } finally {
      const active = this.current!;
      this.publish({ ...active, submitting: false });
      if (awaitingReceipt(active)) this.watch(active);
      else this.onParentReceipt = undefined;
    }
  };

  retry = () => {
    const current = this.current;
    if (!current || current.submitting) return;
    if (current.receipt?.state === "deleting" && current.receipt.error_detail) {
      void this.submit(current);
    } else if (awaitingReceipt(current)) {
      if (current.error) {
        this.observer?.abort();
        this.observer = undefined;
        this.inFlight = undefined;
      }
      this.watch(current);
      if (this.observer) void this.reconcile(current, this.observer.signal);
    }
  };

  dismissPreview = (operationId: string) => {
    const current = this.current;
    if (current?.receipt?.state === "confirmation_required" && current.request.operation_id === operationId) {
      this.publish(undefined);
    }
  };
}

const sessionDeletions = new Map<string, ThreadDeletion>();

export function useThreadDeletion(workspace: string, session: string) {
  const owner = useMemo(() => {
    const key = JSON.stringify([workspace, session]);
    const known = sessionDeletions.get(key);
    if (known) return known;
    const deletion = new ThreadDeletion(workspace, session);
    sessionDeletions.set(key, deletion);
    return deletion;
  }, [workspace, session]);
  return {
    deletion: useSyncExternalStore(owner.subscribe, owner.getSnapshot),
    submit: owner.submit, retry: owner.retry, dismissPreview: owner.dismissPreview,
  };
}
