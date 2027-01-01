import { useEffect, useRef, useState } from "react";
import { threadSyncReporter } from "../../state/threadStatus";
import { observationFailure, type ObservationFailure } from "../../api/stream/realtime";
import { RealtimeDisconnectedError, RealtimeProtocolError } from "../../../../../shared/realtime.js";
import {
  streamThreadTranscript,
  type TranscriptHistoryVersion,
} from "../../api/stream/sessionMessageStream";
import {
  applyMessageStreamEvent,
  createMessageStreamState,
  isTerminalStatus,
  messageStreamProjectionFits,
  writeMessageStreamCache,
  type MessageStreamState,
} from "../../state/messageStream/index";
import type { SessionTurnTimeline, TurnRecord } from "../../state/session/turnTimeline";
import { TERMINAL_TURN_STATUSES } from "../../state/conversations/conversationMerge";
import { cloneMaps } from "../../state/appStateMaps";
import { completePendingForJob, releaseHistoricalBlocks } from "../../state/conversations";
import { hasSessionOwner } from "../../state/session/sessions";
import type { SetAppState } from "../contentViewLoaderTypes";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "../workspace/workspaceObservationLifecycle";
import { errorMessage } from "../../utils/errorMessage";

type TranscriptListener = {
  update?: (state: MessageStreamState, jobId: string | undefined) => void;
  position?: (position: TranscriptHistoryVersion, initial: boolean) => void;
  failure?: (issue?: ObservationFailure) => void;
  prediction?: (eventId?: string) => void;
};

type TranscriptOwner = {
  workspaceRequestKey: string | null;
  sessionId: string;
  threadId: string;
};

// 一个页面对同一目标 Thread 只保留一份实时投影和续点；阅读状态仍属于各个视图。
const transcriptKey = (port: number, owner: TranscriptOwner) =>
  JSON.stringify([port, owner.workspaceRequestKey, owner.sessionId, owner.threadId]);
const MAX_PAGE_TRANSCRIPTS = 16;
const observations = new Map<string, {
  add: (listener: TranscriptListener) => () => void;
  handoff: (turn: TurnRecord) => void;
}>();

export function handoffTranscriptHistory(port: number, owner: TranscriptOwner, turn: TurnRecord): void {
  observations.get(transcriptKey(port, owner))?.handoff(turn);
}

export function observeTranscript(
  port: number, owner: TranscriptOwner, listener: TranscriptListener,
): () => void {
  const key = transcriptKey(port, owner);
  const existing = observations.get(key);
  if (existing) return existing.add(listener);
  if (observations.size >= MAX_PAGE_TRANSCRIPTS) {
    let release: (() => void) | undefined;
    let closed = false;
    const issue = observationFailure(new Error("当前页面已达到正文观察上限，请关闭其他会话视图后重新同步"), () => {
      if (closed || release || !observations.has(key) && observations.size >= MAX_PAGE_TRANSCRIPTS) return;
      release = observeTranscript(port, owner, { ...listener, failure: listener.failure, position: (version, initial) => {
        listener.position?.(version, initial);
        if (!version.active_turn_stream_id) listener.failure?.();
      }, update: (state, jobId) => {
        listener.update?.(state, jobId);
        if (state.connectionStatus === "connected") listener.failure?.();
      } });
    });
    listener.failure?.({ ...issue, category: "capacity" });
    return () => { closed = true; release?.(); };
  }

  let connection: AbortController | undefined;
  const listeners = new Set<TranscriptListener>();
  let current: MessageStreamState | null = null;
  let jobId: string | undefined;
  let position: TranscriptHistoryVersion | null = null;
  let failure: ObservationFailure | undefined;
  let settledStream: string | undefined;
  function report(issue?: ObservationFailure) {
    if (failure === issue) return;
    failure = issue;
    for (const subscriber of listeners) subscriber.failure?.(issue);
  }

  const publish = (state: MessageStreamState) => {
    current = state;
    for (const subscriber of listeners) subscriber.update?.(state, jobId);
  };
  function disconnect(state: MessageStreamState, protocolError: string, exhausted = false) {
    // 旧样本仅供展示。重新收到当前活动的采样前，不能用断线时间插值。
    publish({ ...state, connectionStatus: exhausted ? "retry_exhausted" : "disconnected", protocolError,
      lastEventReceivedAt: undefined,
      toolExecutions: state.toolExecutions.map(tool => tool.sampleReceivedAt == null
        ? tool : { ...tool, sampleReceivedAt: undefined }) });
  }
  const add = (subscriber: TranscriptListener) => {
    listeners.add(subscriber);
    if (current) subscriber.update?.(current, jobId);
    if (position) subscriber.position?.(position, true);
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
    if (failure) report({ ...failure, retry: undefined, recovering: true });
    queueMicrotask(() => start(controller));
  };

  function start(controller: AbortController) {
    if (controller.signal.aborted) return;
    let firstPosition = true;
    let baselineFor: string | null = null;
    let baselineRevision = 0;
    void streamThreadTranscript(port, owner, {
      signal: controller.signal,
      cursor: () => current?.streamEpoch && !current.requiresSnapshot && position?.active_turn_stream_id === current.turnStreamId
        && position.stream_epoch === current.streamEpoch
        ? { turnStreamId: current.turnStreamId, streamEpoch: current.streamEpoch, afterSeq: current.lastEventSeq }
        : null,
      onDisconnected: error => {
        if (controller.signal.aborted) return;
        firstPosition = true;
        baselineFor = null;
        for (const subscriber of listeners) subscriber.prediction?.();
        if (current && !isTerminalStatus(current.streamStatus)) {
          disconnect(current, errorMessage(error));
        }
      },
      onHistoryVersion: next => {
        if (controller.signal.aborted) return;
        const replaced = position && (position.projection_epoch !== next.projection_epoch
          || position.active_turn_stream_id === next.active_turn_stream_id && position.stream_epoch !== next.stream_epoch);
        const initial = firstPosition || !!replaced;
        firstPosition = false;
        position = next;
        if (initial) {
          baselineFor = next.active_turn_stream_id;
          baselineRevision = next.history_view_revision;
          if (current && (current.turnStreamId !== baselineFor || current.streamEpoch !== next.stream_epoch
            || current.projectionEpoch !== next.projection_epoch)) {
            current = null;
            jobId = undefined;
          }
        }
        if (!next.active_turn_stream_id) report();
        if (current && !isTerminalStatus(current.streamStatus)) {
          if (next.active_turn_stream_id !== current.turnStreamId) {
            disconnect(current, "原消息流未继续交付，正在核对已提交历史");
          }
        }
        for (const subscriber of listeners) {
          subscriber.prediction?.();
          subscriber.position?.(next, initial);
        }
      },
      onSettled: (_jobId, predictionEventId) => {
        if (controller.signal.aborted) return;
        for (const subscriber of listeners) subscriber.prediction?.(predictionEventId);
      },
      onEvent: (event, notices) => {
        if (controller.signal.aborted) return;
        if (event.turn_stream_id === settledStream || position && position.active_turn_stream_id !== event.turn_stream_id
          && current?.turnStreamId !== event.turn_stream_id) return;
        let source = current;
        const baseline = event.turn_stream_id === baselineFor && event.type === "stream.snapshot";
        if (source?.turnStreamId !== event.turn_stream_id || baseline) {
          // 旧流的迟到终态不能结算后继流；只有发布入口或原流快照可以建立新投影。
          if (event.type !== "stream.opened" && event.type !== "stream.snapshot") return;
          if (position && position.active_turn_stream_id !== event.turn_stream_id) return;
          if (baseline && source && (source.turnId !== event.turn_id
            || source.workspaceId && event.workspace_id && source.workspaceId !== event.workspace_id)) {
            throw new RealtimeProtocolError("Thread 正文恢复快照归属不一致");
          }
          if (!source || source.turnStreamId !== event.turn_stream_id || source.streamEpoch !== position?.stream_epoch) {
            source = createMessageStreamState(owner.sessionId, event.turn_id, event.turn_stream_id,
              key, owner.threadId);
          }
          jobId = undefined;
        }
        baselineFor = null;
        const next = applyMessageStreamEvent(source, event.type === "tool.started"
          ? { ...event, receivedAt: performance.now() } : event);
        if (next.connectionStatus === "gap") {
          // 同代重播从缺口前的水位继续。队列超限则撤销续点，由服务端重新交付基线。
          if (next.requiresSnapshot || (next.pendingEvents.length && !notices)) current = next;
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
        if (!next.requiresSnapshot && !next.pendingEvents.length) report();
        let projection = {
          ...next,
          projectionEpoch: position?.projection_epoch,
          streamEpoch: position?.stream_epoch ?? undefined,
          contextNotices,
          lastEventReceivedAt: event.type === "block.started"
            ? performance.now() : undefined,
        };
        if (projection.handoffItems && !messageStreamProjectionFits(projection)) {
          projection = { ...projection, handoffItems: undefined };
        }
        if (!messageStreamProjectionFits(projection)) {
          if (event.type === "stream.snapshot") throw new Error("Thread 正文快照超过页面展示上限，请从已提交历史查看");
          current = { ...source, pendingEvents: [], requiresSnapshot: true };
          throw new RealtimeDisconnectedError("Thread 正文超过页面展示上限，正在重新读取快照");
        }
        jobId = event.job_id ?? jobId;
        publish(projection);
        // 同一订阅也可能因重播超窗收到精简快照。它替换了旧实体，只对新交接范围核对一次历史窗口。
        const handoff = event.type === "stream.snapshot" && event.payload.history_handoff;
        if (handoff && position?.active_turn_stream_id === event.turn_stream_id
          && handoff.view_revision > baselineRevision) {
          baselineRevision = Math.max(position.history_view_revision, handoff.view_revision);
          position = { ...position, history_view_revision: baselineRevision, internal_execution_id: null };
          for (const subscriber of listeners) subscriber.position?.(position, true);
        }
      },
    }).catch(error => {
      if (controller.signal.aborted) return;
      for (const subscriber of listeners) subscriber.prediction?.();
      const issue = observationFailure(error, () => {
        if (failure === issue && !controller.signal.aborted && listeners.size) restart();
      });
      if (current && !isTerminalStatus(current.streamStatus)) {
        disconnect(current, issue.message, issue.category === "exhausted");
      }
      report(issue);
    });
  }
  observations.set(key, { add, handoff(turn) {
    if (!current?.executionId || !turn.source_view_id || current.turnId !== turn.turn_id || current.executionId !== turn.execution_id) return;
    if (TERMINAL_TURN_STATUSES.has(turn.status)) {
      settledStream = current.turnStreamId;
      current = null;
    } else {
      const next = releaseHistoricalBlocks(current, turn);
      if (next !== current) publish(next);
    }
  } });
  restart();
  return add(listener);
}

export function useSessionMessageStream({
  apiPort, sessionId, threadId, workspaceId, observationWorkspaceId = workspaceId, sessionCacheKey, setState, reconcileHistory,
  historyReady = true, historyTimeline, streams,
}: {
  apiPort: number | null;
  sessionId: string | null;
  threadId: string | null;
  workspaceId: string | null;
  observationWorkspaceId?: string | null;
  sessionCacheKey: string | null;
  setState: SetAppState;
  reconcileHistory: (position: TranscriptHistoryVersion, initial: boolean) => Promise<void>;
  historyReady?: boolean;
  historyTimeline?: SessionTurnTimeline | null;
  streams?: ReadonlyMap<string, MessageStreamState>;
}) {
  const observationState = useWorkspaceObservationState(observationWorkspaceId);
  const reconcileHistoryRef = useRef(reconcileHistory);
  const historyReadyRef = useRef(historyReady);
  const flushHistoryRef = useRef<() => void>();
  historyReadyRef.current = historyReady;
  useEffect(() => {
    if (historyReady) flushHistoryRef.current?.();
  }, [historyReady]);
  const [prediction, setPrediction] = useState<{ scope: string; eventId: string }>();
  reconcileHistoryRef.current = reconcileHistory;
  useEffect(() => {
    if (apiPort === null || !sessionId || !threadId || !historyReady || !historyTimeline || !streams) return;
    const owner = { sessionId, threadId, workspaceRequestKey: workspaceId };
    const settled = [...streams].filter(([, stream]) => {
      if (stream.sessionCacheKey !== sessionCacheKey || !stream.executionId) return false;
      const turn = historyTimeline.turnsById[stream.turnId];
      if (!turn?.source_view_id || turn.execution_id !== stream.executionId) return false;
      handoffTranscriptHistory(apiPort, owner, turn);
      // 窗口暂停期间可能错过终态帧，已确认的同一执行历史仍可接管。
      return TERMINAL_TURN_STATUSES.has(turn.status);
    });
    if (!settled.length) return;
    setState(previous => {
      if (!previous.messageStreamsByTurnStream) return previous;
      const next = new Map(previous.messageStreamsByTurnStream);
      for (const [key, stream] of settled) if (next.get(key) === stream) next.delete(key);
      return next.size === previous.messageStreamsByTurnStream.size ? previous : { ...previous, messageStreamsByTurnStream: next };
    });
  }, [apiPort, historyReady, historyTimeline, sessionCacheKey, sessionId, setState, streams, threadId, workspaceId]);
  useEffect(() => {
    setPrediction(undefined);
    if (apiPort === null || !sessionId || !threadId || !sessionCacheKey || observationState.paused) return;
    const controller = new AbortController();
    const unregister = registerWorkspaceObservation(observationWorkspaceId, controller);
    const owner = { sessionId, threadId, workspaceRequestKey: workspaceId };
    const report = threadSyncReporter(setState, controller.signal, "transcript");
    const history = threadSyncReporter(setState, controller.signal, "history");
    type Position = { version: TranscriptHistoryVersion; initial: boolean };
    let failedPosition: Position | undefined;
    let pendingPosition: Position | null = null;
    let reconciling = false;

    function displayFailure(issue?: ObservationFailure) {
      report(issue);
      if (issue) setState(previous => controller.signal.aborted || !hasSessionOwner(previous, owner.sessionId, workspaceId)
        ? previous : { ...previous, status: "Thread 正文未确认：" + issue.message });
    }
    async function reconcile() {
      if (reconciling || !historyReadyRef.current) return;
      reconciling = true;
      try {
        while (pendingPosition && historyReadyRef.current && !controller.signal.aborted) {
          const position = pendingPosition;
          pendingPosition = null;
          try {
            await reconcileHistoryRef.current(position.version, position.initial);
            if (!position.version.internal_execution_id && (position.initial || !position.version.active_turn_stream_id)
              || failedPosition?.version.internal_execution_id && failedPosition.version.internal_execution_id === position.version.internal_execution_id) {
              failedPosition = undefined;
              history();
            }
          } catch (error) {
            failedPosition = position;
            history(observationFailure(error, () => {
              if (failedPosition !== position || controller.signal.aborted) return;
              failedPosition = undefined;
              pendingPosition = { version: position.version, initial: true };
              void reconcile();
            }));
          }
        }
      } finally {
        reconciling = false;
      }
    }
    flushHistoryRef.current = () => { void reconcile(); };

    const release = observeTranscript(apiPort, owner, {
      failure: displayFailure,
      prediction: eventId => setPrediction(eventId ? { scope: sessionCacheKey, eventId } : undefined),
      position: (version, initial) => {
        // 仅同一流换代时撤下失效尾文。错过终态的上一轮留到匹配的历史正式接管。
        if (initial) setState(previous => {
          if (controller.signal.aborted || !previous.messageStreamsByTurnStream) return previous;
          let remaining: Map<string, MessageStreamState> | undefined;
          for (const [key, stream] of previous.messageStreamsByTurnStream) {
            if (stream.sessionCacheKey !== sessionCacheKey || stream.threadId !== threadId
              || stream.turnStreamId !== version.active_turn_stream_id && !!stream.executionId
              || (stream.turnStreamId === version.active_turn_stream_id && stream.streamEpoch === version.stream_epoch
                && stream.projectionEpoch === version.projection_epoch)
              || isTerminalStatus(stream.streamStatus)) continue;
            remaining ??= new Map(previous.messageStreamsByTurnStream);
            remaining.delete(key);
          }
          return remaining ? { ...previous, messageStreamsByTurnStream: remaining } : previous;
        });
        pendingPosition = { version, initial: initial || !!pendingPosition?.initial };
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
    });
    controller.signal.addEventListener("abort", release, { once: true });
    return () => {
      flushHistoryRef.current = undefined;
      unregister();
      controller.abort();
    };
  }, [apiPort, sessionId, threadId, sessionCacheKey, workspaceId, observationWorkspaceId, observationState, setState]);
  return prediction?.scope === sessionCacheKey ? prediction?.eventId : undefined;
}
