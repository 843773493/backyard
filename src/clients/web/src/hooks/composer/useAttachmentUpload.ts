import { useContext, useEffect, useMemo, useReducer, useRef } from "react";
import type { Dispatch, SetStateAction } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { HttpRequestError } from "../../api/http";
import { discardSessionAttachment } from "../../api/session/sessionMessages";
import {
  controlWorkspaceUpload, getAttachmentTransfer, isAttachmentTransfer, newFileOperationId, observeWorkspaceFileTransfers, sendAttachmentTransfer,
  type AttachmentTransferReceipt, type FileTransferView,
} from "../../api/workspaceFileTransfers";
import { ComposerDiagnosticsContext } from "../../components/composer/ComposerDiagnosticsContext";
import { errorMessage } from "../../utils/errorMessage";
import { fileToSelectedAttachment, type SelectedAttachment } from "../../utils/media/mediaAttachments";

export function useAttachmentUpload({
  apiPort, sessionId, threadId, workspaceId, attachments, setAttachments, setError, retainedIds, requireWrite,
}: {
  apiPort: number;
  sessionId?: string | null;
  threadId?: string | null;
  workspaceId?: string | null;
  attachments: SelectedAttachment[];
  setAttachments: Dispatch<SetStateAction<SelectedAttachment[]>>;
  setError: (error: string) => void;
  retainedIds?: ReadonlySet<string>;
  requireWrite?: () => void;
}) {
  const reportDiagnostic = useContext(ComposerDiagnosticsContext);
  const scope = useMemo(() => ({
    active: false,
    preparing: new Set<symbol>(),
    pending: new Map<string, { controller: AbortController; done: Promise<void> }>(),
    removed: new Set<string>(),
    progress: new Map<string, number>(),
    observed: new Map<string, number>(),
  }), [apiPort, sessionId, threadId, workspaceId]);
  const [, renderProgress] = useReducer((version: number) => version + 1, 0);
  const currentAttachments = useRef(attachments);
  currentAttachments.current = attachments;
  const observing = attachments.some(attachment => attachment.transfer !== undefined);

  useEffect(() => {
    scope.active = true;
    return () => {
      scope.active = false;
      scope.preparing.clear();
      scope.progress.clear();
      for (const { controller } of scope.pending.values()) controller.abort();
    };
  }, [scope]);

  function setUploadState(fileId: string, uploadState: SelectedAttachment["uploadState"]) {
    setAttachments(current => current.map(item => item.file_id === fileId && item.uploadState !== uploadState
      ? { ...item, uploadState } : item));
  }

  function applyReceipt(attachment: SelectedAttachment, receipt: AttachmentTransferReceipt) {
    if (!scope.active || scope.removed.has(attachment.file_id)) return;
    const previous = scope.observed.get(attachment.file_id);
    if (previous !== undefined && previous > receipt.receipt_revision) return;
    scope.observed.set(attachment.file_id, receipt.receipt_revision);
    if (receipt.state === "committed" && receipt.result) {
      scope.progress.delete(attachment.file_id);
      const result = receipt.result;
      setAttachments(current => current.map(item => item.file_id === attachment.file_id
        ? { ...result, mediaKind: item.mediaKind, previewUrl: item.previewUrl, previewBlob: item.previewBlob } : item));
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
    if (!observing || !workspaceId) return;
    const controller = new AbortController();
    const checked = new Set<string>();
    return (() => {
      const update = (items: readonly FileTransferView[], snapshot: boolean, changedId?: string) => {
        if (snapshot) checked.clear();
        for (const attachment of currentAttachments.current) {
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
  }, [apiPort, workspaceId, scope, observing]);

  function upload(attachment: SelectedAttachment, source: Blob | string, resume: boolean) {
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
        const file = new File([blob], attachment.name ?? "attachment",
          { type: attachment.content_type ?? "application/octet-stream" });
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

  async function addFiles(files: File[]) {
    if (!scope.active || files.length === 0 || !checkWrite()) return;
    const batch = Symbol();
    scope.preparing.add(batch);
    const results = await Promise.allSettled(files.map(async (file, index) => {
      if (file.size > 30 * 1024 * 1024) throw new Error(t("composer.attachments.tooLarge"));
      const attachment = {
        ...fileToSelectedAttachment(file, attachments.length + index),
        file_id: newFileOperationId(), uploadState: "uploading" as const, transfer: { resultKey: newFileOperationId(), source: file },
      };
      return { file, attachment };
    }));
    if (!scope.preparing.delete(batch) || !scope.active) return;
    const added = results.flatMap(result => result.status === "fulfilled" ? [result.value] : []);
    setError(results.flatMap(result => result.status === "rejected" ? [errorMessage(result.reason)] : []).join("；"));
    if (added.length === 0 || !checkWrite()) return;
    setAttachments(current => [...current, ...added.map(({ attachment }) => attachment)]);
    for (const { attachment, file } of added) upload(attachment, file, false);
  }

  function remove(fileId: string) {
    const attachment = attachments.find(item => item.file_id === fileId);
    const pending = scope.pending.get(fileId);
    scope.removed.add(fileId);
    pending?.controller.abort();
    scope.progress.delete(fileId);
    scope.observed.delete(fileId);
    if (attachment && !retainedIds?.has(fileId) && sessionId && workspaceId && threadId) {
      const release = async () => {
        const transfer = attachment.transfer;
        let reference = attachment.directory_uri ? fileId : null;
        if (transfer) {
          await pending?.done;
          try {
            const receipt = await controlWorkspaceUpload(apiPort, workspaceId, fileId, "cancel");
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
    setAttachments(current => current.filter(item => item.file_id !== fileId));
    setError("");
  }

  return {
    progress: scope.progress as ReadonlyMap<string, number>,
    addFiles,
    remove,
    clear: () => {
      scope.preparing.clear();
      for (const attachment of attachments) remove(attachment.file_id);
    },
    retry: (fileId: string) => {
      const attachment = attachments.find(item => item.file_id === fileId);
      const source = attachment?.transfer?.source ?? attachment?.data_url;
      if (!scope.active || !attachment || !source || !checkWrite()) return;
      if (attachment.transfer && attachment.uploadState === "paused") {
        upload(attachment, source, true);
      } else {
        const next = { ...attachment, file_id: newFileOperationId(),
          transfer: { resultKey: newFileOperationId(), source: attachment.transfer?.source } };
        remove(fileId);
        setAttachments(current => [...current, next]);
        upload(next, source, false);
      }
    },
    isPreparing: () => scope.preparing.size > 0,
    blocksSubmit: () => scope.preparing.size > 0 || attachments.some(attachment => attachment.uploadState),
  };
}
