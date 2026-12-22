import { useEffect, useRef, useState } from "react";
import { RealtimeDisconnectedError } from "../../../../../shared/realtime.js";
import {
  streamThreadTranscript,
  type TranscriptHistoryVersion,
} from "../../api/stream/sessionMessageStream";
import {
  applyMessageStreamEvent,
  createMessageStreamState,
  hasNewMessageStreamOutput,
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
  update?: (state: MessageStreamState, jobId: string | undefined) => void;
  position?: (position: TranscriptHistoryVersion) => void;
  failure?: (message: string) => void;
  newOutput?: () => void;
  settled?: () => void;
  prediction?: (eventId?: string) => void;
};

type TranscriptOwner = {
  workspaceRequestKey: string | null;
  sessionId: string;
  threadId: string;
};

// 一个页面对同一目标 Thread 只保留一份实时投影和续点；阅读状态仍属于各个视图。
const observations = new Map<string, {
  add: (listener: TranscriptListener) => () => void;
  restart: () => void;
}>();

export function observeTranscript(
  port: number, owner: TranscriptOwner, listener: TranscriptListener, reload = false,
): () => void {
  const key = JSON.stringify([port, owner.workspaceRequestKey, owner.sessionId, owner.threadId]);
  const existing = observations.get(key);
  if (existing) {
    if (reload) existing.restart();
    return existing.add(listener);
  }

  let connection: AbortController | undefined;
  const listeners = new Set<TranscriptListener>();
  let current: MessageStreamState | null = null;
  let jobId: string | undefined;
  let position: TranscriptHistoryVersion | null = null;
  let failure: string | null = null;
  let settledJobId: string | undefined;

  const publish = (state: MessageStreamState) => {
    current = state;
    for (const subscriber of listeners) subscriber.update?.(state, jobId);
  };
  const add = (subscriber: TranscriptListener) => {
    listeners.add(subscriber);
    if (current) subscriber.update?.(current, jobId);
    if (position) subscriber.position?.(position);
    if (failure) subscriber.failure?.(failure);
    return () => {
      listeners.delete(subscriber);
      if (listeners.size === 0) {
        connection?.abort();
        observations.delete(key);
      }
    };
  };

  const restart = () => {
    connection?.abort();
    const controller = connection = new AbortController();
    current = null;
    jobId = undefined;
    position = failure = null;
    for (const subscriber of listeners) subscriber.prediction?.();
    queueMicrotask(() => start(controller));
  };

  function start(controller: AbortController) {
    if (controller.signal.aborted) return;
    void streamThreadTranscript(port, owner, {
      signal: controller.signal,
      cursor: () => current && (!position || position.active_turn_stream_id === current.turnStreamId)
        ? { turnStreamId: current.turnStreamId, afterSeq: current.lastEventSeq }
        : null,
      onDisconnected: error => {
        for (const subscriber of listeners) subscriber.prediction?.();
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
        for (const subscriber of listeners) {
          subscriber.prediction?.();
          subscriber.position?.(next);
        }
      },
      onSettled: (nextJobId, predictionEventId) => {
        const newSettlement = settledJobId !== nextJobId;
        settledJobId = nextJobId;
        for (const subscriber of listeners) {
          if (newSettlement) subscriber.settled?.();
          subscriber.prediction?.(predictionEventId);
        }
      },
      onEvent: (event, notices) => {
        let source = current;
        if (source?.turnStreamId !== event.turn_stream_id) {
          // 旧流的迟到终态不能结算后继流；只有发布入口或原流快照可以建立新投影。
          if (event.type !== "stream.opened" && event.type !== "stream.snapshot") return;
          if (position && position.active_turn_stream_id !== event.turn_stream_id) return;
          source = createMessageStreamState(owner.sessionId, event.turn_id, event.turn_stream_id,
            key, owner.threadId);
          jobId = undefined;
        }
        const next = applyMessageStreamEvent(source, event);
        if (next.connectionStatus === "gap") {
          throw new RealtimeDisconnectedError(next.protocolError ?? "Thread 正文存在增量缺口");
        }
        const additions = notices && notices.projection_epoch === position?.projection_epoch
          ? notices.items
          : undefined;
        const priorNotices = source.contextNotices;
        const knownNotices = additions && new Set(priorNotices?.map(part => part.id));
        const missingNotices = additions?.filter(part => !knownNotices?.has(part.id));
        const contextNotices = missingNotices?.length
          ? [...(priorNotices ?? []), ...missingNotices] : priorNotices;
        if (next === source && contextNotices === source.contextNotices) return;
        // 新订阅第一次收到的快照只是基线；恢复原订阅时则同已有投影比较。
        if (source.blocks !== next.blocks && (event.type !== "stream.snapshot" || current)
          && Array.from(listeners).some(subscriber => subscriber.newOutput)
          && hasNewMessageStreamOutput(current, next)) {
          for (const subscriber of listeners) subscriber.newOutput?.();
        }
        jobId = event.job_id ?? jobId;
        publish({
          ...next,
          contextNotices,
          lastEventReceivedAt: (event.type === "tool.started" || event.type === "block.started")
            ? performance.now() : undefined,
        });
      },
    }).catch(error => {
      if (controller.signal.aborted) return;
      for (const subscriber of listeners) subscriber.prediction?.();
      failure = errorMessage(error);
      if (current && !isTerminalStatus(current.streamStatus)) {
        publish({ ...current, connectionStatus: "retry_exhausted", protocolError: failure });
      }
      for (const subscriber of listeners) subscriber.failure?.(failure);
    });
  }
  observations.set(key, { add, restart });
  restart();
  return add(listener);
}

export function useSessionMessageStream({
  apiPort, sessionId, threadId, workspaceId, observationWorkspaceId = workspaceId, sessionCacheKey, setState, reconcileHistory, reloadNonce = 0,
}: {
  apiPort: number | null;
  sessionId: string | null;
  threadId: string | null;
  workspaceId: string | null;
  observationWorkspaceId?: string | null;
  sessionCacheKey: string | null;
  setState: SetAppState;
  reconcileHistory: (position: TranscriptHistoryVersion) => Promise<void>;
  reloadNonce?: number;
}) {
  const observationState = useWorkspaceObservationState(observationWorkspaceId);
  const reconcileHistoryRef = useRef(reconcileHistory);
  const lastReload = useRef(reloadNonce);
  const [prediction, setPrediction] = useState<{ scope: string; eventId: string }>();
  reconcileHistoryRef.current = reconcileHistory;
  useEffect(() => {
    setPrediction(undefined);
    if (apiPort === null || !sessionId || !threadId || !sessionCacheKey || observationState.paused) return;
    const controller = new AbortController();
    const unregister = registerWorkspaceObservation(observationWorkspaceId, controller);
    const owner = { sessionId, threadId, workspaceRequestKey: workspaceId };
    const reload = lastReload.current !== reloadNonce;
    lastReload.current = reloadNonce;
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
      prediction: eventId => setPrediction(eventId ? { scope: sessionCacheKey, eventId } : undefined),
      position: position => {
        pendingPosition = position;
        void reconcile();
      },
      update: (sharedStream, jobId) => {
        if (controller.signal.aborted) return;
        // 共享订阅只认真实 Thread。落入视图缓存时绑定该消费者的作用域，
        // 不能继承先订阅的标签页（未读）或另一个视图的键。
        const stream = { ...sharedStream, sessionCacheKey };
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
          if (next.activeJobIdsByThreadScope.get(sessionCacheKey) === jobId) {
            next.activeJobIdsByThreadScope.delete(sessionCacheKey);
          }
          const displayedThread = previous.turnTimelinesByThreadScope.get(sessionCacheKey)?.threadId
            ?? previous.currentSession?.thread_id;
          const displayedWorkspace = previous.currentSessionWorkspaceId ?? previous.activeGatewayWorkspaceId;
          const activeJob = previous.activeJobIdsByThreadScope.get(sessionCacheKey);
          if (previous.currentSession?.session_id === sessionId && displayedThread === threadId
            && displayedWorkspace === workspaceId && (!activeJob || activeJob === jobId)) {
            if (stream.streamStatus === "failed" && stream.failure) next.status = "任务失败: " + stream.failure.message;
            if (stream.streamStatus === "interrupted") next.status = "任务已取消";
          }
          return next;
        });
      },
    }, reload);
    controller.signal.addEventListener("abort", release, { once: true });
    return () => {
      unregister();
      controller.abort();
    };
  }, [apiPort, sessionId, threadId, sessionCacheKey, workspaceId, observationWorkspaceId, observationState, setState, reloadNonce]);
  return prediction?.scope === sessionCacheKey ? prediction?.eventId : undefined;
}
