import { useEffect, useMemo, useReducer, useRef } from "react";
import type { Dispatch, SetStateAction } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { HttpRequestError } from "../../api/http";
import { discardSessionAttachment } from "../../api/session/sessionMessages";
import {
  controlFileTransfer, getAttachmentTransfer, isAttachmentTransfer, newFileOperationId, observeWorkspaceFileTransfers, sendAttachmentTransfer,
  type AttachmentTransferReceipt, type FileTransferView,
} from "../../api/workspaceFileTransfers";
import { errorMessage } from "../../utils/errorMessage";
import { describeAttachmentFile } from "../../utils/media/mediaAttachments";
import type { ComposerAttachment } from "../../state/composerDrafts/attachments";

export function useAttachmentUpload({
  apiPort, sessionId, threadId, workspaceId, attachments, setAttachments, inputId, setError, reportDiagnostic, requireWrite,
  waitingAttachments, updateWaitingAttachments,
}: {
  apiPort: number;
  sessionId?: string | null;
  threadId?: string | null;
  workspaceId?: string | null;
  attachments: ComposerAttachment[];
  inputId?: string;
  setAttachments: Dispatch<SetStateAction<ComposerAttachment[]>>;
  waitingAttachments?: ComposerAttachment[];
  updateWaitingAttachments?: (fileId: string, update: (item: ComposerAttachment) => ComposerAttachment) => void;
  setError: (error: string) => void;
  reportDiagnostic: (error: string) => void;
  requireWrite?: () => void;
}) {
  const scope = useMemo(() => ({
    active: false,
    pending: new Map<string, { controller: AbortController; done: Promise<void> }>(),
    removed: new Set<string>(),
    progress: new Map<string, number>(),
    observed: new Map<string, number>(),
  }), [apiPort, sessionId, threadId, workspaceId]);
  const [, renderProgress] = useReducer((version: number) => version + 1, 0);
  const current = useRef({ attachments, waitingAttachments, setAttachments, updateWaitingAttachments });
  current.current = { attachments, waitingAttachments, setAttachments, updateWaitingAttachments };
  const transfers = [...attachments, ...waitingAttachments ?? []].filter(item => item.transfer);
  const observedFileIds = JSON.stringify(transfers.map(item => item.file_id).sort());

  useEffect(() => {
    scope.active = true;
    return () => {
      scope.active = false;
      scope.progress.clear();
      for (const { controller } of scope.pending.values()) controller.abort();
    };
  }, [scope]);

  function setUploadState(fileId: string, uploadState: ComposerAttachment["uploadState"]) {
    updateFile(fileId, item => item.uploadState === uploadState ? item : { ...item, uploadState });
  }

  function updateFile(fileId: string, update: (item: ComposerAttachment) => ComposerAttachment) {
    const editor = current.current;
    if (editor.attachments.some(item => item.file_id === fileId)) {
      editor.setAttachments(items => items.map(item => item.file_id === fileId ? update(item) : item));
    }
    if (editor.waitingAttachments?.some(item => item.file_id === fileId)) editor.updateWaitingAttachments?.(fileId, update);
  }

  function applyReceipt(attachment: ComposerAttachment, receipt: AttachmentTransferReceipt) {
    if (!scope.active || scope.removed.has(attachment.file_id)) return;
    const previous = scope.observed.get(attachment.file_id);
    if (previous !== undefined && previous > receipt.receipt_revision) return;
    scope.observed.set(attachment.file_id, receipt.receipt_revision);
    if (receipt.state === "committed" && receipt.result) {
      scope.progress.delete(attachment.file_id);
      const result = receipt.result;
      updateFile(attachment.file_id, item => ({ ...result, slotId: item.slotId, mediaKind: item.mediaKind }));
    } else {
      const state = {
        receiving: "uploading", processing: "processing", paused: "paused",
        cancelled: "failed", rejected: "failed", committed: "processing",
      } as const;
      setUploadState(attachment.file_id, state[receipt.state]);
      if (receipt.error_detail && receipt.state !== "paused") setError(receipt.error_detail);
    }
  }

  useEffect(() => {
    if (observedFileIds === "[]" || !workspaceId) return;
    const controller = new AbortController();
    const checked = new Set<string>();
    return (() => {
      const update = (items: readonly FileTransferView[], snapshot: boolean, changedId?: string) => {
        if (snapshot) checked.clear();
        const editor = current.current;
        for (const attachment of [...editor.attachments, ...editor.waitingAttachments ?? []]) {
          const transfer = attachment.transfer;
          if (!transfer || scope.removed.has(attachment.file_id) || changedId && changedId !== attachment.file_id) continue;
          const view = items.find(item => item.receipt.operation_id === attachment.file_id);
          const receipt = view?.receipt;
          if (receipt && isAttachmentTransfer(receipt) && view) {
            const file = view.files[0];
            const size = view.summary?.total ?? file?.size ?? 0;
            const confirmed = view.summary?.confirmed ?? file?.confirmed ?? 0;
            const percent = size > 0 ? Math.floor(100 * confirmed / size) : 0;
            if (scope.progress.get(attachment.file_id) !== percent) {
              scope.progress.set(attachment.file_id, percent);
              renderProgress();
            }
            if (receipt.state !== "committed") {
              applyReceipt(attachment, receipt);
              continue;
            }
          }
          // 草稿引用只为当前卡片读取，在快照补读或交付时各读取一次。
          if (scope.pending.has(attachment.file_id) || !view && !snapshot) continue;
          const revision = `${attachment.file_id}/${receipt?.receipt_revision ?? "snapshot"}`;
          if (checked.has(revision)) continue;
          checked.add(revision);
          void getAttachmentTransfer(apiPort, workspaceId, attachment.file_id, transfer.resultKey, controller.signal)
            .then(result => {
              if (!controller.signal.aborted) applyReceipt(attachment, result);
            })
            .catch(error => {
              if (controller.signal.aborted || scope.removed.has(attachment.file_id)) return;
              setUploadState(attachment.file_id, "failed");
              if (!(error instanceof HttpRequestError && error.status === 404)) setError(errorMessage(error));
            });
        }
      };
      const release = observeWorkspaceFileTransfers(apiPort, workspaceId, {
        update, outsidePage: item => update([item], false, item.receipt.operation_id), error: error => {
        controller.abort();
        scope.progress.clear();
        renderProgress();
        setError(errorMessage(error));
      } });
      return () => { controller.abort(); release(); };
    })();
  }, [apiPort, workspaceId, scope, observedFileIds, inputId]);

  function upload(attachment: ComposerAttachment, source: Blob | string, resume: boolean) {
    const transfer = attachment.transfer;
    if (!transfer || !scope.active || scope.pending.has(attachment.file_id)) return;
    if (!workspaceId || !sessionId || !threadId) {
      setError(t("composer.attachments.missingOwner"));
      setUploadState(attachment.file_id, "failed");
      return;
    }
    const controller = new AbortController();
    setUploadState(attachment.file_id, "uploading");
    const done = (async () => {
      let attempted = false;
      try {
        const blob = typeof source === "string"
          ? await (await fetch(source, { signal: controller.signal })).blob()
          : source;
        const type = attachment.content_type ?? "application/octet-stream";
        const name = attachment.name ?? "attachment";
        const file = blob instanceof File && blob.name === name && blob.type === type ? blob : new File([blob], name, { type });
        const receipt = await sendAttachmentTransfer(apiPort, workspaceId, attachment.file_id, file,
          resume ? undefined : { sessionId, threadId, resultKey: transfer.resultKey }, controller.signal, () => {
            controller.signal.throwIfAborted();
            requireWrite?.();
            attempted = true;
          });
        const result = receipt.state === "committed" && !controller.signal.aborted
          ? await getAttachmentTransfer(apiPort, workspaceId, attachment.file_id, transfer.resultKey, controller.signal)
          : receipt;
        applyReceipt(attachment, result);
      } catch (error) {
        if (!controller.signal.aborted && scope.active && !scope.removed.has(attachment.file_id)) {
          if (attempted && scope.observed.has(attachment.file_id)) {
            try {
              const receipt = await getAttachmentTransfer(apiPort, workspaceId, attachment.file_id, transfer.resultKey, controller.signal);
              applyReceipt(attachment, receipt);
              if (receipt.state !== "receiving") return;
            } catch (readError) {
              if (!controller.signal.aborted) reportDiagnostic(errorMessage(readError));
            }
          }
          setUploadState(attachment.file_id, "failed");
          setError(t("composer.attachments.uploadFailed", errorMessage(error)));
        }
      } finally {
        scope.pending.delete(attachment.file_id);
      }
    })();
    scope.pending.set(attachment.file_id, { controller, done });
  }

  function checkWrite() {
    try { requireWrite?.(); return true; }
    catch (error) { setError(errorMessage(error)); return false; }
  }

  function addFiles(files: File[]) {
    if (!scope.active || files.length === 0 || !checkWrite()) return;
    const accepted = files.filter(file => file.size <= 30 * 1024 * 1024);
    setError(accepted.length === files.length ? "" : t("composer.attachments.tooLarge"));
    if (accepted.length === 0) return;
    const added = accepted.map((file, index): ComposerAttachment => {
      const operationId = newFileOperationId();
      return { ...describeAttachmentFile(file, attachments.length + index), slotId: operationId,
        file_id: operationId, uploadState: "uploading", transfer: { resultKey: newFileOperationId(), source: file } };
    });
    setAttachments(current => [...current, ...added]);
    added.forEach((attachment, index) => upload(attachment, accepted[index], false));
  }

  function releaseAttachment(attachment: ComposerAttachment) {
    if (attachment.fromMessage) return;
    const fileId = attachment.file_id;
    const pending = scope.pending.get(fileId);
    scope.removed.add(fileId);
    pending?.controller.abort();
    scope.progress.delete(fileId);
    scope.observed.delete(fileId);
    if (sessionId && workspaceId && threadId) {
      const release = async () => {
        const transfer = attachment.transfer;
        let reference = attachment.directory_uri ? fileId : null;
        if (transfer) {
          await pending?.done;
          try {
            const receipt = await controlFileTransfer(apiPort, workspaceId, fileId, "cancel");
            if (isAttachmentTransfer(receipt) && receipt.state === "committed") {
              reference = (await getAttachmentTransfer(apiPort, workspaceId, fileId, transfer.resultKey)).result?.file_id ?? null;
            }
          } catch (error) {
            if (!(error instanceof HttpRequestError && error.status === 404)) throw error;
          }
        }
        if (reference) await discardSessionAttachment(apiPort, sessionId, threadId, workspaceId, reference);
      };
      void release().catch(error => {
        const message = t("composer.attachments.removeFailed", errorMessage(error));
        if (scope.active) setError(message);
        else reportDiagnostic(message);
      });
    }
  }

  function remove(slotId: string) {
    const attachment = attachments.find(item => item.slotId === slotId);
    if (!attachment) return;
    releaseAttachment(attachment);
    setAttachments(current => current.filter(item => item.slotId !== slotId));
    setError("");
  }

  return {
    progress: scope.progress as ReadonlyMap<string, number>,
    addFiles,
    remove,
    clear: () => {
      attachments.forEach(releaseAttachment);
      setAttachments([]);
      setError("");
    },
    releaseAttachment,
    retry: (slotId: string) => {
      const attachment = [...attachments, ...waitingAttachments ?? []].find(item => item.slotId === slotId);
      const source = attachment?.transfer?.source ?? attachment?.data_url;
      if (!scope.active || !attachment || !source || !checkWrite()) return;
      if (attachment.transfer && attachment.uploadState === "paused") {
        upload(attachment, source, true);
      } else {
        const next: ComposerAttachment = { ...attachment, file_id: newFileOperationId(), uploadState: "uploading",
          transfer: { resultKey: newFileOperationId(), source: attachment.transfer?.source } };
        releaseAttachment(attachment);
        setError("");
        updateFile(attachment.file_id, () => next);
        upload(next, source, false);
      }
    },
    blocksSubmit: () => attachments.some(attachment => attachment.uploadState),
  };
}
