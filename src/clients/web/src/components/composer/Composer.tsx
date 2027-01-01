import type { ThreadExecutionControlDTO } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import { t } from "../../../../shared/core/i18n/index.js";
import React, { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from "react";
import { DEFAULT_BACKEND_PORT } from "../../api";
import { fileTransferClientId } from "../../api/workspaceFileTransfers";
import type { ChatTurnHandlers } from "../chat/turn/types";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError, queryMessageSubmission } from "../../api/session/sessionMessages";
import { useAttachmentUpload } from "../../hooks/composer/useAttachmentUpload";
import { useComposerState } from "../../hooks/app/appContext";
import { useComposerSlashCommands } from "../../hooks/composer/useComposerSlashCommands";
import { useComposerDraft } from "../../hooks/composer/useComposerDraft";
import { useComposerPrediction } from "../../hooks/composer/useComposerPrediction";
import { useComposerInputHistory, type ComposerEditorController } from "../../hooks/composer/useComposerInputHistory";
import { useSkillUntrackCommand } from "../../hooks/composer/useSkillUntrackCommand";
import { useExecutionControls } from "../../hooks/composer/useExecutionControls";
import {
  composerDraftScopeKey,
  composerDraftExceedsLimit,
  EMPTY_COMPOSER_DRAFT, waitForComposerAttachments,
  type ComposerInputEntry,
} from "../../state/composerDrafts/storage";
import { VIEW_OPTIONS } from "../../state/contentViews";
import { sessionScopeKey } from "../../state/session/sessionScope";
import {
  firstEnabledSlashCommandIndex,
  nextEnabledSlashCommandIndex,
  type SlashCommandOption,
} from "../../state/slashCommands";
import type { ConversationContentView } from "../../types/frontend";
import type { ComposerAdmissionDelivery, Message } from "../../types/backend";
import { attachmentsFromMessage, composerAttachmentInput, type ComposerAttachment } from "../../state/composerDrafts/attachments";
import { VoiceStatus } from "./ComposerVoice";
import { useComposerVoice } from "../../hooks/composer/useComposerVoice";
import type { VoicePreferences } from "../../hooks/composer/voiceMedia";
import ComposerActionButtons from "./ComposerActionButtons";
import { useComposerSelection } from "./ComposerSelectionControls";
import ComposerInput from "./ComposerInput";
import MessageSubmissionRecovery from "./MessageSubmissionRecovery";
import ComposerSuggestionMenu from "./ComposerSuggestionMenu";
import { messageSkills, type ComposerSkill } from "../../api/composerReferences";
import { ComposerSkillChips, composerReferenceAt, useComposerReferences } from "./ComposerReferences";
import ComposerViewControl from "./ComposerViewControl";
import SessionNameDialog from "../overlays/SessionNameDialog";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";
import PendingAttachmentBadge from "../chat/pending/PendingAttachmentBadge";
import { useWarmConfirm } from "../shell/WarmConfirmProvider";
import {
  GOAL_STATUS_LABELS,
  goalCanResume,
  goalEditStatus,
  goalNeedsReplacementConfirmation,
  parseGoalSlashAction,
} from "../../state/sessionGoal";
import { errorMessage } from "../../utils/errorMessage";
import ThreadStatusBar, { type ThreadStatusBarProps } from "./ThreadStatusBar";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { latestThreadExecution, queuedThreadMessages, threadExecutionNotice, type ThreadSystemNotice } from "../../state/threadStatus";
import { observedSubmissions } from "../../state/messageSubmissions/projection";

const appleKeyboard = typeof navigator !== "undefined" && /^(Mac|iPad|iPhone)/.test(navigator.platform);
const caretAtEnd = (element: HTMLTextAreaElement) =>
  element.selectionStart === element.value.length && element.selectionEnd === element.value.length;


interface ComposerUserPreferences {
  voice?: { read: () => VoicePreferences; reveal: () => void; report: (message: string) => void };
  defaultStopAction: "pause" | "interrupt";
  defaultEnterAction: "queue" | "steer";
  setDefaultStopAction: (action: "pause" | "interrupt") => void;
  setDefaultEnterAction: (action: "queue" | "steer") => void;
}

export const ComposerUserPreferencesContext = React.createContext<ComposerUserPreferences | undefined>(undefined);

function Composer({ threadId, onControlChange, onDraftReady, onReplayTurn, status, accessDenied, historyReadBlocked,
  predictionEvent, tabMovesFocus }: Pick<ChatTurnHandlers, "onReplayTurn"> & {
  accessDenied?: boolean; threadId?: string; onDraftReady?: (controller: ComposerEditorController | undefined) => void;
  onControlChange?: (control: ThreadExecutionControlDTO | null) => void;
  historyReadBlocked?: boolean;
  predictionEvent?: string;
  tabMovesFocus?: () => boolean;
  status?: Omit<ThreadStatusBarProps, "submission" | "syncIssues" | "activeJobId" | "queueEditAction" | "revealQueueOperationId"> }) {
  const readOnly = status?.availability?.kind === "archived";
  const reportDiagnostic = useContext(ComposerDiagnosticsContext);
  const preferences = useContext(ComposerUserPreferencesContext);
  const {
    state,
    onManageConfiguration,
    setStatus,
    sendMessage,
    threadWrite,
    compactSession,
    refreshGoal,
    updateGoal,
    clearGoal,
    switchContentView,
    createSession,
    renameSession,
    getLatestAssistantContent,
    refreshTurnHistory,
  } =
    useComposerState();
  const backendBlocked = threadWrite?.reason != null;
  const submitBlocked = threadWrite?.submitReason != null;
  const [composerFailure, setComposerFailure] = useState<{ scope: string | null; message: string }>();
  const [sendFailure, setSendFailure] = useState<{ scope: string | null; notice: ThreadSystemNotice }>();
  const [queueReveal, setQueueReveal] = useState<{ scope: string | null; operationId: string }>();
  const sendFailureSequence = useRef(0);
  const [composerNotice, setComposerFeedback] = useState<{ scope: string | null; notice: ThreadSystemNotice }>();
  const feedbackSequence = useRef(0);
  const [viewMenuOpen, setViewMenuOpen] = useState(false);
  const [slashCommandIndex, setSlashCommandIndex] = useState(0);
  const [dismissedSlashDraft, setDismissedSlashDraft] = useState<string | null>(null);
  const [renameDialogOpen, setRenameDialogOpen] = useState(false);
  const [renameDialogSubmitting, setRenameDialogSubmitting] = useState(false);
  const [renameDialogError, setRenameDialogError] = useState<string | null>(null);
  const confirm = useWarmConfirm();
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const viewMenuRef = useRef<HTMLDivElement | null>(null);
  // 按输入身份禁止重复发送，生成期间仍可提交新的草稿版本。
  const sending = useRef(new Map<string, string>());
  const [startingSubmissionId, setStartingSubmissionId] = useState<string>();
  const currentSessionId = state.currentSession?.session_id ?? null;
  const currentWorkspaceId =
    state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId;
  const sessionKey = currentSessionId && currentWorkspaceId
    ? sessionScopeKey(currentWorkspaceId, currentSessionId) : currentSessionId;
  const selectedThreadId = threadId ?? state.currentSession?.thread_id;
  const currentThreadScopeKey = selectedThreadId === undefined ? sessionKey
    : JSON.stringify([currentWorkspaceId, currentSessionId, selectedThreadId]);
  // 迟到的操作结果和失败回填只归发起时的 Thread。
  const currentScopeKeyRef = useRef(currentThreadScopeKey);
  currentScopeKeyRef.current = currentThreadScopeKey;
  const setComposerError = useCallback((message: string) => {
    if (currentScopeKeyRef.current !== currentThreadScopeKey) return;
    setComposerFailure(message ? { scope: currentThreadScopeKey, message } : undefined);
  }, [currentThreadScopeKey]);
  const currentComposerFailure = composerFailure?.scope === currentThreadScopeKey ? composerFailure : undefined;
  const draftScopeKey = composerDraftScopeKey(currentWorkspaceId, currentSessionId, state.browserViewScope, threadId);
  const draft = useComposerDraft(draftScopeKey, setComposerError);
  const observedConversations = accessDenied ? undefined : status?.conversations;
  const received = useMemo(() => observedSubmissions(observedConversations, currentSessionId, selectedThreadId),
    [observedConversations, currentSessionId, selectedThreadId]);
  const onInputOpen = useRef<(text: string) => void>(() => {});
  const inputHistory = useComposerInputHistory({ port: state.apiPort ?? DEFAULT_BACKEND_PORT,
    workspaceId: currentWorkspaceId, sessionId: currentSessionId, threadId: selectedThreadId, scope: draftScopeKey,
    enabled: Boolean(draft.ready && selectedThreadId && !readOnly && !accessDenied && !historyReadBlocked
      && (status?.active ?? true)),
    draftText: draft.value.content, draftCaret: draft.value.caret, onSaveCaret: draft.setCaret, textarea: textareaRef, onOpen: text => onInputOpen.current(text), onError: setComposerError });
  const entry = inputHistory.selected;
  const entrySubmission = entry && sending.current.get(JSON.stringify([draftScopeKey, entry.id]));
  const confirmedEntry = entry?.operationId && received.has(entry.operationId)
    && (entry.state === "submitting" || entrySubmission === entry.operationId) ? entry.id : undefined;
  useLayoutEffect(() => {
    if (confirmedEntry) inputHistory.leave(confirmedEntry);
  }, [confirmedEntry, inputHistory.leave]);
  const draftSubmission = inputHistory.submissionForDraft(draft.value.revision);
  const confirmedDraft = draftSubmission && (draftSubmission.messageId
    || draftSubmission.operationId && received.has(draftSubmission.operationId));
  const acceptedDraftRevision = confirmedDraft ? draft.value.revision : undefined;
  const visibleDraft = acceptedDraftRevision ? EMPTY_COMPOSER_DRAFT : draft.value;
  const pendingDraft = draftSubmission?.state === "submitting";
  const selectionLocked = entry?.state === "queued" || entry?.state === "submitting" || entry?.state === "waiting_attachments"
    || Boolean(entrySubmission);
  const input = entry?.content ?? visibleDraft.content;
  const attachments = entry?.attachments ?? visibleDraft.attachments;
  const skills = entry?.skills ?? visibleDraft.skills;
  const setInput: Dispatch<SetStateAction<string>> = action => {
    if (entry) {
      inputHistory.edit(entry.id, current => ({ ...current, state: current.state === "recent" ? "editing" : current.state,
        content: typeof action === "function" ? action(current.content) : action }));
    } else {
      const revision = crypto.randomUUID();
      void draft.edit(current => ({ ...current, revision,
        content: typeof action === "function" ? action(current.content) : action }), acceptedDraftRevision).catch(() => {});
    }
  };
  const setAttachments: Dispatch<SetStateAction<ComposerAttachment[]>> = action => {
    if (entry) {
      inputHistory.edit(entry.id, current => ({ ...current, state: current.state === "recent" ? "editing" : current.state,
        attachments: typeof action === "function" ? action(current.attachments) : action }));
    } else {
      const revision = crypto.randomUUID();
      void draft.edit(current => ({ ...current, revision,
        attachments: typeof action === "function" ? action(current.attachments) : action }), acceptedDraftRevision).catch(() => {});
    }
  };
  const setSkills: Dispatch<SetStateAction<ComposerSkill[]>> = action => {
    if (entry) {
      inputHistory.edit(entry.id, current => ({ ...current, state: current.state === "recent" ? "editing" : current.state,
        skills: typeof action === "function" ? action(current.skills) : action }));
    } else {
      const revision = crypto.randomUUID();
      void draft.edit(current => ({ ...current, revision,
        skills: typeof action === "function" ? action(current.skills) : action }), acceptedDraftRevision).catch(() => {});
    }
  };
  const setComposerNotice = useCallback((message: string, kind: "feedback" | "compaction" = "feedback") => {
    if (currentScopeKeyRef.current !== currentThreadScopeKey) return;
    setComposerFeedback(message ? { scope: currentThreadScopeKey,
      notice: { id: `composer:${++feedbackSequence.current}`, kind, message } } : undefined);
  }, [currentThreadScopeKey]);
  const attachmentClientId = inputHistory.waitingAttachments.length ? fileTransferClientId() : undefined;
  const waitingInputs = inputHistory.waitingAttachments.filter(item => item.waitingClientId === attachmentClientId);
  const attachmentUpload = useAttachmentUpload({
    apiPort: state.apiPort ?? DEFAULT_BACKEND_PORT,
    sessionId: currentSessionId, workspaceId: currentWorkspaceId, threadId: selectedThreadId,
    attachments, setAttachments, inputId: JSON.stringify([entry?.id, ...waitingInputs.map(item => item.id)]),
    waitingAttachments: waitingInputs.flatMap(item => item.attachments),
    updateWaitingAttachments: (fileId, update) => {
      void inputHistory.changeEntries(entries => entries.map(item => item.state === "waiting_attachments"
        && item.waitingClientId === attachmentClientId && item.attachments.some(file => file.file_id === fileId)
        ? { ...item, attachments: item.attachments.map(file => file.file_id === fileId ? update(file) : file) } : item))
        .catch(() => {});
    },
    setError: setComposerError, reportDiagnostic, requireWrite: threadWrite?.require,
  });
  const attachFiles = (files: File[]) => {
    setComposerNotice("");
    if (!draft.ready) { setComposerError(t("composer.draft.restoring")); return; }
    attachmentUpload.addFiles(files);
  };
  const previousSessionIdRef = useRef<string | null>(currentThreadScopeKey);
  const visibleGoal = state.currentGoalSessionId === currentSessionId
    ? state.currentGoal
    : null;
  useEffect(() => { if (currentComposerFailure) reportDiagnostic(currentComposerFailure.message); }, [reportDiagnostic, currentComposerFailure]);

  const hasContent = input.trim().length > 0
    || attachments.length > 0;
  const queueEditUnavailable = !draft.ready || !inputHistory.ready
    ? t("composer.draft.restoring") : undefined;
  const selection = useComposerSelection({
    workspaceId: currentWorkspaceId, sessionId: currentSessionId,
    threadId: selectedThreadId, setError: setComposerError, backendBlocked,
  });
  const { setAgentMenuOpen } = selection;
  useEffect(() => {
    if (!backendBlocked) return;
    setViewMenuOpen(false);
    setAgentMenuOpen(false);
    setRenameDialogOpen(false);
  }, [backendBlocked, setAgentMenuOpen]);
  const defaultStopAction = preferences?.defaultStopAction ?? "pause";
  const defaultEnterAction = preferences?.defaultEnterAction ?? "queue";
  const currentView =
    VIEW_OPTIONS.find((option) => option.id === state.contentView) ??
    VIEW_OPTIONS[0];
  const executionControls = useExecutionControls({
    apiPort: state.apiPort ?? DEFAULT_BACKEND_PORT, workspaceId: currentWorkspaceId,
    sessionId: currentSessionId, threadId: threadId ?? state.currentSession?.thread_id ?? null,
    active: (status?.active ?? true) && !accessDenied && !historyReadBlocked, requireWrite: threadWrite?.require,
  });
  const control = executionControls.snapshot;
  useLayoutEffect(() => { onControlChange?.(control); }, [control, onControlChange]);
  const hasActiveJob = Boolean(control?.job_id);
  const pausedTurn = control?.execution_id && control.pause_id
    ? observedConversations?.find(item => item.executionId === control.execution_id) : undefined;
  const pauseText = pauseDescription(control, pausedTurn);
  useEffect(() => { if (executionControls.command) reportDiagnostic(executionControls.command.message); }, [executionControls.command, reportDiagnostic]);
  const refreshExecutionControls = () => {
    if (!backendBlocked) void executionControls.refresh();
  };

  useEffect(() => {
    if (previousSessionIdRef.current === currentThreadScopeKey) {
      return;
    }
    previousSessionIdRef.current = currentThreadScopeKey;
    setComposerError("");
    setComposerNotice("");
    setSendFailure(undefined);
    setViewMenuOpen(false);
    setSlashCommandIndex(0);
    setDismissedSlashDraft(null);
    setRenameDialogOpen(false);
    setRenameDialogError(null);
    setRenameDialogSubmitting(false);
  }, [currentThreadScopeKey, setComposerError, setComposerNotice]);

  const renameCurrentSession = (inlineTitle: string) => {
    const session = state.currentSession;
    if (!session) {
      setComposerError(t("composer.noSessionToName"));
      return;
    }

    const title = inlineTitle.trim();
    if (!title) {
      setRenameDialogError(null);
      setRenameDialogOpen(true);
      return;
    }

    void renameSession(session.session_id, title)
      .then(() => {
        setComposerNotice(t("composer.renamed", title));
      })
      .catch((error: unknown) => {
        setComposerError(
          t("composer.renameFailed", errorMessage(error)),
        );
      });
  };

  const submitRenameDialog = (title: string) => {
    if (backendBlocked) return;
    const session = state.currentSession;
    if (!session) {
      setRenameDialogError(t("composer.noSessionToName"));
      return;
    }

    setRenameDialogSubmitting(true);
    setRenameDialogError(null);
    void renameSession(session.session_id, title)
      .then(() => {
        setRenameDialogOpen(false);
        setComposerNotice(t("composer.renamed", title));
      })
      .catch((error: unknown) => {
        setRenameDialogError(
          errorMessage(error),
        );
      })
      .finally(() => {
        setRenameDialogSubmitting(false);
      });
  };

  const closeRenameDialog = () => {
    if (renameDialogSubmitting) {
      return;
    }
    setRenameDialogOpen(false);
    setRenameDialogError(null);
  };

  const runGoalMutation = async (
    operation: () => Promise<unknown>,
    successMessage: string,
  ) => {
    await operation();
    setComposerNotice(successMessage);
  };

  const createGoal = async (objective: string) => {
    if (visibleGoal && goalNeedsReplacementConfirmation(visibleGoal.status)) {
      const confirmed = await confirm({
        title: t("composer.replaceGoal"),
        message: t("composer.replaceGoalDetail", visibleGoal.objective),
        confirmText: t("composer.replaceGoalConfirm"),
        danger: true,
      });
      if (!confirmed) {
        setComposerNotice(t("composer.goalKept"));
        return;
      }
    }

    let targetSession = state.currentSession;
    const targetWorkspaceId = currentWorkspaceId;
    if (!targetSession) {
      targetSession = await createSession(objective.slice(0, 80), targetWorkspaceId ?? undefined);
    }
    const targetThreadId = targetSession.thread_id;
    if (!targetThreadId) throw new Error("Goal 目标会话缺少 main Thread 身份");
    await runGoalMutation(
      () => updateGoal(
        {
          objective, status: "active", replace: true,
          expected_control_revision: targetSession.session_id === state.currentSession?.session_id
            ? state.currentGoalControlRevision : 0,
        },
        { sessionId: targetSession.session_id, threadId: targetThreadId, workspaceId: targetWorkspaceId },
      ),
      t("composer.goalStarted"),
    );
  };

  const pauseGoal = async () => {
    if (!visibleGoal || visibleGoal.status !== "active") {
      throw new Error(t("composer.goalPauseInvalid"));
    }
    await runGoalMutation(() => updateGoal({ status: "paused", expected_control_revision: visibleGoal.control_revision }), t("composer.goalPaused"));
  };

  const resumeGoal = async () => {
    if (!visibleGoal || !goalCanResume(visibleGoal.status)) {
      throw new Error(t("composer.goalResumeInvalid"));
    }
    await runGoalMutation(() => updateGoal({ status: "active", expected_control_revision: visibleGoal.control_revision }), t("composer.goalResumed"));
  };

  const clearCurrentGoal = async () => {
    if (!visibleGoal) {
      throw new Error(t("composer.goalMissing"));
    }
    await runGoalMutation(() => clearGoal({
      sessionId: visibleGoal.session_id, threadId: visibleGoal.thread_id,
      workspaceId: currentWorkspaceId,
    }, visibleGoal.control_revision), t("composer.goalCleared"));
  };

  const runGoalCommand = (args: string) => {
    const action = parseGoalSlashAction(args);
    const command = async () => {
      switch (action.kind) {
        case "show": {
          if (!state.currentSession) {
            setComposerNotice(t("composer.newGoalHint"));
            return;
          }
          const goal = await refreshGoal();
          setComposerNotice(goal
            ? t("composer.goalSummary", GOAL_STATUS_LABELS[goal.status], goal.objective)
            : t("composer.goalHint"));
          return;
        }
        case "invalid-edit":
          throw new Error(t("composer.goalEditUsage"));
        case "edit":
          if (!visibleGoal) {
            throw new Error(t("composer.goalNotEditable"));
          }
          await runGoalMutation(
            () => updateGoal({
              objective: action.objective,
              status: goalEditStatus(visibleGoal.status),
              expected_control_revision: visibleGoal.control_revision,
            }),
            t("composer.goalUpdated"),
          );
          return;
        case "pause":
          await pauseGoal();
          return;
        case "resume":
          await resumeGoal();
          return;
        case "clear":
          await clearCurrentGoal();
          return;
        case "create":
          await createGoal(action.objective);
      }
    };
    void command().catch((error: unknown) => {
      setComposerError(
        t("composer.goalCommandFailed", errorMessage(error)),
      );
    });
  };

  const runSkillUntrackCommand = useSkillUntrackCommand({
    state,
    sessionId: currentSessionId,
    workspaceId: currentWorkspaceId,
    scopeKey: currentThreadScopeKey,
    setNotice: setComposerNotice,
    setError: setComposerError,
  });

  const {
    slashQuery,
    matchingSlashCommands,
    slashInput,
    runSlashCommand,
    submitSlashInput,
  } = useComposerSlashCommands({
    input,
    currentSession: state.currentSession,
    compactLoading: state.compactLoading,
    getLatestAssistantContent,
    setInput,
    clearAttachments: () => {
      attachmentUpload.clear();
      if (skills.length) setSkills([]);
    },
    setComposerError,
    setComposerNotice,
    setAgentMenuOpen,
    setViewMenuOpen,
    setStatus,
    createSession: async (title) => {
      await createSession(title);
    },
    renameCurrentSession,
    switchContentView,
    compactSession,
    runGoalCommand,
    runSkillUntrackCommand,
  });

  const slashMenuQuery = backendBlocked || selectionLocked || dismissedSlashDraft === input ? null : slashQuery;
  const references = useComposerReferences({ port: state.apiPort ?? DEFAULT_BACKEND_PORT, workspace: currentWorkspaceId,
    scope: draftScopeKey, text: input, setText: setInput, skills, setSkills, anchorRef: textareaRef,
    disabled: backendBlocked || selectionLocked || Boolean(slashInput) });
  const [predictionFocus, setPredictionFocus] = useState(false);
  const [composing, setComposing] = useState(false);
  const [atEnd, setAtEnd] = useState(true);
  useLayoutEffect(() => {
    const element = textareaRef.current;
    if (!element) return;
    const update = () => setAtEnd(caretAtEnd(element));
    // Workbench 的 ShadowRoot 中，React 的委托 onSelect 不一定能定位真实焦点。
    element.addEventListener("selectionchange", update);
    element.addEventListener("select", update);
    return () => {
      element.removeEventListener("selectionchange", update);
      element.removeEventListener("select", update);
    };
  }, []);
  const prediction = useComposerPrediction({
    eventId: predictionEvent, port: state.apiPort ?? DEFAULT_BACKEND_PORT,
    workspace: currentWorkspaceId, session: currentSessionId, thread: selectedThreadId,
    owner: JSON.stringify([draftScopeKey, state.threadSelection?.revision]),
    eligible: Boolean(!readOnly && !accessDenied && !historyReadBlocked
      && !backendBlocked && !submitBlocked && (status?.active ?? true)),
    editing: draft.ready && inputHistory.ready && predictionFocus && atEnd && !composing && !entry && !pendingDraft
      && !attachments.length && !skills.length && !slashInput
      && !composerReferenceAt(input, input.length, input.length),
    input: textareaRef, draft: input, revision: visibleDraft.revision, onError: reportDiagnostic,
  });
  const configureVoice = onManageConfiguration ? () => onManageConfiguration("voice", "") : undefined;
  const writable = draft.ready && !entry && !pendingDraft && !composing && !backendBlocked && !readOnly && !accessDenied;
  const voice = useComposerVoice(preferences?.voice && currentWorkspaceId && currentSessionId && selectedThreadId ? {
    target: { port: state.apiPort ?? DEFAULT_BACKEND_PORT, workspace: currentWorkspaceId, session: currentSessionId, thread: selectedThreadId },
    title: [state.currentSession?.title, selectedThreadId].filter(Boolean).join(" · "),
    input: textareaRef, revision: visibleDraft.revision, writable, active: status?.active ?? true,
    blocked: backendBlocked || submitBlocked, revoked: Boolean(readOnly || accessDenied), preferences: preferences.voice.read,
    reveal: preferences.voice.reveal, report: preferences.voice.report, reportDiagnostic,
    confirm: () => confirm({ title: t("voice.composer.call"), message: t("voice.composer.consent"), confirmText: t("voice.composer.start") }),
    insert: async (text, start, end) => {
      const revision = crypto.randomUUID();
      const caret = start + text.length;
      const content = input.slice(0, start) + text + input.slice(end);
      if (composerDraftExceedsLimit(content)) throw new Error(t("composer.draft.tooLong"));
      let applied = false;
      await draft.edit(current => {
        applied = current.revision === visibleDraft.revision && current.content === input;
        return applied ? { ...current, content, revision, caret: [caret, caret] } : current;
      }, acceptedDraftRevision);
      const element = textareaRef.current;
      if (applied && element && element.value === content && currentScopeKeyRef.current === currentThreadScopeKey) {
        element.focus({ preventScroll: true });
        element.setSelectionRange(caret, caret);
      }
      return applied;
    },
  } : undefined);
  const acceptPrediction = () => {
    const suffix = prediction.suggestion;
    const element = textareaRef.current;
    if (!suffix || composing || !element || element.value !== input || !caretAtEnd(element)) return;
    const expected = visibleDraft.revision;
    const revision = crypto.randomUUID();
    prediction.dismiss(revision);
    const content = input + suffix;
    void draft.edit(current => current.revision === expected && current.content === input
      && !current.attachments.length && !current.skills.length
      ? { ...current, revision, content, caret: [content.length, content.length] } : current,
    acceptedDraftRevision).catch(() => {});
  };
  onInputOpen.current = text => {
    references.reset();
    setDismissedSlashDraft(text);
    setComposerError("");
  };
  const appendDraft = draft.append;
  const appendInput = inputHistory.append;
  const selectedInputId = entry?.id;
  const editor = useMemo<ComposerEditorController | undefined>(() => readOnly || !appendDraft ? undefined : {
    append: selectedInputId ? (text, skill) => appendInput(selectedInputId, text, skill)
      : (text, skill) => appendDraft(text, skill, acceptedDraftRevision),
    recallRecent: inputHistory.recallRecent,
  }, [appendDraft, appendInput, selectedInputId, acceptedDraftRevision, Boolean(readOnly), inputHistory.recallRecent]);
  useEffect(() => {
    onDraftReady?.(editor);
    return () => onDraftReady?.(undefined);
  }, [onDraftReady, editor]);
  const highlightedSlashCommand = slashMenuQuery === null ? undefined : matchingSlashCommands[slashCommandIndex];
  const slashMenuSelection = highlightedSlashCommand?.disabled ? undefined : highlightedSlashCommand;
  const hintedSlashCommand = slashMenuSelection ?? slashInput?.command;
  const slashHint = slashMenuSelection?.acceptsArgs
    ? t("composer.slash.selectHint", slashMenuSelection.command)
    : hintedSlashCommand && !hintedSlashCommand.disabled
      ? t("composer.slash.executeHint", hintedSlashCommand.command)
      : slashInput?.command?.disabled
        ? t("slash.unavailable", slashInput.command.command)
        : t("composer.slash.missing");
  const completeSlashCommand = (command: SlashCommandOption) => {
    const completed = command.acceptsArgs ? `${command.command} ` : command.command;
    setInput(completed);
    setDismissedSlashDraft(completed);
  };
  const selectSlashCommand = (command: SlashCommandOption) => {
    if (command.acceptsArgs) completeSlashCommand(command);
    else runSlashCommand(command);
  };

  useEffect(() => {
    setSlashCommandIndex(firstEnabledSlashCommandIndex(matchingSlashCommands));
  }, [matchingSlashCommands]);

  const { changeEntries } = inputHistory;
  const waitingInput = waitingInputs.find(item => item.attachments.every(file =>
    !file.uploadState && !file.transfer && file.directory_uri));
  const waitingSend = useRef<string>();
  const [waitingSending, setWaitingSending] = useState(false);
  const [waitingFailure, setWaitingFailure] = useState<{ operationId: string; message: string }>();
  const startsIdleThread = useCallback(() => {
    const execution = executionControls.snapshot;
    return (!execution || execution.state === "idle" && !execution.advancement_paused)
      && !sending.current.size && !observedConversations?.some(item => item.pending && item.pendingSubmissionId)
      && !queuedThreadMessages(observedConversations ?? []).length;
  }, [executionControls.snapshot, observedConversations]);
  const showSubmission = useCallback((operationId: string) => {
    setStartingSubmissionId(id => id === operationId ? undefined : id);
  }, []);
  useEffect(() => {
    const operationId = waitingInput?.operationId;
    if (!draft.ready || !inputHistory.ready || !draftScopeKey || !waitingInput?.waitingClientId || !operationId
      || backendBlocked || submitBlocked || selection.blocked || readOnly || accessDenied || historyReadBlocked
      || status?.active === false || waitingSend.current || waitingFailure?.operationId === operationId) return;
    if (startsIdleThread()) setStartingSubmissionId(operationId);
    waitingSend.current = operationId;
    setWaitingSending(true);
    void sendMessage(waitingInput.content, waitingInput.attachments.map(composerAttachmentInput), "after_execution",
      waitingInput.skills.map(skill => skill.id), operationId, draftScopeKey, undefined, waitingInput.waitingClientId).then(receipt => {
      if (receipt?.disposition === "queued") showSubmission(operationId);
    }).catch(error => {
      showSubmission(operationId);
      if (error instanceof MessageSubmissionUnknownError || error instanceof MessageSubmissionRejectedError) return;
      if (currentScopeKeyRef.current === currentThreadScopeKey) setWaitingFailure({ operationId, message: errorMessage(error) });
    }).finally(() => {
      if (waitingSend.current === operationId) waitingSend.current = undefined;
      setWaitingSending(false);
    });
  }, [draft.ready, inputHistory.ready, draftScopeKey, waitingInput, waitingFailure, backendBlocked, submitBlocked,
    selection.blocked, readOnly, accessDenied, historyReadBlocked, status?.active, currentThreadScopeKey, sendMessage, waitingSending,
    startsIdleThread, showSubmission]);

  const withdrawWaitingInput = async (id: string) => {
    let removed: ComposerInputEntry | undefined;
    await changeEntries(entries => {
      removed = entries.find(item => item.id === id && item.state === "waiting_attachments"
        && item.waitingClientId === attachmentClientId);
      return removed ? entries.filter(item => item.id !== id) : entries;
    });
    removed?.attachments.forEach(attachmentUpload.releaseAttachment);
  };
  const queuedOperation = entry?.state === "queued" ? entry.operationId : undefined;
  useEffect(() => {
    if (!queuedOperation || !currentWorkspaceId || !currentSessionId || !selectedThreadId || accessDenied
      || historyReadBlocked) return;
    const controller = new AbortController();
    void queryMessageSubmission(state.apiPort ?? DEFAULT_BACKEND_PORT, {
      workspaceKey: currentWorkspaceId, sessionId: currentSessionId, threadId: selectedThreadId,
    }, queuedOperation, controller.signal).then(({ accepted }) => {
      if (!accepted || accepted.disposition === "queued" || accepted.disposition === "pending_steering" || controller.signal.aborted) return;
      return changeEntries(entries => entries.map(item => item.operationId === queuedOperation && item.state === "queued"
        ? { ...item, state: "recent" } : item));
    }).catch(error => { if (!controller.signal.aborted) setComposerError(errorMessage(error)); });
    return () => controller.abort();
  }, [queuedOperation, currentWorkspaceId, currentSessionId, selectedThreadId, state.apiPort, accessDenied,
    historyReadBlocked, changeEntries, setComposerError, state.currentActiveJobId]);

  const withdrawQueuedMessage = status?.queueActions?.onWithdraw;
  const editQueuedMessage = (message: Message, operationId?: string) => {
    if (!withdrawQueuedMessage || queueEditUnavailable) return Promise.resolve();
    return inputHistory.takeInOrder(async () => {
      if (composerDraftExceedsLimit(message.content)) throw new Error(t("composer.draft.tooLong"));
      const outcomes = await withdrawQueuedMessage([{ messageId: message.message_id, operationId }], true);
      if (outcomes[message.message_id] !== "withdrawn") throw new Error(t("chat.pending.editUnavailable"));
      return {
        id: crypto.randomUUID(), content: message.content, attachments: attachmentsFromMessage(message.attachments ?? []),
        skills: messageSkills(message.metadata), state: "editing", operationId, messageId: message.message_id,
        createdAt: new Date().toISOString(),
      };
    });
  };

  const handleSend = (delivery: ComposerAdmissionDelivery = "after_execution") => {
    if (backendBlocked || selectionLocked) return;
    if (delivery === "start_or_steer_turn" ? Boolean(slashInput) : submitSlashInput()) return;
    if (submitBlocked || selection.blocksSubmit()) return;
    if (!draft.ready || !inputHistory.ready) { setComposerError(t("composer.draft.restoring")); return; }
    const waiting = attachmentUpload.blocksSubmit();
    if (waiting && (delivery === "start_or_steer_turn" || !draftScopeKey || !selectedThreadId)) {
      setComposerError(t("composer.attachments.waitForUpload"));
      return;
    }

    const content = input.trim();
    if (!content && attachments.length === 0) return;
    const revision = entry ? undefined : draft.value.revision;
    if (revision && pendingDraft) return;
    const key = JSON.stringify([draftScopeKey, entry?.id ?? revision]);
    if (sending.current.has(key)) return;
    prediction.close();
    const operationId = `op_${crypto.randomUUID().replaceAll("-", "")}`;
    // 同步保留点击时的队列状态，普通文本等草稿交接后与气泡一起展示。
    const startsThread = !waiting && delivery === "after_execution" && !waitingSend.current && startsIdleThread();
    const reveal = () => React.startTransition(() => {
      if (startsThread) setStartingSubmissionId(operationId);
      setQueueReveal({ scope: currentThreadScopeKey, operationId });
    });
    const revealOnFreeze = !waiting && !attachments.length && draftScopeKey;
    if (!revealOnFreeze) reveal();
    sending.current.set(key, operationId);
    const submitted: ComposerInputEntry = {
      id: entry?.id ?? crypto.randomUUID(), content, attachments, skills, operationId, draftRevision: revision,
      state: "editing", createdAt: new Date().toISOString(),
      previousMessageIds: entry?.messageId
        ? [...entry.previousMessageIds ?? [], entry.messageId].slice(-20) : entry?.previousMessageIds,
    };
    setComposerError("");
    setComposerNotice("");
    setSendFailure(undefined);

    void draft.flush().then(async () => {
      if (waiting && draftScopeKey) {
        await waitForComposerAttachments(draftScopeKey, { ...submitted, waitingClientId: fileTransferClientId() });
        if (entry) inputHistory.leave(entry.id);
        else if (revision) draft.forgetFrozen(revision);
        return;
      }
      return sendMessage(content, attachments.map(composerAttachmentInput), delivery, skills.map(skill => skill.id),
        operationId, draftScopeKey ?? undefined, () => {
          if (revealOnFreeze) reveal();
          if (entry) inputHistory.leave(entry.id);
          else if (revision) draft.forgetFrozen(revision);
        }, draftScopeKey ? submitted : undefined);
    }).then(receipt => {
      // 若回执确认等待、队列镜像还没到，本地冻结输入仍然可见。
      if (receipt?.disposition === "queued") showSubmission(operationId);
    }).catch((error: unknown) => {
      showSubmission(operationId);
      if (error instanceof MessageSubmissionUnknownError || error instanceof MessageSubmissionRejectedError) return;
      if (currentScopeKeyRef.current === currentThreadScopeKey) setSendFailure({ scope: currentThreadScopeKey,
        notice: { id: `send-failure-${++sendFailureSequence.current}`, kind: "submission", message: errorMessage(error) } });
    }).finally(() => { sending.current.delete(key); });
  };

  const handleViewSelect = (view: ConversationContentView) => {
    setViewMenuOpen(false);
    if (!backendBlocked) void switchContentView(view);
  };

  const handleViewMenuKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "Escape") {
      return;
    }
    e.preventDefault();
    setViewMenuOpen(false);
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (references.keyDown(e)) return;
    if (slashMenuQuery !== null && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (e.key === "Escape" || (e.key === "Tab" && e.shiftKey)) {
        e.preventDefault();
        e.stopPropagation();
        setDismissedSlashDraft(input);
        return;
      }
      if (!e.shiftKey && slashMenuSelection) {
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          e.preventDefault();
          const direction = e.key === "ArrowDown" ? 1 : -1;
          setSlashCommandIndex(index =>
            nextEnabledSlashCommandIndex(matchingSlashCommands, index, direction),
          );
          return;
        }
        if (e.key === "Tab" || e.key === "Enter") {
          e.preventDefault();
          e.stopPropagation();
          if (e.key === "Tab") completeSlashCommand(slashMenuSelection);
          else selectSlashCommand(slashMenuSelection);
          return;
        }
      }
    }

    if (inputHistory.navigate(e)) {
      e.preventDefault();
      return;
    }
    if (prediction.suggestion && (e.key === "Escape" || (
      e.key === "Tab" && caretAtEnd(e.currentTarget)
      && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey && !e.repeat && !tabMovesFocus?.()
    ))) {
      e.preventDefault();
      e.stopPropagation();
      if (e.key === "Tab") acceptPrediction();
      else prediction.dismiss();
      return;
    }
    if (e.key !== "Enter") {
      return;
    }

    if (e.shiftKey || e.altKey) return;
    if (e.ctrlKey || e.metaKey) {
      if (appleKeyboard ? !e.metaKey || e.ctrlKey : !e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      if (!e.repeat && hasContent) handleSend("start_or_steer_turn");
      return;
    }

    e.preventDefault();
    if (e.repeat || !hasContent) return;
    handleSend(hasActiveJob && !slashInput && defaultEnterAction === "steer" ? "start_or_steer_turn" : "after_execution");
  };

  return (
    <>
      <footer className="composer">
        {pauseText && <div className="thread-status-row" role="status">{pauseText}</div>}
        <MessageSubmissionRecovery port={state.apiPort ?? DEFAULT_BACKEND_PORT} backendBlocked={submitBlocked} requireWrite={threadWrite?.requireSubmit}
          received={received}
          startingSubmissionId={startingSubmissionId} selectionRevision={state.threadSelection?.revision}
          owner={currentWorkspaceId && currentSessionId && (threadId ?? state.currentSession?.thread_id)
            ? { workspaceKey: currentWorkspaceId, sessionId: currentSessionId, threadId: (threadId ?? state.currentSession!.thread_id)! } : null}
          onAccepted={refreshTurnHistory} render={submission => {
            const conversations = status?.conversations ?? [];
            const failure = (sendFailure?.scope === currentThreadScopeKey ? sendFailure.notice : undefined) ?? submission.rejection;
            const historicalNotice = {
              selected: status?.systemNotices?.selected, onLocate: status?.systemNotices?.onLocate,
              onCloseHistoricalNotice: status?.systemNotices?.onCloseHistoricalNotice,
            };
            const latest = latestThreadExecution(conversations, status?.timeline);
            const latestNotice = latest && threadExecutionNotice(latest);
            const inputMessage = latest?.userMessage;
            const turnId = latest?.turnId;
            const retryExecution = turnId && latestNotice?.recovery && inputMessage && !inputMessage.metadata?.summary && onReplayTurn && !backendBlocked
              && !hasActiveJob && !state.currentActiveJobId ? {
                noticeId: latestNotice.id,
                run: () => onReplayTurn(turnId, "retry_failed"),
              } : undefined;
            const feedback = composerNotice?.scope === currentThreadScopeKey ? composerNotice.notice : undefined;
            const controlFailure: ThreadSystemNotice | undefined = executionControls.command ? {
              id: executionControls.command.id, kind: "execution-control", message: executionControls.command.message,
              diagnostic: executionControls.command.diagnostic,
            } : undefined;
            const inputFailure: ThreadSystemNotice | undefined = currentComposerFailure ? {
              id: "composer-operation", kind: "composer-operation", message: currentComposerFailure.message,
              onDismiss: () => setComposerFailure(current => current === currentComposerFailure ? undefined : current),
            } : undefined;
            const notices = [failure, latestNotice,
              controlFailure, inputFailure, ...(status?.systemNotices?.notices ?? []), feedback]
              .filter((notice): notice is ThreadSystemNotice => Boolean(notice));
            const historyOnly = Boolean(status?.timeline?.restoredFromCache || status?.availability?.kind === "cached" || accessDenied);
            const viewOnly = Boolean(readOnly) || historyOnly;
            const statusBlocked = backendBlocked || viewOnly;
            const visibleWaitingInputs = waitingInputs.filter(item => !item.operationId
              || (!received.has(item.operationId) && !submission.operationIds.has(item.operationId)));
            return <ThreadStatusBar key={currentThreadScopeKey} {...(viewOnly ? undefined : status)}
              conversations={historyOnly ? [] : readOnly ? conversations.filter(item => !item.pending) : conversations}
              timeline={historyOnly ? null : status?.timeline ?? null}
              threadOwner={status?.threadOwner}
              backendBlocked={statusBlocked}
              noticeReadBlocked={historyOnly || (historyReadBlocked ?? backendBlocked)}
              availability={status?.availability}
              queueEditAction={!statusBlocked && withdrawQueuedMessage
                ? { run: editQueuedMessage, unavailable: queueEditUnavailable,
                  pickModel: selection.pickModelForNotice && (async () => {
                    if (currentScopeKeyRef.current === currentThreadScopeKey
                      && textareaRef.current?.checkVisibility({ visibilityProperty: true })) await selection.pickModelForNotice?.();
                  }) } : undefined}
              revealQueueOperationId={!viewOnly && queueReveal?.scope === currentThreadScopeKey ? queueReveal.operationId : undefined}
              waitingUploads={viewOnly ? undefined : {
                operationIds: visibleWaitingInputs.flatMap(item => item.operationId ? [item.operationId] : []),
                rows: visibleWaitingInputs.map(item => {
                  const failed = waitingFailure?.operationId === item.operationId ? waitingFailure : undefined;
                  const waiting = item.attachments.filter(file => file.uploadState || file.transfer);
                  const blocked = waiting.filter(file => file.uploadState === "paused" || file.uploadState === "failed");
                  const retryable = blocked.filter(file => file.transfer?.source || file.data_url);
                  const hint = failed?.message ?? (blocked.length > retryable.length
                    ? t("composer.attachments.chooseAgain") : t("composer.attachments.waitForUpload"));
                  const details = [hint, ...waiting.map(file => file.name ?? t("composer.attachments.attachment"))].join("\n");
                  return <div key={item.id} className="chat-pending-composer-item chat-pending-composer-item-row composer-submission-row"
                    role="listitem" data-operation-id={item.operationId}>
                    <PendingAttachmentBadge attachments={item.attachments} />
                    <TooltipText className="composer-submission-message" tooltip={item.content}>{item.content}</TooltipText>
                    <TooltipText className="chat-pending-state" tooltip={details}>
                      <span className="codicon codicon-clock" aria-hidden="true" />
                      <span className="chat-pending-state-label">{blocked.length || failed ? hint : t("composer.attachments.waiting")}</span>
                    </TooltipText>
                    {retryable.length > 0 || failed ? <TooltipButton type="button" className="composer-submission-action"
                      disabled={statusBlocked} aria-label={t("composer.attachments.retry")} tooltip={t("composer.attachments.retry")}
                      onClick={() => { retryable.forEach(file => attachmentUpload.retry(file.slotId)); setWaitingFailure(undefined); }}>
                      <span className="codicon codicon-refresh" aria-hidden="true" />
                    </TooltipButton> : null}
                    <TooltipButton type="button" className="composer-submission-action"
                      aria-label={t("chat.pending.edit")} tooltip={t("chat.pending.edit")}
                      onClick={() => {
                        if (attachmentClientId) void inputHistory.takeWaitingInput(item.id, attachmentClientId)
                          .catch(error => setComposerError(errorMessage(error)));
                      }}>
                      <span className="codicon codicon-edit" aria-hidden="true" />
                    </TooltipButton>
                    <TooltipButton type="button" className="composer-submission-action"
                      aria-label={t("chat.pending.withdraw")} tooltip={t("chat.pending.withdraw")}
                      onClick={() => void withdrawWaitingInput(item.id).catch(error => setComposerError(errorMessage(error)))}>
                      <span className="codicon codicon-close" aria-hidden="true" />
                    </TooltipButton>
                  </div>;
                }),
              }}
              active={status?.active ?? true} activeJobId={state.currentActiveJobId}
              syncIssues={accessDenied ? undefined : {
                ...state.threadSyncIssues,
                ...(executionControls.subscription && { execution: executionControls.subscription }),
                ...(executionControls.query && { control: executionControls.query }),
              }} submission={viewOnly ? undefined : submission}
              onQuoteQuestion={!statusBlocked && !selectionLocked && !pendingDraft && !composing && editor ? async markdown => {
                const quote = markdown.trimEnd().split(/\r\n?|\n/).map(line => `> ${line}`).join("\n") + "\n\n";
                if (composerDraftExceedsLimit(input ? `${input}\n${quote}` : quote)) throw new Error(t("composer.draft.tooLong"));
                await editor.append(quote);
                if (currentScopeKeyRef.current !== currentThreadScopeKey) return;
                const element = textareaRef.current;
                element?.focus({ preventScroll: true });
                element?.setSelectionRange(element.value.length, element.value.length);
              } : undefined}
              onFocusComposer={() => textareaRef.current?.focus({ preventScroll: true })}
              systemNotices={accessDenied ? undefined : historyOnly ? {
                ...historicalNotice,
                notices: inputFailure ? [inputFailure] : undefined,
              } : readOnly ? {
                ...historicalNotice,
                notices: latestNotice ? [latestNotice] : undefined,
              } : {
                ...status?.systemNotices, notices, retryExecution,
                onInspectContext: currentSessionId && !backendBlocked ? status?.systemNotices?.onInspectContext : undefined,
                onPickModel: backendBlocked ? undefined : selection.pickModelForNotice }} />;
          }} />
        <ComposerInput hidden={Boolean(readOnly)} backendBlocked={backendBlocked} inputRef={textareaRef} attachButtonId="attachButton"
          agentButtonId="agentSelectButton" selection={currentSessionId ? selection : undefined}
          input={{
            id: "input", "data-testid": "composer-input", placeholder: t("composer.placeholder"), value: input,
            readOnly: selectionLocked,
            onChange: event => {
              setAtEnd(caretAtEnd(event.target));
              setInput(event.target.value);
              references.capture(true);
              setDismissedSlashDraft(null);
              setComposerNotice("");
              setComposerError("");
            },
            onKeyDown: handleKeyDown,
            onKeyUp: event => setAtEnd(caretAtEnd(event.currentTarget)),
            onFocus: event => {
              setAtEnd(caretAtEnd(event.currentTarget));
              setPredictionFocus(true);
            },
            onBlur: () => {
              setPredictionFocus(false);
              setComposing(false);
            },
            onCompositionStart: () => setComposing(true),
            onCompositionEnd: event => { setComposing(false); setAtEnd(caretAtEnd(event.currentTarget)); },
            onSelect: event => {
              setAtEnd(caretAtEnd(event.currentTarget));
              inputHistory.saveCaret(event.currentTarget);
              references.capture();
            },
          }}
          onConfigureVoice={configureVoice} onAttachFiles={attachFiles}
          attachments={{ attachments, apiPort: state.apiPort ?? DEFAULT_BACKEND_PORT, workspaceId: currentWorkspaceId,
            sessionId: readOnly || accessDenied || historyReadBlocked ? null : currentSessionId, progress: attachmentUpload.progress,
            onRemove: slotId => { attachmentUpload.remove(slotId); setComposerNotice(""); }, onRetry: attachmentUpload.retry }}
          beforeInput={slashMenuQuery !== null ? <ComposerSuggestionMenu
            label={t("composer.slash.label")}
            options={matchingSlashCommands}
            activeIndex={slashCommandIndex}
            anchorRef={textareaRef}
            onSelect={selectSlashCommand}
            hint={matchingSlashCommands.length > 8 ? t("composer.slash.more") : undefined}
            empty={{ command: `/${slashMenuQuery}`, title: t("composer.slash.missing"), description: t("composer.slash.hint") }}
          /> : references.menu}
          prediction={prediction.suggestion}
          afterInput={<>
            <ComposerSkillChips skills={skills} onRemove={id => setSkills(current => current.filter(skill => skill.id !== id))} />
            {configureVoice && <VoiceStatus state={voice} writable={writable} configure={configureVoice} />}
          </>}
          toolbarLeft={<>
            <ComposerViewControl
              controlRef={viewMenuRef}
              currentView={currentView}
              selectedView={state.contentView}
              disabled={backendBlocked}
              open={!backendBlocked && viewMenuOpen}
              onToggle={() => setViewMenuOpen(open => !open)}
              onClose={() => setViewMenuOpen(false)}
              onSelect={handleViewSelect}
              onKeyDown={handleViewMenuKeyDown}
            />
            {slashInput
              ? <TooltipText className="composer-hint composer-slash-status" role="status"
                  tooltip={hintedSlashCommand?.disabled ? slashHint : hintedSlashCommand?.description}>{slashHint}</TooltipText>
              : <div className="composer-hint">{hasActiveJob
                ? t("composer.execution.activeEnterHint", t(defaultEnterAction === "steer" ? "composer.steer.action"
                  : "composer.actions.send.after_execution"))
                : t("composer.sendHint")} · {t("composer.steer.shortcut", appleKeyboard ? "⌘+Enter" : "Ctrl+Enter")}</div>}
          </>}
          actions={<ComposerActionButtons
            voice={voice} writable={writable} callBlocked={submitBlocked || selectionLocked}
            key={currentThreadScopeKey}
            hasContent={hasContent}
            backendBlocked={backendBlocked}
            blockedReason={threadWrite?.submitReason ?? threadWrite?.reason}
            sendBlocked={selectionLocked || !entry && pendingDraft || (!slashInput && (!draft.ready || submitBlocked || selection.blocked))}
            slashSubmitLabel={slashInput ? t(slashInput.command && !slashInput.command.disabled
              ? "composer.slash.execute" : "composer.slash.submit") : undefined}
            hasActiveJob={hasActiveJob}
            stopPending={executionControls.pending}
            controlReady={executionControls.snapshot !== null}
            canResume={executionControls.snapshot?.can_resume ?? false}
            defaultStopAction={defaultStopAction}
            onSetDefaultStopAction={preferences?.setDefaultStopAction}
            defaultEnterAction={defaultEnterAction}
            onSetDefaultEnterAction={preferences?.setDefaultEnterAction}
            onControl={action => { void executionControls.control(action).catch(cause => setComposerError(errorMessage(cause))); }}
            onRefreshControl={refreshExecutionControls}
            onSend={() => handleSend()}
          />} />
      </footer>
      <SessionNameDialog
        open={!backendBlocked && renameDialogOpen}
        title={t("composer.nameSession")}
        label={t("composer.sessionName")}
        initialValue={state.currentSession?.title || t("composer.newSession")}
        confirmText={t("composer.saveName")}
        submitting={renameDialogSubmitting}
        error={renameDialogError}
        onCancel={closeRenameDialog}
        onSubmit={submitRenameDialog}
      />
    </>
  );
}

export default React.memo(Composer);

function pauseDescription(control: ThreadExecutionControlDTO | null, turn?: ConversationView) {
  if (!control?.advancement_paused || !control.pause_id) return;
  if (!control.job_id) return t("composer.execution.queuePaused");
  if (control.state === "paused" && !control.paused_at) return t("composer.execution.unpausable");
  const stream = turn?.messageStream;
  const aligned = stream?.connectionStatus === "connected" && stream.streamStatus === "open"
    && !stream.protocolError && !stream.failure;
  if (control.state === "paused") {
    const waiting = aligned ? stream.waitingToolCount : undefined;
    return waiting ? t("composer.execution.waitingTools", waiting) : t("composer.execution.paused");
  }
  const tools = control.tools_in_flight;
  const model = control.model_in_flight;
  if (!aligned || tools == null || model == null) return t("composer.execution.pausing");
  if (tools > 0) return t(model ? "composer.execution.waitBoth" : "composer.execution.waitTools", tools);
  return t(model ? "composer.execution.waitModel" : "composer.execution.pausing");
}
