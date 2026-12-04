import { useEffect, useRef } from "react";
import { RealtimeDisconnectedError } from "../../../../../shared/realtime.js";
import {
  streamThreadTranscript,
  type TranscriptHistoryVersion,
} from "../../api/stream/sessionMessageStream";
import {
  applyMessageStreamEvent,
  createMessageStreamState,
  writeMessageStreamCache,
  type MessageStreamState,
} from "../../state/messageStream/index";
import { isTerminalStatus } from "../../state/messageStream/state";
import { cloneMaps } from "../../state/appStateMaps";
import { completePendingForJob } from "../../state/conversations";
import { hasSessionOwner } from "../../state/session/sessions";
import type { SetAppState } from "../contentViewLoaderTypes";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "../workspace/workspaceObservationLifecycle";
import { errorMessage } from "../../utils/errorMessage";

type TranscriptListener = {
  update: (state: MessageStreamState, jobId: string | undefined) => void;
  position: (position: TranscriptHistoryVersion) => void;
  failure: (message: string) => void;
};

type TranscriptOwner = {
  workspaceId: string | null;
  sessionId: string;
  threadId: string;
  sessionCacheKey: string;
};

// 一个页面对同一目标 Thread 只保留一份实时投影和续点；阅读状态仍属于各个视图。
const observations = new Map<string, {
  add: (listener: TranscriptListener) => () => void;
}>();

function observeTranscript(port: number, owner: TranscriptOwner, listener: TranscriptListener): () => void {
  const key = JSON.stringify([port, owner.workspaceId, owner.sessionId, owner.threadId]);
  const existing = observations.get(key);
  if (existing) return existing.add(listener);

  const controller = new AbortController();
  const listeners = new Set<TranscriptListener>();
  let current: MessageStreamState | null = null;
  let jobId: string | undefined;
  let position: TranscriptHistoryVersion | null = null;
  let failure: string | null = null;

  const publish = (state: MessageStreamState) => {
    current = state;
    for (const subscriber of listeners) subscriber.update(state, jobId);
  };
  const add = (subscriber: TranscriptListener) => {
    listeners.add(subscriber);
    if (current) subscriber.update(current, jobId);
    if (position) subscriber.position(position);
    if (failure) subscriber.failure(failure);
    return () => {
      listeners.delete(subscriber);
      if (listeners.size === 0) {
        controller.abort();
        observations.delete(key);
      }
    };
  };

  observations.set(key, { add });
  queueMicrotask(() => {
    if (controller.signal.aborted) return;
    void streamThreadTranscript(port, owner, {
      signal: controller.signal,
      cursor: () => current && { turnStreamId: current.turnStreamId, afterSeq: current.lastEventSeq },
      onDisconnected: error => {
        if (current && !isTerminalStatus(current.streamStatus)) {
          publish({ ...current, connectionStatus: "disconnected", protocolError: errorMessage(error) });
        }
      },
      onHistoryVersion: next => {
        position = next;
        if (current && !isTerminalStatus(current.streamStatus)) {
          if (next.active_turn_stream_id === current.turnStreamId) {
            publish({ ...current, connectionStatus: "connected", protocolError: null });
          } else {
            publish({ ...current, connectionStatus: "disconnected", protocolError: "原消息流未继续交付，正在核对已提交历史" });
          }
        }
        for (const subscriber of listeners) subscriber.position(next);
      },
      onEvent: event => {
        let source = current;
        if (source?.turnStreamId !== event.turn_stream_id) {
          // 旧流的迟到终态不能结算后继流；只有发布入口或原流快照可以建立新投影。
          if (event.type !== "stream.opened" && event.type !== "stream.snapshot") return;
          if (position && position.active_turn_stream_id !== event.turn_stream_id) return;
          source = createMessageStreamState(owner.sessionId, event.turn_id, event.turn_stream_id,
            owner.sessionCacheKey, owner.threadId);
          jobId = undefined;
        }
        const next = applyMessageStreamEvent(source, event);
        if (next.connectionStatus === "gap") {
          throw new RealtimeDisconnectedError(next.protocolError ?? "Thread 正文存在增量缺口");
        }
        if (next === source) return;
        jobId = event.job_id ?? jobId;
        publish({
          ...next,
          lastEventReceivedAt: (event.type === "tool.started" || event.type === "block.started")
            ? performance.now() : undefined,
        });
      },
    }).catch(error => {
      if (controller.signal.aborted) return;
      failure = errorMessage(error);
      if (current && !isTerminalStatus(current.streamStatus)) {
        publish({ ...current, connectionStatus: "retry_exhausted", protocolError: failure });
      }
      for (const subscriber of listeners) subscriber.failure(failure);
    });
  });
  return add(listener);
}

export function useSessionMessageStream({
  apiPort, sessionId, threadId, workspaceId, sessionCacheKey, setState, reconcileHistory, reloadNonce = 0,
}: {
  apiPort: number | null;
  sessionId: string | null;
  threadId: string | null;
  workspaceId: string | null;
  sessionCacheKey: string | null;
  setState: SetAppState;
  reconcileHistory: (position: TranscriptHistoryVersion) => Promise<void>;
  reloadNonce?: number;
}) {
  const observationState = useWorkspaceObservationState(workspaceId);
  const reconcileHistoryRef = useRef(reconcileHistory);
  reconcileHistoryRef.current = reconcileHistory;
  useEffect(() => {
    if (apiPort === null || !sessionId || !threadId || !sessionCacheKey || observationState.paused) return;
    const controller = new AbortController();
    const unregister = registerWorkspaceObservation(workspaceId, controller);
    const owner = { sessionId, threadId, workspaceId, sessionCacheKey };
    let pendingPosition: TranscriptHistoryVersion | null = null;
    let reconciling = false;

    function displayFailure(message: string) {
      setState(previous => controller.signal.aborted || !hasSessionOwner(previous, owner.sessionId, workspaceId)
        ? previous : { ...previous, status: "Thread 正文未确认：" + message });
    }
    async function reconcile() {
      if (reconciling) return;
      reconciling = true;
      try {
        while (pendingPosition && !controller.signal.aborted) {
          const position = pendingPosition;
          pendingPosition = null;
          try {
            await reconcileHistoryRef.current(position);
          } catch (error) {
            displayFailure(errorMessage(error));
          }
        }
      } finally {
        reconciling = false;
      }
    }

    const release = observeTranscript(apiPort, owner, {
      failure: displayFailure,
      position: position => {
        pendingPosition = position;
        void reconcile();
      },
      update: (stream, jobId) => {
        if (controller.signal.aborted) return;
        const terminal = isTerminalStatus(stream.streamStatus);
        setState(previous => {
          if (controller.signal.aborted || !hasSessionOwner(previous, sessionId, workspaceId)) return previous;
          const key = `${sessionCacheKey}::${threadId}::${stream.turnStreamId}`;
          const streams = previous.messageStreamsByTurnStream ?? new Map<string, MessageStreamState>();
          if (streams.get(key) === stream) return previous;
          const messageStreamsByTurnStream = writeMessageStreamCache(streams, key, stream);
          const alreadySettled = isTerminalStatus(streams.get(key)?.streamStatus ?? "open");
          if (!jobId || !terminal || alreadySettled) return { ...previous, messageStreamsByTurnStream };
          const next = cloneMaps(previous);
          next.messageStreamsByTurnStream = messageStreamsByTurnStream;
          completePendingForJob(next.pendingConversations, sessionId, jobId,
            stream.streamStatus === "completed" ? "completed" : stream.streamStatus === "interrupted" ? "cancelled" : "failed",
            sessionCacheKey, threadId);
          if (next.activeJobIdsBySession.get(sessionCacheKey) === jobId) {
            next.activeJobIdsBySession.delete(sessionCacheKey);
          }
          const displayedThread = previous.turnTimelinesBySession.get(sessionCacheKey)?.threadId
            ?? previous.currentSession?.thread_id;
          const displayedWorkspace = previous.currentSessionWorkspaceId ?? previous.activeGatewayWorkspaceId;
          const activeJob = previous.activeJobIdsBySession.get(sessionCacheKey);
          if (previous.currentSession?.session_id === sessionId && displayedThread === threadId
            && displayedWorkspace === workspaceId && (!activeJob || activeJob === jobId)) {
            if (stream.streamStatus === "failed" && stream.failure) next.status = "任务失败: " + stream.failure.message;
            if (stream.streamStatus === "interrupted") next.status = "任务已取消";
          }
          return next;
        });
      },
    });
    controller.signal.addEventListener("abort", release, { once: true });
    return () => {
      unregister();
      controller.abort();
    };
  }, [apiPort, sessionId, threadId, sessionCacheKey, workspaceId, observationState, setState, reloadNonce]);
}
