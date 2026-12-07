import { t } from "../../../../shared/core/i18n/index.js";
import React, { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { DEFAULT_BACKEND_PORT } from "../../api";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError } from "../../api/session/sessionMessages";
import { useAttachmentUpload } from "../../hooks/composer/useAttachmentUpload";
import { useComposerState } from "../../hooks/app/appContext";
import { useComposerSlashCommands } from "../../hooks/composer/useComposerSlashCommands";
import { useComposerAttachments, useComposerDraft, useComposerSkills, writeComposerAttachments, writeComposerSkills, type ComposerDraftController } from "../../hooks/composer/useComposerDraft";
import { useSkillUntrackCommand } from "../../hooks/composer/useSkillUntrackCommand";
import { useExecutionControls } from "../../hooks/composer/useExecutionControls";
import {
  composerDraftScopeKey,
  composerDraftExceedsLimit,
  writeComposerDraft,
} from "../../state/composerDrafts/storage";
import { VIEW_OPTIONS } from "../../state/contentViews";
import { sessionScopeKey } from "../../state/session/sessionScope";
import {
  firstEnabledSlashCommandIndex,
  nextEnabledSlashCommandIndex,
  type SlashCommandOption,
} from "../../state/slashCommands";
import type { ConversationContentView } from "../../types/frontend";
import type { Message, QueueDispatchPolicy } from "../../types/backend";
import type { SelectedAttachment } from "../../utils/media/mediaAttachments";
import { messageMediaKind } from "../../utils/media/messageMedia";
import ComposerActionButtons from "./ComposerActionButtons";
import { useComposerSelection } from "./ComposerSelectionControls";
import ComposerInput from "./ComposerInput";
import MessageSubmissionRecovery from "./MessageSubmissionRecovery";
import ComposerSuggestionMenu from "./ComposerSuggestionMenu";
import { ComposerSkillChips, messageSkills, useComposerReferences } from "./ComposerReferences";
import ComposerViewControl from "./ComposerViewControl";
import SessionNameDialog from "../overlays/SessionNameDialog";
import { TooltipText } from "../overlays/TooltipButton";
import { useWarmConfirm } from "../shell/WarmConfirmProvider";
import {
  formatBrowserElementSelections,
  parseBrowserElementSelectionBundle,
  type BrowserElementSelection,
} from "../../utils/selection/browserElementSelection";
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
import { latestThreadExecutionNotice, type ThreadSystemNotice } from "../../state/threadStatus";

const appleKeyboard = typeof navigator !== "undefined" && /^(Mac|iPad|iPhone)/.test(navigator.platform);


interface ComposerUserPreferences {
  defaultStopAction: "pause" | "interrupt";
  defaultEnterAction: "queue" | "steer";
  setDefaultStopAction: (action: "pause" | "interrupt") => void;
  setDefaultEnterAction: (action: "queue" | "steer") => void;
}

export const ComposerUserPreferencesContext = React.createContext<ComposerUserPreferences | undefined>(undefined);

function Composer({ threadId, onDraftReady, status, readOnly }: { readOnly?: { message: string; action?: { label: string; run: () => void } }; threadId?: string; onDraftReady?: (controller: ComposerDraftController | undefined) => void;
  status?: Omit<ThreadStatusBarProps, "submission" | "syncError" | "activeJobId" | "queueEditAction"> }) {
  const reportDiagnostic = useContext(ComposerDiagnosticsContext);
  const preferences = useContext(ComposerUserPreferencesContext);
  const {
    state,
    setStatus,
    sendMessage,
    compactSession,
    refreshGoal,
    updateGoal,
    clearGoal,
    switchContentView,
    createSession,
    renameSession,
    updateUiSettings,
    getLatestAssistantContent,
    refreshTurnHistory,
  } =
    useComposerState();
  const [selectedBrowserElements, setSelectedBrowserElements] = useState<
    BrowserElementSelection[]
  >([]);
  const [attachmentError, setAttachmentError] = useState("");
  const [sendFailure, setSendFailure] = useState<{ scope: string | null; notice: ThreadSystemNotice }>();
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
  // 同一份输入内容的重入闸门。产品明确支持「生成中继续排队下一条消息」
  // （运行状态显示在输入区上方），因此不能
  // 禁用发送或整个会话级加锁——那会一并挡掉合法的排队。这里只挡「同一次提交
  // 被瞬时重复触发」：Enter 提交会同步 setInput("")，但同一事件循环内的
  // 重复触发仍可能读到尚未刷新的旧 input，导致同一 payload 被提交两次。
  // 该身份在每次提交同步建立、按 payload 去重，成功的同内容再提交不会被误挡，
  // 失败回填后也会被清空以允许重试。
  const inFlightSubmissionRef = useRef<{ content: string; skillKey: string; delivery: QueueDispatchPolicy | "supplement" } | null>(null);
  const currentSessionId = state.currentSession?.session_id ?? null;
  const currentWorkspaceId =
    state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId;
  const sessionKey = currentSessionId && currentWorkspaceId
    ? sessionScopeKey(currentWorkspaceId, currentSessionId) : currentSessionId;
  const selectedThreadId = threadId ?? state.currentSession?.thread_id;
  const currentSessionCacheKey = selectedThreadId === undefined ? sessionKey
    : JSON.stringify([currentWorkspaceId, currentSessionId, selectedThreadId]);
  const [input, setInput, draftController] = useComposerDraft(
    currentWorkspaceId,
    currentSessionId,
    state.browserViewScope,
    threadId,
    setAttachmentError,
  );
  const draftScopeKey = composerDraftScopeKey(currentWorkspaceId, currentSessionId, state.browserViewScope, threadId);
  const [queuedEditScope, setQueuedEditScope] = useState<string | null>(null);
  const editingQueuedDraft = queuedEditScope !== null && queuedEditScope === draftScopeKey;
  const mountedDraftScope = useRef<string | null>(null);
  useLayoutEffect(() => {
    mountedDraftScope.current = draftScopeKey;
    return () => { mountedDraftScope.current = null; };
  }, [draftScopeKey]);
  useEffect(() => {
    onDraftReady?.(readOnly || editingQueuedDraft ? undefined : draftController);
    return () => onDraftReady?.(undefined);
  }, [onDraftReady, draftController, Boolean(readOnly), editingQueuedDraft]);
  const [attachments, setAttachments, attachmentsReady] = useComposerAttachments(draftScopeKey, setAttachmentError);
  const [skills, setSkills, skillsReady] = useComposerSkills(draftScopeKey, setAttachmentError);
  // 最近一次渲染的会话作用域键。提交失败回填必须按「发起提交时的作用域」归属，
  // 否则用户在发送在途期间切走会话后，失败回填会把上一个会话的输入写进新会话。
  const currentScopeKeyRef = useRef(currentSessionCacheKey);
  currentScopeKeyRef.current = currentSessionCacheKey;
  const setComposerNotice = useCallback((message: string, kind: "feedback" | "compaction" = "feedback") => {
    if (currentScopeKeyRef.current !== currentSessionCacheKey) return;
    setComposerFeedback(message ? { scope: currentSessionCacheKey,
      notice: { id: `composer:${++feedbackSequence.current}`, kind, message } } : undefined);
  }, [currentSessionCacheKey]);
  const attachmentUpload = useAttachmentUpload({
    apiPort: state.apiPort ?? DEFAULT_BACKEND_PORT,
    sessionId: currentSessionId, workspaceId: currentWorkspaceId, threadId: selectedThreadId,
    attachments, setAttachments, setError: setAttachmentError,
  });
  const attachFiles = (files: File[]) => {
    setComposerNotice("");
    void attachmentUpload.addFiles(files);
  };
  const previousSessionIdRef = useRef<string | null>(currentSessionCacheKey);
  const visibleGoal = state.currentGoalSessionId === currentSessionId
    ? state.currentGoal
    : null;
  useEffect(() => { if (attachmentError) reportDiagnostic(attachmentError); }, [reportDiagnostic, attachmentError]);

  const hasContent = input.trim().length > 0
    || attachments.length > 0
    || selectedBrowserElements.length > 0;
  const queueEditUnavailable = queuedEditScope !== null
    ? t("chat.pending.editInProgress")
    : !draftController || !attachmentsReady || !skillsReady
      ? t("composer.draft.restoring")
      : hasContent || input.length > 0 || skills.length > 0
        ? t("chat.pending.editDraftOccupied")
        : undefined;
  const selection = useComposerSelection({
    workspaceId: currentWorkspaceId, sessionId: currentSessionId,
    threadId: selectedThreadId, setError: setAttachmentError,
  });
  const defaultStopAction = preferences?.defaultStopAction ?? "pause";
  const defaultEnterAction = preferences?.defaultEnterAction ?? "queue";
  const ordinaryDelivery = state.uiSettings.layout.queue_dispatch_policy_default ?? "after_execution";
  const currentView =
    VIEW_OPTIONS.find((option) => option.id === state.contentView) ??
    VIEW_OPTIONS[0];
  const executionControls = useExecutionControls({
    apiPort: state.apiPort ?? DEFAULT_BACKEND_PORT, workspaceId: currentWorkspaceId,
    sessionId: currentSessionId, threadId: threadId ?? state.currentSession?.thread_id ?? null,
    active: status?.active ?? true,
  });
  const hasActiveJob = Boolean(executionControls.snapshot?.job_id);
  useEffect(() => { if (executionControls.error) reportDiagnostic(executionControls.error); }, [executionControls.error, reportDiagnostic]);
  const refreshExecutionControls = () => { void executionControls.refresh().catch(() => {}); };

  useEffect(() => {
    if (previousSessionIdRef.current === currentSessionCacheKey) {
      return;
    }
    previousSessionIdRef.current = currentSessionCacheKey;
    setSelectedBrowserElements([]);
    setAttachmentError("");
    setComposerNotice("");
    setSendFailure(undefined);
    setViewMenuOpen(false);
    setSlashCommandIndex(0);
    setDismissedSlashDraft(null);
    setRenameDialogOpen(false);
    setRenameDialogError(null);
    setRenameDialogSubmitting(false);
  }, [currentSessionCacheKey]);

  useEffect(() => {
    const acceptBrowserElementSelection = (value: unknown) => {
      const selectionBundle = parseBrowserElementSelectionBundle(value);
      if (!selectionBundle || selectionBundle.workspaceId !== currentWorkspaceId) {
        return;
      }
      setSelectedBrowserElements((currentSelections) => {
        const retainedSelections = currentSelections.filter(
          (selection) => selection.browserId !== selectionBundle.browserId,
        );
        const latestSelectionByRef = new Map<string, BrowserElementSelection>();
        // 解析器已将相同 browserId 绑定到 bundle 内全部元素，因此按 ref 合并即可。
        for (const selection of selectionBundle.elements) {
          // 删除再写入可保留重复 ref 的最后一个载荷及其最后出现顺序。
          latestSelectionByRef.delete(selection.ref);
          latestSelectionByRef.set(selection.ref, selection);
        }
        return [...retainedSelections, ...latestSelectionByRef.values()];
      });
      const lastSelection = selectionBundle.elements[selectionBundle.elements.length - 1];
      setComposerNotice(
        selectionBundle.mode === "rich"
          ? t("composer.richElementSelected", lastSelection.tag)
          : t("composer.elementSelected", lastSelection.tag),
      );
      textareaRef.current?.focus();
    };
    const handleBrowserElementSelected = (event: MessageEvent<unknown>) => {
      if (event.origin === window.location.origin) {
        acceptBrowserElementSelection(event.data);
      }
    };
    const channel = new BroadcastChannel("boxteam-browser-elements");
    channel.addEventListener("message", (event) => acceptBrowserElementSelection(event.data));
    window.addEventListener("message", handleBrowserElementSelected);
    return () => {
      window.removeEventListener("message", handleBrowserElementSelected);
      channel.close();
    };
  }, [currentWorkspaceId]);

  const renameCurrentSession = (inlineTitle: string) => {
    const session = state.currentSession;
    if (!session) {
      setAttachmentError(t("composer.noSessionToName"));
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
        setAttachmentError(
          t("composer.renameFailed", errorMessage(error)),
        );
      });
  };

  const submitRenameDialog = (title: string) => {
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
      setAttachmentError(
        t("composer.goalCommandFailed", errorMessage(error)),
      );
    });
  };

  const runSkillUntrackCommand = useSkillUntrackCommand({
    state,
    sessionId: currentSessionId,
    workspaceId: currentWorkspaceId,
    scopeKey: currentSessionCacheKey,
    setNotice: setComposerNotice,
    setError: setAttachmentError,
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
    setAttachmentError,
    setComposerNotice,
    setAgentMenuOpen: selection.setAgentMenuOpen,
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

  const slashMenuQuery = readOnly || dismissedSlashDraft === input ? null : slashQuery;
  const references = useComposerReferences({ port: state.apiPort ?? DEFAULT_BACKEND_PORT, workspace: currentWorkspaceId,
    scope: draftScopeKey, text: input, setText: setInput, skills, setSkills, anchorRef: textareaRef,
    disabled: Boolean(readOnly || slashInput) });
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

  const withdrawQueuedMessage = status?.queueActions?.onRemove;
  const editQueuedMessage = async (message: Message) => {
    if (!draftScopeKey || !withdrawQueuedMessage || queueEditUnavailable) return;
    if (inFlightSubmissionRef.current) throw new Error(t("chat.pending.editInProgress"));
    const restoredAttachments = (message.attachments ?? []).map((attachment): SelectedAttachment => {
      const kind = messageMediaKind(attachment);
      return { ...attachment, mediaKind: kind === "audio" ? "file" : kind, previewUrl: "" };
    });
    const restoredText = message.content;
    const restoredSkills = messageSkills(message.metadata);
    if (composerDraftExceedsLimit(restoredText)) throw new Error(t("composer.draft.tooLong"));
    setQueuedEditScope(draftScopeKey);
    try {
      await withdrawQueuedMessage(message.message_id);
      // 只有后端确认仍在队列中且已撤回，才能恢复；切走时写回原 Thread。
      if (mountedDraftScope.current !== draftScopeKey) {
        try {
          await Promise.all([
            writeComposerDraft(draftScopeKey, restoredText),
            writeComposerAttachments(draftScopeKey, restoredAttachments),
            writeComposerSkills(draftScopeKey, restoredSkills),
          ]);
        } catch (cause) {
          const failure = t("composer.draftRestoreFailed", errorMessage(cause));
          reportDiagnostic(failure);
          setStatus(failure);
        }
        return;
      }
      setInput(restoredText);
      setAttachments(restoredAttachments);
      setSkills(restoredSkills);
      references.reset();
      setDismissedSlashDraft(restoredText);
      setAttachmentError("");
      textareaRef.current?.focus({ preventScroll: true });
    } finally {
      setQueuedEditScope(null);
    }
  };

  const handleSend = (delivery: QueueDispatchPolicy | "supplement" = ordinaryDelivery) => {
    if (readOnly || editingQueuedDraft) return;
    if (delivery === "supplement" ? Boolean(slashInput) : submitSlashInput()) return;
    if (selection.blocksSubmit()) return;
    if (attachmentUpload.blocksSubmit()) {
      setAttachmentError(t("composer.attachments.waitForUpload"));
      return;
    }

    const typedContent = input.trim();
    if (!typedContent && attachments.length === 0 && selectedBrowserElements.length === 0) {
      return;
    }

    const elementContext = formatBrowserElementSelections(selectedBrowserElements);
    const content = [typedContent, elementContext].filter(Boolean).join("\n\n");
    // 同步重入守卫：同一 payload 的提交尚在进行时，重复触发直接返回，不重复
    // 清空/发送/反馈。仅按 payload 身份去重，排队下一条不同内容不受影响。
    const inFlight = inFlightSubmissionRef.current;
    const skillRefs = skills.map(skill => skill.id);
    const skillKey = JSON.stringify(skillRefs);
    if (inFlight && inFlight.content === content && inFlight.skillKey === skillKey && inFlight.delivery === delivery) {
      return;
    }
    const submission = {
      content,
      skillKey,
      delivery,
      scopeKey: currentSessionCacheKey,
      draftScopeKey: composerDraftScopeKey(
        currentWorkspaceId,
        currentSessionId,
        state.browserViewScope,
        threadId,
      ),
    };
    inFlightSubmissionRef.current = submission;
    const sentAttachments = attachments;
    const sentBrowserElementSelections = selectedBrowserElements;
    setInput("");
    references.reset();
    setAttachments([]);
    if (skills.length) setSkills([]);
    setSelectedBrowserElements([]);
    setAttachmentError("");
    setComposerNotice("");
    setSendFailure(undefined);
    void sendMessage(
      content,
      sentAttachments.map((attachment) => ({
        file_id: attachment.file_id,
        directory_uri: attachment.directory_uri,
        name: attachment.name,
        content_type: attachment.content_type,
        data_url: attachment.data_url,
      })),
      delivery,
      skillRefs,
    ).catch((error: unknown) => {
      const latestSubmission = inFlightSubmissionRef.current === submission;
      if (latestSubmission) {
        inFlightSubmissionRef.current = null;
      }
      if (error instanceof MessageSubmissionUnknownError || error instanceof MessageSubmissionRejectedError) {
        return;
      }
      if (currentScopeKeyRef.current === submission.scopeKey) {
        // 只填空输入：发送在途期间用户可能已经写下下一条内容，失败回填绝不能
        // 覆盖它。空输入时才把未发出的内容恢复回来，避免用户的草稿凭空消失。
        setInput((current) => (current ? current : typedContent));
        setAttachments((current) => (current.length > 0 ? current : sentAttachments));
        if (skills.length && !textareaRef.current?.value) setSkills(current => current.length ? current : skills);
        setSelectedBrowserElements((currentSelections) => (
          currentSelections.length > 0 ? currentSelections : sentBrowserElementSelections
        ));
        if (latestSubmission) setSendFailure({ scope: submission.scopeKey,
          notice: { id: `send-failure-${++sendFailureSequence.current}`, kind: "submission", message: errorMessage(error) } });
        return;
      }
      // 用户已切走会话：把未发出的输入写回发起会话自己的持久草稿，避免把它
      // 污染成当前会话的输入，同时用户切回该会话时内容仍在。失败原因已由
      // AppProvider 写入 AppState.status，不会静默消失。
      if (!composerDraftExceedsLimit(typedContent)) {
        void Promise.all([
          writeComposerDraft(submission.draftScopeKey, typedContent),
          writeComposerAttachments(submission.draftScopeKey, sentAttachments),
          ...(skills.length ? [writeComposerSkills(submission.draftScopeKey, skills)] : []),
        ]).catch(cause => setStatus(t("composer.draftRestoreFailed", errorMessage(cause))));
      }
    }).then(() => {
      if (inFlightSubmissionRef.current === submission) {
        inFlightSubmissionRef.current = null;
      }
    });
  };

  const handleViewSelect = (view: ConversationContentView) => {
    setViewMenuOpen(false);
    void switchContentView(view);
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

    if (e.key !== "Enter") {
      return;
    }

    if (e.shiftKey || e.altKey) return;
    if (e.ctrlKey || e.metaKey) {
      if (appleKeyboard ? !e.metaKey || e.ctrlKey : !e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      if (!e.repeat && hasContent) handleSend("supplement");
      return;
    }

    e.preventDefault();
    if (e.repeat || (!hasContent && !attachmentUpload.isPreparing())) return;
    handleSend(hasActiveJob && !slashInput && defaultEnterAction === "steer" ? "supplement" : ordinaryDelivery);
  };

  return (
    <>
      <footer className="composer">
        <MessageSubmissionRecovery port={state.apiPort ?? DEFAULT_BACKEND_PORT}
          conversations={status?.conversations}
          owner={currentWorkspaceId && currentSessionId && (threadId ?? state.currentSession?.thread_id)
            ? { workspaceKey: currentWorkspaceId, sessionId: currentSessionId, threadId: (threadId ?? state.currentSession!.thread_id)! } : null}
          onAccepted={refreshTurnHistory} render={submission => {
            const conversations = status?.conversations ?? [];
            const failure = (sendFailure?.scope === currentSessionCacheKey ? sendFailure.notice : undefined) ?? submission.rejection;
            const selectedNotice = status?.systemNotices?.selected;
            const latestNotice = latestThreadExecutionNotice(conversations, Boolean(status?.timeline?.hasAfter));
            const feedback = composerNotice?.scope === currentSessionCacheKey ? composerNotice.notice : undefined;
            const controlFailure: ThreadSystemNotice | undefined = executionControls.error ? {
              id: `execution-control:${executionControls.error}`, kind: "execution-control", message: executionControls.error,
            } : undefined;
            const notices = [failure, selectedNotice, latestNotice?.id === selectedNotice?.id ? null : latestNotice,
              controlFailure, ...(status?.systemNotices?.notices ?? []), feedback]
              .filter((notice): notice is ThreadSystemNotice => Boolean(notice));
            return <ThreadStatusBar key={currentSessionCacheKey} {...(readOnly ? undefined : status)}
              conversations={conversations} timeline={status?.timeline ?? null}
              queueEditAction={!readOnly && withdrawQueuedMessage
                ? { run: editQueuedMessage, unavailable: queueEditUnavailable } : undefined}
              active={status?.active ?? true} activeJobId={state.currentActiveJobId}
              syncError={state.sessionExecutionSyncError} submission={submission}
              historySync={status?.historySync}
              onFocusComposer={() => textareaRef.current?.focus({ preventScroll: true })}
              onRetrySync={refreshTurnHistory}
              systemNotices={{ ...status?.systemNotices, notices,
                onRefreshExecution: readOnly ? undefined : refreshExecutionControls,
                onInspectContext: currentSessionId ? status?.systemNotices?.onInspectContext : undefined,
                onPickModel: readOnly ? undefined : selection.pickModelForNotice }} />;
          }} />
        {readOnly ? <div className="composer-read-only" role="status">
          <span className="codicon codicon-lock" aria-hidden="true" />
          <span>{readOnly.message}</span>
          {readOnly.action ? <button type="button" className="button-with-icon" onClick={readOnly.action.run}>{readOnly.action.label}</button> : null}
        </div> : null}
        <ComposerInput hidden={Boolean(readOnly)} inputRef={textareaRef} attachButtonId="attachButton"
          agentButtonId="agentSelectButton" selection={currentSessionId ? selection : undefined}
          input={{
            id: "input", "data-testid": "composer-input", placeholder: t("composer.placeholder"), value: input,
            readOnly: editingQueuedDraft,
            onChange: event => {
              setInput(event.target.value);
              references.capture(true);
              setDismissedSlashDraft(null);
              setComposerNotice("");
              setAttachmentError("");
            },
            onKeyDown: handleKeyDown,
            onSelect: () => references.capture(),
          }}
          onAttachFiles={attachFiles}
          attachments={{ attachments, error: attachmentError, progress: attachmentUpload.progress,
            onRemove: fileId => { attachmentUpload.remove(fileId); setComposerNotice(""); }, onRetry: attachmentUpload.retry }}
          beforeInput={slashMenuQuery !== null ? <ComposerSuggestionMenu
            label={t("composer.slash.label")}
            options={matchingSlashCommands}
            activeIndex={slashCommandIndex}
            anchorRef={textareaRef}
            onSelect={selectSlashCommand}
            hint={matchingSlashCommands.length > 8 ? t("composer.slash.more") : undefined}
            empty={{ command: `/${slashMenuQuery}`, title: t("composer.slash.missing"), description: t("composer.slash.hint") }}
          /> : references.menu}
          afterInput={<>
            <ComposerSkillChips skills={skills} onRemove={id => setSkills(current => current.filter(skill => skill.id !== id))} />
            {selectedBrowserElements.length > 0 && (
            <div className="composer-browser-elements" aria-label={t("composer.selectedElements")}>
              {selectedBrowserElements.map(element => (
                <div className="composer-browser-element" key={`${element.browserId}:${element.ref}`}>
                  <span className="codicon codicon-symbol-interface" aria-hidden="true" />
                  <span className="composer-browser-element-name" title={`${element.selector}\n${element.url}`}>
                    {`<${element.tag}> ${element.text || element.ref}`}
                  </span>
                  <button type="button" className="composer-browser-element-remove"
                    aria-label={t("composer.removeElement", element.text || element.ref)}
                    onClick={() => setSelectedBrowserElements(currentSelections =>
                      currentSelections.filter(selection => selection.browserId !== element.browserId || selection.ref !== element.ref)
                    )}>
                    ×
                  </button>
                </div>
              ))}
            </div>
            )}
          </>}
          toolbarLeft={<>
            <ComposerViewControl
              controlRef={viewMenuRef}
              currentView={currentView}
              selectedView={state.contentView}
              open={!readOnly && viewMenuOpen}
              onToggle={() => setViewMenuOpen(open => !open)}
              onClose={() => setViewMenuOpen(false)}
              onSelect={handleViewSelect}
              onKeyDown={handleViewMenuKeyDown}
            />
            {!readOnly && slashInput
              ? <TooltipText className="composer-hint composer-slash-status" role="status"
                  tooltip={hintedSlashCommand?.disabled ? slashHint : hintedSlashCommand?.description}>{slashHint}</TooltipText>
              : <div className="composer-hint">{hasActiveJob
                ? t("composer.execution.activeEnterHint", t(defaultEnterAction === "steer" ? "composer.steer.action"
                  : ordinaryDelivery === "after_execution_interrupt" ? "queueDispatch.afterExecutionInterrupt" : "composer.actions.send.after_execution"))
                : t("composer.sendHint")} · {t("composer.supplementShortcut", appleKeyboard ? "⌘+Enter" : "Ctrl+Enter")}</div>}
          </>}
          actions={<ComposerActionButtons
            key={currentSessionCacheKey}
            hasContent={hasContent}
            sendBlocked={editingQueuedDraft || (!slashInput && (selection.blocked || attachmentUpload.blocksSubmit()))}
            slashSubmitLabel={slashInput ? t(slashInput.command && !slashInput.command.disabled
              ? "composer.slash.execute" : "composer.slash.submit") : undefined}
            hasActiveJob={hasActiveJob}
            stopPending={executionControls.pending}
            pausing={executionControls.snapshot?.state === "pausing"}
            controlReady={executionControls.snapshot !== null}
            canResume={executionControls.snapshot?.can_resume ?? false}
            defaultStopAction={defaultStopAction}
            onSetDefaultStopAction={preferences?.setDefaultStopAction}
            defaultEnterAction={defaultEnterAction}
            onSetDefaultEnterAction={preferences?.setDefaultEnterAction}
            ordinaryDelivery={ordinaryDelivery}
            onSetOrdinaryDelivery={policy => {
              void updateUiSettings({ layout: { queue_dispatch_policy_default: policy } })
                .catch((error: unknown) => setAttachmentError(t("composer.saveDeliveryFailed", errorMessage(error))));
            }}
            onControl={action => { void executionControls.control(action); }}
            onRefreshControl={refreshExecutionControls}
            onSend={() => handleSend()}
            onSupplement={() => handleSend("supplement")}
          />} />
      </footer>
      <SessionNameDialog
        open={!readOnly && renameDialogOpen}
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
