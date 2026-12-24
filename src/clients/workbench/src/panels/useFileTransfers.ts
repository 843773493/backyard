import { useEffect, useRef, useState } from 'react';
import { getWorkspaceFileTransferDetails, observeWorkspaceFileTransfers, type FileTransferView } from '../../../web/src/api/workspaceFileTransfers.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { RealtimeConnectionExhaustedError } from '../../../web/src/api/stream/realtime.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';

export interface ObservedTransfer extends FileTransferView {
  workspace: string;
  workspaceName: string;
}

export function useFileTransfers(visible: boolean, owners: { value: string; label: string }[]) {
  const [attempt, setAttempt] = useState(0);
  const [detailError, setDetailError] = useState<string>();
  const [detailAttempt, setDetailAttempt] = useState(0);
  const [tracked, setTracked] = useState<ObservedTransfer | null>(null);
  const [receipts, setReceipts] = useState<Record<string, ObservedTransfer[]>>({});
  const [snapshots, setSnapshots] = useState<Record<string, number>>({});
  const lastDetailSnapshot = useRef<{ key: string; snapshot: number | undefined }>();
  const [problems, setProblems] = useState<Record<string, string>>({});
  const targets = JSON.stringify(owners);

  useEffect(() => {
    const observed = new Set((JSON.parse(targets) as typeof owners).map(owner => owner.value));
    setReceipts(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => observed.has(key))));
    setProblems(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => observed.has(key))));
    setSnapshots(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => observed.has(key))));
  }, [targets]);
  useEffect(() => {
    if (!visible) return;
    const observed = JSON.parse(targets) as typeof owners;
    setTracked(previous => observed.some(owner => owner.value === previous?.workspace) ? previous : null);
    const releases = observed.map(({ value: workspace, label: workspaceName }) => {
      const advanceTracked = (items: readonly FileTransferView[]) => setTracked(previous => {
        if (previous?.workspace !== workspace) return previous;
        const current = items.find(item => item.receipt.operation_id === previous.receipt.operation_id);
        return current && current.receipt.receipt_revision > previous.receipt.receipt_revision
          ? { ...current, workspace, workspaceName } : previous;
      });
      return observeWorkspaceFileTransfers(0, workspace, {
        update: (items, snapshot) => {
          setReceipts(previous => ({ ...previous, [workspace]: items.map(item => ({ ...item, workspace, workspaceName })) }));
          advanceTracked(items);
          if (snapshot) setSnapshots(previous => ({ ...previous, [workspace]: (previous[workspace] ?? 0) + 1 }));
          setProblems(previous => previous[workspace] ? { ...previous, [workspace]: '' } : previous);
        },
        outsidePage: item => advanceTracked([item]),
        disconnected: error => setProblems(previous => ({ ...previous, [workspace]: errorMessage(error) })),
        error: error => {
          setProblems(previous => ({ ...previous, [workspace]: errorMessage(error) }));
          if (error instanceof RealtimeConnectionExhaustedError) return;
          setTracked(previous => previous?.workspace === workspace ? null : previous);
          setReceipts(previous => ({ ...previous, [workspace]: [] }));
        },
      });
    });
    return () => releases.forEach(release => release());
  }, [visible, targets, attempt]);

  const trackedWorkspace = tracked?.workspace;
  const trackedId = tracked?.receipt.operation_id;
  const page = trackedWorkspace ? receipts[trackedWorkspace] : undefined;
  const onPage = page?.find(item => item.receipt.operation_id === trackedId);
  const readDetails = tracked?.summary != null;
  const trackedVersion = tracked?.receipt.receipt_revision;
  const trackedSnapshot = trackedWorkspace ? snapshots[trackedWorkspace] : undefined;
  const trackedOnPage = onPage != null;
  const pageReady = page !== undefined;
  const stale = !!trackedWorkspace && !!problems[trackedWorkspace];
  useEffect(() => setDetailError(undefined), [trackedWorkspace, trackedId]);
  useEffect(() => {
    if (!visible || stale || !trackedWorkspace || !trackedId || !pageReady || !readDetails && trackedOnPage) return;
    const key = `${trackedWorkspace}/${trackedId}`;
    if (!readDetails && lastDetailSnapshot.current?.key === key && lastDetailSnapshot.current.snapshot === trackedSnapshot) return;
    const controller = new AbortController();
    void getWorkspaceFileTransferDetails(0, trackedWorkspace, trackedId, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setDetailError(undefined);
      lastDetailSnapshot.current = { key, snapshot: trackedSnapshot };
      setTracked(previous => previous?.workspace === trackedWorkspace && previous.receipt.operation_id === trackedId
        && result.receipt.receipt_revision >= previous.receipt.receipt_revision
        ? { ...result, workspace: trackedWorkspace, workspaceName: previous.workspaceName } : previous);
    }).catch(error => {
      if (controller.signal.aborted) return;
      if (error instanceof HttpRequestError && [401, 403].includes(error.status)) {
        setTracked(previous => previous?.workspace === trackedWorkspace && previous.receipt.operation_id === trackedId ? null : previous);
        setReceipts(previous => ({ ...previous, [trackedWorkspace]: [] }));
        setProblems(previous => ({ ...previous, [trackedWorkspace]: errorMessage(error) }));
      } else setDetailError(errorMessage(error));
    });
    return () => controller.abort();
  }, [visible, trackedWorkspace, trackedId, trackedSnapshot, readDetails, readDetails ? trackedVersion : null, trackedOnPage, pageReady, stale, detailAttempt]);
  return { tracked, setTracked, receipts, problems, pageReady, onPage, detailError,
    retryDetails: () => setDetailAttempt(value => value + 1), retryObservation: () => setAttempt(value => value + 1) };
}
