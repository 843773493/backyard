import { t } from '../../../../shared/core/i18n/index.js';
import { extractSessionIdFromClipboardText } from "../../state/session/sessionInformation";
import {
  copyTextToClipboard,
  readTextFromClipboard,
} from "../../utils/clipboard";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import TooltipButton from "../overlays/TooltipButton";
import { errorMessage, isErrorReported } from "../../utils/errorMessage";

export interface SessionContextMenu {
  sessionId: string;
  workspaceId: string;
  title: string;
  parentSessionId: string | null;
  x: number;
  y: number;
}

export interface WorkspaceContextMenu {
  workspaceId: string;
  gatewayConnectionId?: string;
  name: string;
  removable: boolean;
  canManageBackend: boolean;
  isDefault?: boolean;
  canSetDefault?: boolean;
  canMigrate?: boolean;
  status: "ready" | "offline";
  x: number;
  y: number;
}

interface AgentSessionsContextMenusProps {
  sessionMenu: SessionContextMenu | null;
  workspaceMenu: WorkspaceContextMenu | null;
  onArchiveSession?: (workspaceId: string, sessionId: string) => Promise<void>;
  onOpenArchivedSessions?: (workspaceId: string, gatewayConnectionId?: string) => void;
  onCloseSessionMenu: () => void;
  onCloseWorkspaceMenu: () => void;
  onRenameSession: (sessionId: string, title: string, workspaceId: string) => void;
  onSuggestSessionName?: (sessionId: string, title: string, workspaceId: string) => void;
  onDeleteSession: (sessionId: string, title: string, workspaceId: string) => void;
  onUnbindSession: (sessionId: string, workspaceId: string) => void;
  onBindClipboardSession: (
    sessionId: string,
    parentSessionId: string,
    workspaceId: string,
  ) => Promise<void>;
  onForkSessionContext: (
    workspaceId: string,
    sourceSessionId: string,
  ) => Promise<void>;
  onBindChannel?: (workspaceKey: string, sessionId: string) => Promise<void>;
  onCreateCatalogSession: (workspaceId: string, locationName: string, parentNodeId?: string) => void;
  canCreateChildSession: boolean;
  onRequestCreateSessionFolder: (
    workspaceId: string,
    parentNodeId: string | null,
    locationName: string,
  ) => void;
  onCopySessionInformation: (
    workspaceId: string,
    sessionId: string,
  ) => Promise<void>;
  onRenameWorkspace: (workspaceId: string) => void;
  onOpenWorkspaceDetails: (workspaceId: string) => Promise<void>;
  onCopyWorkspaceInformation: (workspaceId: string) => Promise<void>;
  onRemoveWorkspace: (workspaceId: string, name: string) => void;
  onSetDefaultWorkspace?: (workspaceId: string) => Promise<void>;
  onMigrateWorkspace?: (workspaceId: string) => void;
  onManageBackend: (workspaceId: string) => Promise<void>;
  onStatusChange: (message: string) => void;
  onError: (message: string) => void;
}

export default function AgentSessionsContextMenus({
  sessionMenu,
  workspaceMenu,
  onCloseSessionMenu,
  onArchiveSession, onOpenArchivedSessions,
  onCloseWorkspaceMenu,
  onRenameSession,
  onSuggestSessionName,
  onDeleteSession,
  onUnbindSession,
  onBindClipboardSession,
  onForkSessionContext,
  onBindChannel,
  onCreateCatalogSession,
  canCreateChildSession,
  onRequestCreateSessionFolder,
  onCopySessionInformation,
  onRenameWorkspace,
  onOpenWorkspaceDetails,
  onCopyWorkspaceInformation,
  onRemoveWorkspace,
  onSetDefaultWorkspace,
  onMigrateWorkspace,
  onManageBackend,
  onStatusChange,
  onError,
}: AgentSessionsContextMenusProps) {

  const handleCopySessionId = () => {
    if (!sessionMenu) {
      return;
    }
    const target = sessionMenu;
    onCloseSessionMenu();
    void copyTextToClipboard(target.sessionId)
      .then(() => {
        onStatusChange(t('navigation.clipboard.sessionIdCopied', target.sessionId));
      })
      .catch((error: unknown) => {
        if (isErrorReported(error)) return;
        const message = errorMessage(error);
        onError(t('navigation.clipboard.sessionIdFailed', target.workspaceId, target.sessionId, message));
      });
  };

  const handleBindClipboardSession = () => {
    if (!sessionMenu) {
      return;
    }
    const target = sessionMenu;
    onCloseSessionMenu();
    void readTextFromClipboard()
      .then((clipboardText) => {
        const childSessionId = extractSessionIdFromClipboardText(clipboardText);
        return onBindClipboardSession(
          childSessionId,
          target.sessionId,
          target.workspaceId,
        ).then(() => childSessionId);
      })
      .then((childSessionId) => {
        onStatusChange(t('navigation.sessions.bound', childSessionId, target.sessionId));
      })
      .catch((error: unknown) => {
        if (isErrorReported(error)) return;
        const message = errorMessage(error);
        onError(t('navigation.clipboard.bindSessionFailed', target.workspaceId, target.sessionId, message));
      });
  };

  const handleCopySessionInformation = () => {
    if (!sessionMenu) {
      return;
    }
    const target = sessionMenu;
    onCloseSessionMenu();
    onStatusChange(t('navigation.clipboard.readingSession', target.sessionId));
    void onCopySessionInformation(target.workspaceId, target.sessionId)
      .then(() => {
        onStatusChange(t('navigation.clipboard.sessionCopied', target.sessionId));
      })
      .catch((error: unknown) => {
        if (isErrorReported(error)) return;
        const message = errorMessage(error);
        onError(t('navigation.clipboard.sessionFailed', target.workspaceId, target.sessionId, message));
      });
  };

  const handleForkSessionContext = () => {
    if (!sessionMenu) {
      return;
    }
    const target = sessionMenu;
    onCloseSessionMenu();
    void onForkSessionContext(target.workspaceId, target.sessionId).catch(
      (error: unknown) => {
        if (isErrorReported(error)) return;
        const message = errorMessage(error);
        onError(t('navigation.fork.createOwnerFailed', target.workspaceId, target.sessionId, message));
      },
    );
  };

  const handleCopyWorkspaceInformation = () => {
    if (!workspaceMenu) {
      return;
    }
    const target = workspaceMenu;
    onCloseWorkspaceMenu();
    onStatusChange(t('navigation.clipboard.readingWorkspace', target.workspaceId));
    void onCopyWorkspaceInformation(target.workspaceId)
      .then(() => {
        onStatusChange(t('navigation.clipboard.workspaceCopied', target.workspaceId));
      })
      .catch((error: unknown) => {
        if (isErrorReported(error)) return;
        const message = errorMessage(error);
        onError(t('navigation.clipboard.workspaceFailed', target.workspaceId, message));
      });
  };

  return (
    <>
      {sessionMenu ? (
        <AnchoredOverlay
          open
          point={sessionMenu}
          placement="bottom-start"
          offset={2}
          onClose={onCloseSessionMenu}
        >
        <div
          className="agent-sessions-session-menu"
          role="menu"
          onPointerDown={(event) => event.stopPropagation()}
        >
          <button type="button" role="menuitem" disabled={!canCreateChildSession} onClick={() => {
            onCloseSessionMenu();
            onCreateCatalogSession(sessionMenu.workspaceId, sessionMenu.title || sessionMenu.sessionId, sessionMenu.sessionId);
          }}>
            <span className="codicon codicon-new-session agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.sessions.newChild')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              const target = sessionMenu;
              onCloseSessionMenu();
              onRequestCreateSessionFolder(
                target.workspaceId,
                target.sessionId,
                target.title || target.sessionId,
              );
            }}
          >
            <span className="codicon codicon-new-folder agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.folder.newSessionFolder')}</span>
          </button>
          <button type="button" role="menuitem" title={t('navigation.clipboard.copySessionIdHint')} onClick={handleCopySessionId}>
            <span className="codicon codicon-copy agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.clipboard.copyId')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            title={t('navigation.clipboard.copySessionHint')}
            onClick={handleCopySessionInformation}
          >
            <span className="codicon codicon-info agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.clipboard.copySession')}</span>
          </button>
          <button type="button" role="menuitem" title={t('navigation.clipboard.bindSessionHint')} onClick={handleBindClipboardSession}>
            <span className="codicon codicon-clippy agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.sessions.bindChild')}</span>
          </button>
          {onBindChannel ? <button type="button" role="menuitem" onClick={() => {
            const target = sessionMenu;
            onCloseSessionMenu();
            void onBindChannel(target.workspaceId, target.sessionId).catch((cause: unknown) => {
              if (!isErrorReported(cause)) onError(errorMessage(cause));
            });
          }}>
            <span className="codicon codicon-link agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('channels.bind')}</span>
          </button> : null}
          <button
            type="button"
            role="menuitem"
            title={t('navigation.fork.createHint')}
            onClick={handleForkSessionContext}
          >
            <span className="codicon codicon-git-branch agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.fork.fromContext')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              const target = sessionMenu;
              onCloseSessionMenu();
              onRenameSession(target.sessionId, target.title, target.workspaceId);
            }}
          >
            <span className="codicon codicon-edit agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.rename')}</span>
          </button>
          {onSuggestSessionName ? <button type="button" role="menuitem" onClick={() => {
            const target = sessionMenu;
            onCloseSessionMenu();
            onSuggestSessionName(target.sessionId, target.title, target.workspaceId);
          }}>
            <span className="codicon codicon-sparkle agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.sessions.suggestName')}</span>
          </button> : null}
          {sessionMenu.parentSessionId ? (
            <button
              type="button"
              role="menuitem"
              onClick={() => {
                const target = sessionMenu;
                onCloseSessionMenu();
                onUnbindSession(target.sessionId, target.workspaceId);
              }}
            >
              <span className="codicon codicon-debug-disconnect agent-sessions-menu-item-icon" aria-hidden="true" />
                <span className="agent-sessions-menu-item-label">{t('navigation.sessions.unbindParent')}</span>
            </button>
          ) : null}
          {onArchiveSession ? <button type="button" role="menuitem" onClick={() => {
            const { workspaceId, sessionId } = sessionMenu;
            onCloseSessionMenu();
            void onArchiveSession(workspaceId, sessionId).catch(cause => {
              if (!isErrorReported(cause)) onError(errorMessage(cause));
            });
          }}><span className="codicon codicon-archive agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('thread.archive.archiveSession')}</span></button> : null}
          <button
            type="button"
            role="menuitem"
            className="danger agent-sessions-menu-item-separated"
            onClick={() => {
              const target = sessionMenu;
              onCloseSessionMenu();
              onDeleteSession(target.sessionId, target.title, target.workspaceId);
            }}
          >
            <span className="codicon codicon-trash agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.sessions.delete')}</span>
          </button>
        </div>
        </AnchoredOverlay>
      ) : null}
      {workspaceMenu ? (
        <AnchoredOverlay
          open
          point={workspaceMenu}
          placement="bottom-start"
          offset={2}
          onClose={onCloseWorkspaceMenu}
        >
        <div
          className="agent-sessions-session-menu agent-sessions-workspace-menu"
          role="menu"
          onPointerDown={(event) => event.stopPropagation()}
        >
          <button type="button" role="menuitem" onClick={() => {
            const target = workspaceMenu;
            onCloseWorkspaceMenu();
            void onOpenWorkspaceDetails(target.workspaceId).catch((error: unknown) => {
              if (!isErrorReported(error)) onError(t('gateway.workspaceDetails.openFailed', target.workspaceId, errorMessage(error)));
            });
          }}>
            <span className="codicon codicon-info agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('gateway.workspaceDetails.title')}</span>
          </button>
          {onOpenArchivedSessions ? <button type="button" role="menuitem"
            onClick={() => { onCloseWorkspaceMenu(); onOpenArchivedSessions(workspaceMenu.workspaceId, workspaceMenu.gatewayConnectionId); }}>
            <span className="codicon codicon-archive agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('thread.archive.sessions')}</span>
          </button> : null}
          {workspaceMenu.isDefault || (workspaceMenu.canSetDefault && onSetDefaultWorkspace) ? (
            <TooltipButton
              type="button"
              role="menuitem"
              aria-disabled={workspaceMenu.isDefault || undefined}
              tooltip={workspaceMenu.isDefault ? t('navigation.workspace.defaultCurrent') : undefined}
              onClick={workspaceMenu.isDefault || !onSetDefaultWorkspace ? undefined : () => {
                const { workspaceId } = workspaceMenu;
                onCloseWorkspaceMenu();
                void onSetDefaultWorkspace(workspaceId).catch((error: unknown) => {
                  if (!isErrorReported(error)) onError(errorMessage(error));
                });
              }}
            >
              <span className="codicon codicon-home agent-sessions-menu-item-icon" aria-hidden="true" />
              <span className="agent-sessions-menu-item-label">{t('navigation.workspace.setDefault')}</span>
            </TooltipButton>
          ) : null}
          {workspaceMenu.canMigrate && onMigrateWorkspace ? (
            <button type="button" role="menuitem" onClick={() => {
              onCloseWorkspaceMenu();
              onMigrateWorkspace(workspaceMenu.workspaceId);
            }}>
              <span className="codicon codicon-folder-opened agent-sessions-menu-item-icon" aria-hidden="true" />
              <span className="agent-sessions-menu-item-label">{t('navigation.sessionCopy.menu')}</span>
            </button>
          ) : null}
          {workspaceMenu.canManageBackend ? (
            <button type="button" role="menuitem" onClick={() => {
              const { workspaceId } = workspaceMenu;
              onCloseWorkspaceMenu();
              void onManageBackend(workspaceId).catch((error: unknown) => {
                if (!isErrorReported(error)) onError(t('navigation.workspace.manageBackendFailed', workspaceId, errorMessage(error)));
              });
            }}>
              <span className="codicon codicon-pulse agent-sessions-menu-item-icon" aria-hidden="true" />
              <span className="agent-sessions-menu-item-label">{t('navigation.workspace.manageBackend')}</span>
            </button>
          ) : null}
          <button
            type="button"
            role="menuitem"
            disabled={workspaceMenu.status === "offline"}
            onClick={() => {
              const target = workspaceMenu;
              onCloseWorkspaceMenu();
              onCreateCatalogSession(target.workspaceId, target.name);
            }}
          >
            <span className="codicon codicon-comment-add agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.sessions.new')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            disabled={workspaceMenu.status === "offline"}
            onClick={() => {
              const target = workspaceMenu;
              onCloseWorkspaceMenu();
              onRequestCreateSessionFolder(target.workspaceId, null, target.name);
            }}
          >
            <span className="codicon codicon-new-folder agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.folder.newSessionFolder')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              const target = workspaceMenu;
              onCloseWorkspaceMenu();
              onRenameWorkspace(target.workspaceId);
            }}
          >
            <span className="codicon codicon-edit agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.rename')}</span>
          </button>
          <button
            type="button"
            role="menuitem"
            title={t('navigation.clipboard.copyWorkspaceHint')}
            onClick={handleCopyWorkspaceInformation}
          >
            <span className="codicon codicon-info agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.clipboard.copyWorkspace')}</span>
          </button>
          <TooltipButton
            type="button"
            role="menuitem"
            className="danger agent-sessions-menu-item-separated"
            aria-disabled={!workspaceMenu.removable || undefined}
            tooltip={workspaceMenu.removable ? undefined
              : t(workspaceMenu.isDefault ? 'navigation.workspace.defaultCannotDelete' : 'navigation.workspace.cannotRemove')}
            onClick={workspaceMenu.removable ? () => {
              onCloseWorkspaceMenu();
              onRemoveWorkspace(workspaceMenu.workspaceId, workspaceMenu.name);
            } : undefined}
          >
            <span className="codicon codicon-trash agent-sessions-menu-item-icon" aria-hidden="true" />
            <span className="agent-sessions-menu-item-label">{t('navigation.workspace.delete')}</span>
          </TooltipButton>
        </div>
        </AnchoredOverlay>
      ) : null}
    </>
  );
}
