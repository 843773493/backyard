import { t } from "../../../../shared/core/i18n/index.js";
import { useCallback, useMemo, type Dispatch, type SetStateAction } from "react";
import {
  COMPOSER_SLASH_COMMANDS,
  matchingSlashCommands,
  slashQueryFromInput,
  type SlashCommandOption,
} from "../../state/slashCommands";
import type { ConversationContentView } from "../../types/frontend";
import type { Session, SessionCompactResult } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";
import { copyTextToClipboard } from "../../utils/clipboard";

const NEW_SESSION_SLASH_COMMANDS = COMPOSER_SLASH_COMMANDS.filter(
  ({ id }) => id !== "agent" && id !== "model",
);

export function useComposerSlashCommands({
  input,
  currentSession,
  compactLoading,
  getLatestAssistantContent,
  setInput,
  clearAttachments,
  setAttachmentError,
  setComposerNotice,
  setAgentMenuOpen,
  setViewMenuOpen,
  setStatus,
  createSession,
  renameCurrentSession,
  switchContentView,
  compactSession,
  runGoalCommand,
  runSkillUntrackCommand,
}: {
  input: string;
  currentSession: Session | null;
  compactLoading: boolean;
  getLatestAssistantContent: () => string | null;
  setInput: Dispatch<SetStateAction<string>>;
  clearAttachments: () => void;
  setAttachmentError: Dispatch<SetStateAction<string>>;
  setComposerNotice: (message: string, kind?: "feedback" | "compaction") => void;
  setAgentMenuOpen: Dispatch<SetStateAction<boolean>>;
  setViewMenuOpen: Dispatch<SetStateAction<boolean>>;
  setStatus: (text: string) => void;
  createSession: (title?: string) => Promise<void>;
  renameCurrentSession: (inlineTitle: string) => void;
  switchContentView: (view: ConversationContentView) => void;
  compactSession: () => Promise<SessionCompactResult>;
  runGoalCommand: (args: string) => void;
  runSkillUntrackCommand: (args: string) => void;
}) {
  const slashCommands = currentSession ? COMPOSER_SLASH_COMMANDS : NEW_SESSION_SLASH_COMMANDS;
  const slashQuery = useMemo(() => slashQueryFromInput(input), [input]);
  const matchedSlashCommands = useMemo(
    () => matchingSlashCommands(slashCommands, slashQuery),
    [slashCommands, slashQuery],
  );
  const slashCommandMode = input.startsWith("/");

  const runSlashCommand = useCallback(
    (command: SlashCommandOption, args = "") => {
      setInput("");
      setAttachmentError("");
      setComposerNotice("");
      switch (command.id) {
        case "quit":
          setStatus(t("slash.running"));
          setAttachmentError(t("slash.closePage"));
          break;
        case "new":
          clearAttachments();
          void createSession(args.trim() || undefined).catch((error: unknown) => {
            setAttachmentError(
              t("slash.createFailed", errorMessage(error)),
            );
          });
          break;
        case "rename":
          renameCurrentSession(args);
          break;
        case "init":
          setAttachmentError(t("slash.unavailable", "/init"));
          break;
        case "clear":
          clearAttachments();
          setStatus(t("slash.inputCleared"));
          setComposerNotice(t("slash.draftCleared"));
          break;
        case "copy": {
          const latestAssistantContent = getLatestAssistantContent();
          if (!latestAssistantContent) {
            setAttachmentError(t("slash.noReply"));
            break;
          }
          // 剪贴板写入只走 utils/clipboard 的唯一实现：Clipboard API 与兼容复制的
          // 取舍、非安全上下文回退都在那里收口，这里不重复造第二套。
          void copyTextToClipboard(latestAssistantContent)
            .then(() => {
              setStatus(t("slash.replyCopied"));
              setComposerNotice(t("slash.replyCopied"));
            })
            .catch((error: unknown) => {
              setAttachmentError(
                t("slash.copyFailed", errorMessage(error)),
              );
            });
          break;
        }
        case "raw":
          switchContentView("events");
          break;
        case "model":
          setAgentMenuOpen(true);
          setStatus(t("slash.agentOpened"));
          setComposerNotice(t("slash.agentModel"));
          break;
        case "agent":
          setAgentMenuOpen(true);
          break;
        case "theme":
          setAttachmentError(t("slash.unavailable", "/theme"));
          break;
        case "view":
          setViewMenuOpen(true);
          break;
        case "default":
          switchContentView("default");
          break;
        case "events":
          switchContentView("events");
          break;
        case "requests":
          switchContentView("requests");
          break;
        case "resources":
          switchContentView("resources");
          break;
        case "changes":
          switchContentView("changes");
          break;
        case "state":
          switchContentView("agent");
          break;
        case "compact":
          if (currentSession && !compactLoading) {
            void compactSession()
              .then((compactResult) => {
                if (compactResult.status !== "scheduled") {
                  setComposerNotice(compactResult.status === "compacted"
                    ? t("slash.compacted", compactResult.summarized_message_count)
                    : t("slash.notCompacted", compactResult.message));
                }
              })
              .catch((error: unknown) => {
                setComposerNotice(errorMessage(error), "compaction");
              });
          }
          break;
        case "goal":
          runGoalCommand(args);
          break;
        case "skill-untrack":
          runSkillUntrackCommand(args);
          break;
        default:
          break;
      }
    },
    [
      compactSession,
      createSession,
      renameCurrentSession,
      runGoalCommand,
      runSkillUntrackCommand,
      setAgentMenuOpen,
      setAttachmentError,
      clearAttachments,
      setComposerNotice,
      setInput,
      setStatus,
      setViewMenuOpen,
      compactLoading,
      currentSession,
      getLatestAssistantContent,
      switchContentView,
    ],
  );

  const submitSlashInput = useCallback(
    () => {
      if (!slashCommandMode) {
        return false;
      }

      const [token] = input.split(/\s/, 1);
      const command = slashCommands.find(option => option.command === token.toLowerCase());
      if (!command) setAttachmentError(t("slash.unknown", token.slice(1)));
      else if (command.disabled) setAttachmentError(t("slash.unavailable", command.command));
      else runSlashCommand(command, input.slice(token.length).trim());
      return true;
    },
    [
      input,
      runSlashCommand,
      setAttachmentError,
      slashCommandMode,
      slashCommands,
    ],
  );

  return {
    slashQuery,
    matchingSlashCommands: matchedSlashCommands,
    slashCommandMode,
    runSlashCommand,
    submitSlashInput,
  };
}
