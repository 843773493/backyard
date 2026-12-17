import { t } from '../../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, workspaceRequestTargetFromKey } from "../../../api/workspaceIdentity";
import { useCallback } from "react";
import {
  createSession as apiCreateSession,
  DEFAULT_SESSION_TITLE,
  forkSessionContext as apiForkSessionContext,
  listSessions as apiListSessions,
} from "../../../api";
import type { SessionCreationOptions } from "../../../api/session/sessions";
import type { SessionForkRequest } from "../../../types/backend";
import { cloneMaps } from "../../../state/appStateMaps";
import { sessionScopeKey } from "../../../state/session/sessionScope";
import { appendFrontendEvent } from "../../../state/traceEvents";
import { resetAgentStateFields } from "../../runtime/useAgentStateSnapshot";
import { resetSessionScopedFields } from "../sessionScopedState";
import { errorMessage } from "../../../utils/errorMessage";
import { browserUuid } from "../../../utils/browserUuid";
import { requireGatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import type { SessionLifecycleContext } from "./sessionLifecycleContext";
import {
  currentSessionMatchesOwner,
  normalizeSessionTitle,
} from "./sessionLifecycleTransitions";

export function useSessionCreationActions(context: SessionLifecycleContext) {
  const {
    apiPort, activeGatewayWorkspaceId, defaultGatewayWorkspaceId,
    invalidateAgentState, setState, selectionIntentRef, workspaceRequestTargets,
  } = context;

  const createSession = useCallback(
    async (
      title: string = DEFAULT_SESSION_TITLE,
      workspaceId?: string | null,
      folderId?: string | null,
      options?: SessionCreationOptions,
    ) => {
      const selectionIntent = ++selectionIntentRef.current;
      invalidateAgentState();
      const targetWorkspaceId =
        workspaceId ?? activeGatewayWorkspaceId ?? defaultGatewayWorkspaceId;
      try {
        // 校验必须在 try 内：否则空标题同步抛出，绕过下面统一失败上报，
        // 调用方拿到一个没有对应 status 的错误。
        const normalizedTitle = normalizeSessionTitle(title);
        const session = await apiCreateSession(
          apiPort,
          normalizedTitle,
          targetWorkspaceId,
          folderId,
          { ...options, operation_id: options?.operation_id ?? browserUuid() },
        );
        setState((prev) => {
          const next = cloneMaps(prev);
          const resolvedWorkspaceId =
            targetWorkspaceId ?? prev.activeGatewayWorkspaceId;
          const workspace = prev.gatewayWorkspaces.find(
            (item) => gatewayWorkspaceKey(item) === resolvedWorkspaceId,
          );
          const previousWorkspaceSessions = resolvedWorkspaceId
            ? prev.sessionsByWorkspace.get(resolvedWorkspaceId) ?? []
            : prev.sessions;
          const workspaceSessions = [
            session,
            ...previousWorkspaceSessions.filter(
              (item) => item.session_id !== session.session_id,
            ),
          ];
          if (resolvedWorkspaceId) {
            next.sessionsByWorkspace.set(resolvedWorkspaceId, workspaceSessions);
            next.sessionGatewayWorkspaceById.set(
              sessionScopeKey(resolvedWorkspaceId, session.session_id),
              resolvedWorkspaceId,
            );
          }
          if (prev.activeGatewayWorkspaceId === resolvedWorkspaceId) next.sessions = workspaceSessions;
          if (!context.onSessionCreated && selectionIntent === selectionIntentRef.current) {
            next.activeGatewayWorkspaceId = resolvedWorkspaceId;
            next.currentSessionWorkspaceId = resolvedWorkspaceId ?? null;
            next.workspaceName = workspace?.name ?? prev.workspaceName;
            next.sessions = workspaceSessions;
            next.sessionHistoryReloadNonce = prev.sessionHistoryReloadNonce + 1;
            next.currentSession = session;
            Object.assign(next, resetSessionScopedFields(next));
            next.threadSelection = session.initial_thread_selection;
            next.status = t('navigation.sessions.created');
            next.contentView = "default";
            Object.assign(next, resetAgentStateFields(next));
          }
          appendFrontendEvent(
            next.eventQueuesByThreadScope,
            session.session_id,
            "session_created",
            t('navigation.sessions.create'),
            {
              session_id: session.session_id,
              title: session.title,
            },
            session.title,
            resolvedWorkspaceId
              ? sessionScopeKey(resolvedWorkspaceId, session.session_id)
              : session.session_id,
          );
          return next;
        });
        if (selectionIntent === selectionIntentRef.current) await context.onSessionCreated?.(session, targetWorkspaceId);
        return session;
      } catch (error) {
        const message = errorMessage(error);
        setState((prev) => selectionIntent === selectionIntentRef.current
          ? { ...prev, status: t('navigation.sessions.createError', message) } : prev);
        throw error;
      }
    },
    [
      context.onSessionCreated,
      activeGatewayWorkspaceId,
      apiPort,
      defaultGatewayWorkspaceId,
      invalidateAgentState,
      setState,
    ],
  );

  const forkSessionContext = useCallback(
    async (workspaceId: string, sourceSessionId: string, request: SessionForkRequest) => {
      const selectionIntent = ++selectionIntentRef.current;
      setState((prev) => ({
        ...prev,
        status: t('navigation.fork.creatingStatus'),
      }));

      try {
        const result = await apiForkSessionContext(
          apiPort,
          sourceSessionId,
          request,
          workspaceId,
        );
        const targetWorkspaceId = gatewayWorkspaceKey(requireGatewayWorkspaceRequestTarget(
          workspaceRequestTargets, { gatewayId: result.target_gateway_id, workspaceId: result.session.workspace_id },
        ));
        setState((prev) => {
          const next = cloneMaps(prev);
          const sessions = prev.sessionsByWorkspace.get(targetWorkspaceId) ?? [];
          const targetSessions = [result.session, ...sessions.filter((session) =>
            session.session_id !== result.session.session_id,
          )];
          next.sessionsByWorkspace.set(targetWorkspaceId, targetSessions);
          if (prev.activeGatewayWorkspaceId === targetWorkspaceId) next.sessions = targetSessions;
          if (currentSessionMatchesOwner(prev, { sessionId: result.session.session_id, workspaceId: targetWorkspaceId })) {
            next.currentSession = result.session;
          }
          if (selectionIntent === selectionIntentRef.current) next.status = t('navigation.fork.created', result.thread_id);
          return next;
        });
        return result;
      } catch (error) {
        const message = errorMessage(error);
        // 补偿重取失败必须保留首次 fork 异常，同时把新读取失败交给调用方展示。
        try {
          const refreshed = await apiListSessions(apiPort, workspaceId);
          setState((prev) => {
            const next = cloneMaps(prev);
            next.sessionsByWorkspace.set(gatewayWorkspaceKey(workspaceRequestTargetFromKey(workspaceId)), refreshed.items);
            if (prev.activeGatewayWorkspaceId === workspaceId) {
              next.sessions = refreshed.items;
            }
            if (selectionIntent === selectionIntentRef.current) next.status = t('navigation.fork.createError', message);
            return next;
          });
        } catch (reconciliationError) {
          const reconciliationMessage = errorMessage(reconciliationError);
          const failure = new AggregateError([error, reconciliationError],
            t('navigation.fork.reconcileFailed', message, reconciliationMessage));
          setState((prev) => selectionIntent === selectionIntentRef.current ? ({
            ...prev,
            status: failure.message,
          }) : prev);
          throw failure;
        }
        throw error;
      }
    },
    [apiPort, setState, selectionIntentRef, workspaceRequestTargets],
  );

  return { createSession, forkSessionContext };
}
