import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, localDefaultWorkspaceKey, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { useCallback, useEffect, useRef, useState } from "react";
import { browserUuid } from "../../utils/browserUuid";
import { catalogOutboxParentCreation } from "../../state/session/sessionCatalogOutbox";
import {
  DEFAULT_SESSION_TITLE,
} from "../../api";
import { fetchSessionCatalogSnapshot } from "../../api/session/sessionCatalogOperations";
import { readSessionNameSuggestionPolicy, suggestSessionName } from "../../api/session/sessionCatalog";
import { errorMessage, isErrorReported } from "../../utils/errorMessage";
import { listGatewayWorkspaces } from "../../gatewayApi";
import { HttpRequestError } from "../../api/http";
import type { GatewayRuntimeGroupRequest, GatewayWorkspace, Session } from "../../types/backend";
import type { SessionCatalogOutboxRuntime } from "../session/sessionCatalogOutboxRuntime";
import { requireGatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import { useSessionForkDialog, type SessionForkDialogInput } from "./useSessionForkDialog";
import type { SessionCreationOptions } from "../../api/session/sessions";

export interface SessionNameDialogState {
  sessionId: string;
  workspaceId: string;
  initialTitle: string;
  suggest?: (signal: AbortSignal) => Promise<{ title: string; revision: number }>;
}

interface SessionCatalogActionsInput extends Pick<
  SessionForkDialogInput,
  "forkSessionContext" | "readSessionSelectionIntent" | "onForkCreated"
> {
  apiPort: number;
  activeGatewayWorkspaceId: string | null;
  activeSessionId: string | null;
  gatewayWorkspaces: GatewayWorkspace[];
  confirm: (options: {
    title: string;
    message: string;
    confirmText: string;
    danger: boolean;
  }) => Promise<boolean>;
  setStatus: (text: string) => void;
  onError: (message: string) => void;
  sessionCatalogOutboxRuntime?: SessionCatalogOutboxRuntime;

  activateGatewayWorkspace: (
    workspaceId: string,
    preferredSessionId?: string | null,
  ) => Promise<void>;
  createSession: (
    title?: string,
    workspaceId?: string | null,
    folderId?: string | null,
    options?: SessionCreationOptions,
  ) => Promise<Session>;
  openWorkspaceSession: (workspaceId: string, sessionId: string) => Promise<void>;
  removeGatewayWorkspace: (workspaceId: string, groupRequest?: GatewayRuntimeGroupRequest, force?: boolean) => Promise<void>;
  deleteSession: (sessionId: string, workspaceId?: string | null) => Promise<void>;
  renameSession: (
    sessionId: string,
    title: string,
    workspaceId?: string | null,
    expectedRevision?: number,
  ) => Promise<void>;
  setSessionParent: (
    workspaceId: string,
    sessionId: string,
    parentSessionId: string | null,
  ) => Promise<void>;
}

/**
 * AppShell 的会话目录编排链路：新建会话/文件夹、重命名对话框、删除与父子关系调整，
 * 以及让会话目录树重新拉取的刷新信号。目录本身只由后端权威返回，这里不做本地改写。
 */
export function useSessionCatalogActions({
  apiPort,
  activeGatewayWorkspaceId,
  activeSessionId,
  gatewayWorkspaces,
  confirm,
  setStatus,
  onError,
  sessionCatalogOutboxRuntime,

  activateGatewayWorkspace,
  createSession,
  openWorkspaceSession,
  removeGatewayWorkspace,
  deleteSession,
  renameSession,
  forkSessionContext,
  onForkCreated,
  readSessionSelectionIntent,
  setSessionParent,
}: SessionCatalogActionsInput) {
  const [nameDialog, setNameDialog] = useState<SessionNameDialogState | null>(null);
  const [nameDialogSubmitting, setNameDialogSubmitting] = useState(false);
  const [nameDialogError, setNameDialogError] = useState<string | null>(null);
  // 命令的身份检查覆盖整个原对话框；取消或 owner 接受后结束临时调用，不另存业务状态。
  const nameDialogAction = useRef<{ assertAccess?: () => void; complete: () => void; policyRequest: AbortController }>();
  useEffect(() => () => nameDialogAction.current?.complete(), []);
  const [sessionCatalogRefreshVersions, setSessionCatalogRefreshVersions] =
    useState<ReadonlyMap<string, number>>(new Map());

  const invalidateSessionCatalog = useCallback((workspaceId: string) => {
    setSessionCatalogRefreshVersions((previous) => {
      const next = new Map(previous);
      next.set(workspaceId, (previous.get(workspaceId) ?? 0) + 1);
      return next;
    });
  }, []);

  const { forkSession, ...forkDialogActions } = useSessionForkDialog({
    apiPort,
    forkSessionContext,
    readSessionSelectionIntent,
    onForkCreated,
    invalidateSessionCatalog,
  });

  const creationAttempt = useRef<{ identity: string; operationId: string }>();
  const createInWorkspace = async (workspaceId: string, parentNodeId?: string) => {
    if (workspaceId !== activeGatewayWorkspaceId) await activateGatewayWorkspace(workspaceId);
    const identity = JSON.stringify([workspaceId, parentNodeId]);
    const attempt = creationAttempt.current?.identity === identity ? creationAttempt.current
      : { identity, operationId: browserUuid() };
    creationAttempt.current = attempt;
    try {
      await createSession(DEFAULT_SESSION_TITLE, workspaceId, parentNodeId, { operation_id: attempt.operationId });
    } catch (error) {
      if (creationAttempt.current === attempt && error instanceof HttpRequestError && [400, 404, 422].includes(error.status)) {
        creationAttempt.current = undefined;
      }
      throw error;
    }
    if (creationAttempt.current === attempt) creationAttempt.current = undefined;
    // 新会话节点由工作区目录提交通知刷新，选中后也可沿 breadcrumb 定位。
  };
  const createSessionInCatalog = async (workspaceId?: string | null, parentNodeId?: string) => {
    if (!parentNodeId) {
      nameDialogAction.current?.complete();
      nameDialogAction.current = undefined;
      setNameDialog(null);
      setNameDialogError(null);
    }
    // 显式和已激活目标优先；只有都缺省时才使用入口 Gateway 的当前默认。
    const targetWorkspaceId = workspaceId
      ?? activeGatewayWorkspaceId
      ?? localDefaultWorkspaceKey(gatewayWorkspaces);
    if (!targetWorkspaceId) {
      const error = new Error(t('navigation.sessions.defaultWorkspaceMissing'));
      setStatus(t('navigation.sessions.createError', error.message));
      throw error;
    }
    try {
      await createInWorkspace(targetWorkspaceId, parentNodeId);
    } catch (error) {
      setStatus(t('navigation.sessions.createError', errorMessage(error)));
      throw error;
    }
  };
  const createSessionFolder = async (
    workspaceId: string,
    parentNodeId: string | null,
    name: string,
  ) => {
    const runtime = sessionCatalogOutboxRuntime;
    if (!runtime) {
      throw new Error(t('navigation.catalog.authNotReadyCreateFolder'));
    }
    const workspaceTarget = requireGatewayWorkspaceRequestTarget(gatewayWorkspaces, workspaceId);
    const handle = await runtime.openWorkspace(
      workspaceTarget,
    );
    const parent = catalogOutboxParentCreation(handle.driver.current(), parentNodeId);
    const baseCatalogRevision = runtime.confirmedRevision?.(workspaceTarget)
      ?? (await fetchSessionCatalogSnapshot(apiPort, workspaceTarget)).catalog_revision;
    const submitted = await runtime.submit(
      workspaceTarget,
      { kind: "create_folder", name, parentNodeId: parent ? parent.parentNodeId : parentNodeId,
        parentCreatedByOperationId: parent?.createdBy },
      { baseCatalogRevision },
    );
    setStatus(t('navigation.folder.savedPending'));
    void runtime.waitForTerminal(handle, submitted.operationId)
      .catch((error: unknown) => {
        if (!isErrorReported(error)) runtime.reportError(
          t('navigation.folder.createFailed', errorMessage(error)),
        );
      });
  };
  const handleSessionFolderDeleted = async (
    workspaceId: string,
    deletedCurrentSession: boolean,
  ) => {
    if (workspaceId !== activeGatewayWorkspaceId) {
      return;
    }
    await activateGatewayWorkspace(
      workspaceId,
      deletedCurrentSession ? null : activeSessionId,
    );
  };
  const selectAgentSession = async (workspaceId: string, sessionId: string) => {
    await openWorkspaceSession(workspaceId, sessionId);
  };
  const removeWorkspace = (workspaceId: string, workspaceName: string) => {
    let delegatedRemovalError: unknown;
    void (async () => {
      let groupRequest: GatewayRuntimeGroupRequest | undefined;
      const displayed = gatewayWorkspaces.find((item) => gatewayWorkspaceKey(item) === workspaceId);
      if (displayed?.managed && displayed.connection_kind === "local") {
        const snapshot = await listGatewayWorkspaces(apiPort);
        const target = snapshot.items.find((item) => gatewayWorkspaceKey(item) === workspaceId);
        if (!target?.managed) throw new Error(t('navigation.workspace.changedBeforeDelete'));
        if (target.backend_generation) {
          const members = target.affected_workspace_ids;
          if (!members.length || !members.includes(target.workspace_id)
            || new Set(members).size !== members.length) {
            throw new Error(t('navigation.workspace.backendMembersMissing'));
          }
          groupRequest = {
            expected_backend_generation: target.backend_generation,
            expected_workspace_ids: members,
          };
        }
      }
      const confirmed = await confirm({
        title: t('navigation.workspace.delete'),
        message: t('navigation.workspace.deleteDescription', workspaceName || workspaceId),
        confirmText: t('navigation.workspace.removeConfirm'),
        danger: true,
      });
      if (!confirmed) return;
      try {
        try {
          await removeGatewayWorkspace(workspaceId);
        } catch (error) {
          delegatedRemovalError = error;
          throw error;
        }
      } catch (error) {
        if (!(error instanceof HttpRequestError) || error.status !== 409 || !groupRequest
          || typeof error.detail !== "object" || error.detail === null
          || !("status" in error.detail) || error.detail.status !== "blocked"
          || !("blockers" in error.detail) || !Array.isArray(error.detail.blockers)) throw error;
        const affectedWorkspaceIds = "affected_workspace_ids" in error.detail
          && Array.isArray(error.detail.affected_workspace_ids)
          ? error.detail.affected_workspace_ids
          : null;
        if (!("workspace_id" in error.detail) || error.detail.workspace_id !== workspaceOwnerFromKey(workspaceId).workspaceId
          || !("gateway_id" in error.detail) || error.detail.gateway_id !== workspaceOwnerFromKey(workspaceId).gatewayId
          || !("backend_generation" in error.detail) || error.detail.backend_generation !== groupRequest.expected_backend_generation
          || !affectedWorkspaceIds
          || affectedWorkspaceIds.length !== 1
          || affectedWorkspaceIds[0] !== workspaceOwnerFromKey(workspaceId).workspaceId) {
          throw new Error(t('navigation.workspace.deleteContractMismatch'));
        }
        const blockers = error.detail.blockers.map((blocker: unknown) => {
          if (typeof blocker !== "object" || blocker === null
            || !("workspace_id" in blocker) || blocker.workspace_id !== workspaceOwnerFromKey(workspaceId).workspaceId
            || !("resource_id" in blocker) || typeof blocker.resource_id !== "string"
            || !("detail" in blocker)) throw new Error(t('navigation.workspace.deleteBlockerMissing'));
          return `${blocker.workspace_id}：${typeof blocker.detail === "string" ? blocker.detail : blocker.resource_id}`;
        });
        const forceConfirmed = await confirm({
          title: t('navigation.workspace.forceDelete'),
          message: t('navigation.workspace.forceDeleteDescription', blockers.join("\n")),
          confirmText: t('navigation.workspace.forceDeleteConfirm'),
          danger: true,
        });
        if (forceConfirmed) {
          try {
            await removeGatewayWorkspace(workspaceId, groupRequest, true);
          } catch (forceError) {
            delegatedRemovalError = forceError;
            throw forceError;
          }
        }
      }
    })().catch((error: unknown) => {
      if (error !== delegatedRemovalError) {
        setStatus(t('navigation.workspace.deleteError', errorMessage(error)));
        onError(t('navigation.workspace.deleteOwnerError', workspaceId, errorMessage(error)));
      }
    });
  };
  const openRenameDialog = (
    sessionId: string,
    currentTitle: string,
    workspaceId: string,
    assertAccess?: () => void,
  ): Promise<void> => {
    if (nameDialogSubmitting) return Promise.reject(new Error(t('navigation.sessions.renameSubmitting')));
    assertAccess?.();
    nameDialogAction.current?.complete();
    const policyRequest = new AbortController();
    const closed = new Promise<void>((resolve) => {
      nameDialogAction.current = { assertAccess, policyRequest, complete: () => { policyRequest.abort(); resolve(); } };
    });
    setNameDialog({
      sessionId,
      workspaceId,
      initialTitle: currentTitle || t('navigation.sessions.newDefaultTitle'),
    });
    setNameDialogError(null);
    void Promise.resolve().then(async () => {
      if (policyRequest.signal.aborted) return;
      assertAccess?.();
      const target = requireGatewayWorkspaceRequestTarget(gatewayWorkspaces, workspaceId);
      const policy = await readSessionNameSuggestionPolicy(apiPort, target, sessionId, policyRequest.signal);
      if (policyRequest.signal.aborted || !policy.enabled) return;
      assertAccess?.();
      setNameDialog(current => current && {
        ...current,
        suggest: async signal => {
          assertAccess?.();
          const suggestion = await suggestSessionName(apiPort, target, sessionId, {
            operation_id: `op_${browserUuid().replaceAll('-', '')}`, expected_revision: policy.revision,
          }, signal);
          assertAccess?.();
          return { title: suggestion.title, revision: policy.revision };
        },
      });
    }).catch(error => {
      if (!policyRequest.signal.aborted) setNameDialogError(errorMessage(error));
    });
    return closed;
  };
  const removeSession = async (
    sessionId: string,
    title: string,
    workspaceId: string,
    assertAccess?: () => void,
  ) => {
    const label = title || sessionId;
    try {
      assertAccess?.();
      const confirmed = await confirm({
        title: t('navigation.sessions.permanentlyDelete'),
        message: t('navigation.sessions.deleteDescription', label),
        confirmText: t('navigation.delete'),
        danger: true,
      });
      if (!confirmed) {
        return;
      }
      assertAccess?.();
      await deleteSession(sessionId, workspaceId);
      // 其余已加载分支由权威 navigation 版本失效。
    } catch (error) {
      setStatus(t('navigation.sessions.deleteError', errorMessage(error)));
      if (!isErrorReported(error)) onError(t('navigation.sessions.deleteOwnerError', workspaceId, sessionId, errorMessage(error)));
    }
  };
  const changeSessionParent = async (
    workspaceId: string,
    sessionId: string,
    parentSessionId: string | null,
  ) => {
    await setSessionParent(workspaceId, sessionId, parentSessionId);
  };
  const closeNameDialog = () => {
    if (nameDialogSubmitting) {
      return;
    }
    setNameDialog(null);
    setNameDialogError(null);
    nameDialogAction.current?.complete();
    nameDialogAction.current = undefined;
  };
  const submitNameDialog = (title: string, expectedRevision?: number) => {
    if (!nameDialog || nameDialogSubmitting) {
      return;
    }

    setNameDialogSubmitting(true);
    setNameDialogError(null);
    const dialogAction = nameDialogAction.current;
    dialogAction?.policyRequest.abort();
    const action = Promise.resolve().then(() => {
      dialogAction?.assertAccess?.();
      return expectedRevision === undefined
        ? renameSession(nameDialog.sessionId, title, nameDialog.workspaceId)
        : renameSession(nameDialog.sessionId, title, nameDialog.workspaceId, expectedRevision);
    });

    void action
      .then(() => {
        setNameDialog(null);
        dialogAction?.complete();
        nameDialogAction.current = undefined;
      })
      .catch((error: unknown) => {
        setNameDialogError(errorMessage(error));
      })
      .finally(() => {
        setNameDialogSubmitting(false);
      });
  };

  return {
    ...forkDialogActions,
    nameDialog,
    nameDialogSubmitting,
    nameDialogError,
    sessionCatalogRefreshVersions,
    invalidateSessionCatalog,
    createSessionInCatalog,
    createSessionFolder,
    handleSessionFolderDeleted,
    selectAgentSession,
    removeWorkspace,
    openRenameDialog,
    removeSession,
    changeSessionParent,
    forkSession,
    closeNameDialog,
    submitNameDialog,
  };
}
