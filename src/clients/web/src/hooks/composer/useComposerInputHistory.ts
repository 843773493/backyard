import { useCallback, useLayoutEffect, useMemo, useRef, useState, type RefObject, type KeyboardEvent } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { loadSessionHistory } from "../../api/session/sessionTurnHistory.js";
import { subscribeBrowserViews } from "../../state/browserViewStore.js";
import { attachmentsFromMessage } from "../../state/composerDrafts/attachments.js";
import {
  compactComposerInputs, composerDraftExceedsLimit, readComposerInputs, selectComposerInput, updateComposerInputs,
  upsertComposerInput, type ComposerInputEntry,
} from "../../state/composerDrafts/storage.js";
import { errorMessage } from "../../utils/errorMessage.js";
import { messageSkills, type ComposerSkill } from "../../api/composerReferences.js";
import type { ComposerDraftController } from "./useComposerDraft.js";

export interface RecentComposerInput {
  id: string;
  content: string;
  createdAt?: string;
}

type ChooseRecentInput = (items: readonly RecentComposerInput[], signal: AbortSignal) => Promise<RecentComposerInput | undefined>;

export interface ComposerEditorController extends ComposerDraftController {
  recallRecent?: (choose: ChooseRecentInput) => Promise<void>;
}

export function useComposerInputHistory({ port, workspaceId, sessionId, threadId, scope, enabled, draftText, draftCaret, onSaveCaret, textarea, onOpen, onError }: {
  port: number; workspaceId: string | null; sessionId: string | null; threadId?: string;
  scope: string | null; enabled: boolean; draftText: string; textarea: RefObject<HTMLTextAreaElement | null>;
  draftCaret?: [number, number]; onSaveCaret: (caret: [number, number]) => void;
  onOpen: (text: string) => void; onError: (message: string) => void;
}) {
  const owner = useMemo(() => ({
    key: scope, live: false, ready: false, inputs: [] as ComposerInputEntry[],
    selected: null as string | null, baseline: "", revision: 0, writes: 0,
    position: undefined as [number, number] | undefined, placeCaret: true,
    pending: undefined as AbortController | undefined, loadedHistory: false,
    withdrawals: Promise.resolve(), reload: undefined as (() => void) | undefined,
  }), [scope]);
  const [, render] = useState(0);
  const refresh = () => render(version => version + 1);
  const report = useRef(onError); report.current = onError;
  const opened = useRef(onOpen); opened.current = onOpen;
  const draft = useRef({ text: draftText, saveCaret: onSaveCaret });
  draft.current = { text: draftText, saveCaret: onSaveCaret };

  useLayoutEffect(() => {
    let alive = true;
    owner.live = true;
    const read = () => {
      if (owner.writes) return;
      const revision = ++owner.revision;
      void readComposerInputs(owner.key).then(({ entries, selected }) => {
        if (!alive || owner.revision !== revision) return;
        if (!owner.ready) {
          const restored = entries.find(item => item.id === selected);
          if (restored && restored.state !== "waiting_attachments") {
            owner.selected = restored.id;
            owner.baseline = restored.content;
            owner.position = [restored.content.length, restored.content.length];
          }
        }
        owner.inputs = entries;
        owner.ready = true;
        refresh();
      }).catch(error => { if (alive) report.current(errorMessage(error)); });
    };
    read();
    owner.reload = read;
    const unsubscribe = subscribeBrowserViews(key => { if (key === `composer-inputs:${owner.key}`) read(); });
    return () => { alive = false; owner.live = false; owner.pending?.abort(); owner.pending = undefined; unsubscribe(); };
  }, [owner]);

  useLayoutEffect(() => {
    if (!enabled) { owner.pending?.abort(); owner.pending = undefined; }
  }, [enabled, owner]);

  const saveCaret = (input: HTMLTextAreaElement) => {
    if (!owner.ready || owner.selected !== null || owner.placeCaret || !input) return;
    draft.current.saveCaret([input.selectionStart, input.selectionEnd]);
  };

  useLayoutEffect(() => {
    if (!owner.placeCaret) return;
    const input = textarea.current;
    const text = owner.inputs.find(entry => entry.id === owner.selected)?.content ?? draftText;
    if (!owner.ready || !enabled || !input || input.value !== text) return;
    const position = owner.position ?? (owner.selected === null ? draftCaret : undefined);
    owner.placeCaret = false;
    owner.position = undefined;
    if (position) input.setSelectionRange(...position);
  });

  const changeEntries = useCallback(async (update: (entries: ComposerInputEntry[]) => ComposerInputEntry[]) => {
    if (owner.live) {
      owner.revision++;
      owner.inputs = update(owner.inputs);
      refresh();
    }
    owner.writes++;
    return updateComposerInputs(owner.key, update).then(entries => {
      if (owner.live && owner.writes === 1) { owner.inputs = entries; refresh(); }
      return entries;
    }).catch(error => {
      if (owner.live) report.current(errorMessage(error));
      throw error;
    }).finally(() => { if (--owner.writes === 0 && owner.live) owner.reload?.(); });
  }, [owner]);

  const select = useCallback((id: string | null) => {
    if (!owner.live) return;
    const input = textarea.current;
    if (input) saveCaret(input);
    const entry = owner.inputs.find(item => item.id === id);
    owner.selected = entry?.id ?? null;
    void selectComposerInput(owner.key, owner.selected).catch(error => { if (owner.live) report.current(errorMessage(error)); });
    const text = entry?.content ?? draft.current.text;
    owner.baseline = text;
    owner.position = entry ? [text.length, text.length] : undefined;
    owner.placeCaret = true;
    input?.focus({ preventScroll: true });
    opened.current(text);
    refresh();
  }, [owner, textarea]);

  const recall = useCallback(async (choose?: ChooseRecentInput, beforeId?: string) => {
    const input = textarea.current;
    if (!enabled || !owner.ready || !input || input.disabled || !workspaceId || !sessionId || !threadId || owner.pending) return;
    const before = { id: owner.selected, text: input.value, start: input.selectionStart, end: input.selectionEnd };
    const controller = new AbortController();
    owner.pending = controller;
    const canApply = () => owner.live && !controller.signal.aborted && textarea.current === input && input.isConnected
      && !input.disabled && owner.selected === before.id && input.value === before.text;
    try {
      if (!owner.loadedHistory) {
        try {
          const page = await loadSessionHistory(port, sessionId, { direction: "tail", turns: 20, include: ["user"] },
            workspaceId, controller.signal, threadId);
          if (!canApply()) return;
          if (page.thread_id !== threadId) throw new Error(t("composer.history.ownerMismatch"));
          const history: ComposerInputEntry[] = page.items.filter(turn => turn.root_logical_item_ordinal != null)
            .flatMap(turn => turn.user_messages ?? [])
            .filter(message => !message.content_truncated && !composerDraftExceedsLimit(message.content)
              && (message.content.trim() || message.attachments?.length))
            .map(message => ({
              id: `history:${message.message_id}`, messageId: message.message_id, createdAt: message.created_at,
              content: message.content, attachments: attachmentsFromMessage(message.attachments ?? []),
              skills: messageSkills(message.metadata), state: "recent",
            }));
          await changeEntries(entries => {
            const known = new Set(entries.flatMap(entry => [...entry.previousMessageIds ?? [], entry.messageId]));
            const canonical = new Set(history.map(entry => entry.messageId));
            return compactComposerInputs([
              ...history.filter(entry => !known.has(entry.messageId!)),
              ...entries.map(entry => entry.state === "queued" && canonical.has(entry.messageId)
                ? { ...entry, state: "recent" as const } : entry),
            ]);
          });
          owner.loadedHistory = true;
        } catch (error) {
          if (!controller.signal.aborted) report.current(t("composer.history.readFailed", errorMessage(error)));
        }
      }
      if (!canApply()) return;
      const items = owner.inputs.filter(item => item.state !== "waiting_attachments").reverse();
      const entry = choose ? await choose(owner.selected === null ? items
        : [{ id: "", content: t("composer.history.defaultDraft") }, ...items], controller.signal) : items[beforeId ? items.findIndex(item => item.id === beforeId) + 1 : 0];
      if (!entry || !canApply() || !choose && (!input.matches(":focus")
        || input.selectionStart !== before.start || input.selectionEnd !== before.end)) return;
      select(entry.id || null);
    } catch (error) {
      if (!controller.signal.aborted) report.current(t("composer.history.readFailed", errorMessage(error)));
    } finally {
      if (owner.pending === controller) owner.pending = undefined;
    }
  }, [enabled, owner, textarea, workspaceId, sessionId, threadId, port, changeEntries, select]);

  const navigate = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    const { key, shiftKey, altKey, ctrlKey, metaKey, currentTarget: input } = event;
    if (!enabled || !owner.ready || shiftKey || altKey || ctrlKey || metaKey) return false;
    if (key === "Escape" && owner.pending) { owner.pending.abort(); owner.pending = undefined; return true; }
    if (key === "Escape" && owner.selected !== null) { select(null); return true; }
    if ((key !== "ArrowUp" && key !== "ArrowDown") || input.disabled) return false;
    if (input.selectionStart !== input.selectionEnd
      || (input.selectionStart !== 0 && input.selectionStart !== input.value.length)) return false;
    if (owner.selected === null) {
      if (key === "ArrowDown") return false;
      const last = owner.inputs.findLast(item => item.state !== "waiting_attachments");
      if (last) select(last.id);
      else if (!event.repeat) void recall();
      return true;
    }
    if (owner.baseline !== input.value) return false;
    const history = owner.inputs.filter(item => item.state !== "waiting_attachments");
    const position = history.findIndex(item => item.id === owner.selected);
    if (key === "ArrowUp" && position === 0) {
      if (!owner.loadedHistory && !event.repeat) void recall(undefined, owner.selected);
      return true;
    }
    select(history[position + (key === "ArrowUp" ? -1 : 1)]?.id ?? null);
    return true;
  };

  const append = useCallback((id: string, text: string, skill?: ComposerSkill) => {
    if (!owner.live || owner.selected !== id) return Promise.reject(new Error(t("composer.draft.closed")));
    return changeEntries(entries => entries.map(entry => {
      if (entry.id !== id) return entry;
      if (entry.state === "queued" || entry.state === "submitting" || entry.state === "waiting_attachments") {
        throw new Error(t("chat.pending.editUnavailable"));
      }
      const content = entry.content ? `${entry.content}
${text}` : text;
      if (composerDraftExceedsLimit(content)) throw new Error(t("composer.draft.tooLong"));
      return { ...entry, content, state: "editing",
        skills: skill && !entry.skills.some(item => item.id === skill.id) ? [...entry.skills, skill] : entry.skills };
    })).then(() => {});
  }, [owner, changeEntries]);

  const edit = (id: string, update: (entry: ComposerInputEntry) => ComposerInputEntry) => {
    void changeEntries(entries => entries.map(entry => entry.id === id ? update(entry) : entry)).catch(() => {});
  };

  return {
    selected: owner.inputs.find(entry => entry.id === owner.selected),
    waitingAttachments: owner.inputs.filter(entry => entry.state === "waiting_attachments"),
    ready: owner.ready,
    navigate, saveCaret, edit, append, changeEntries,
    submissionForDraft: (revision: string) => revision
      ? owner.inputs.findLast(item => item.draftRevision === revision && item.state !== "editing") : undefined,
    leave: (id: string) => { if (owner.selected === id) select(null); },
    takeWaitingInput: async (id: string, clientId: string) => {
      const entries = await changeEntries(inputs => inputs.map(item => item.id === id && item.state === "waiting_attachments"
        && item.waitingClientId === clientId
        ? { ...item, state: "editing", operationId: undefined, draftRevision: undefined, waitingClientId: undefined } : item));
      if (entries.some(item => item.id === id && item.state === "editing" && !item.operationId)) select(id);
    },
    recallRecent: enabled && owner.ready ? recall : undefined,
    takeInOrder: (take: () => Promise<ComposerInputEntry>) => {
      const next = owner.withdrawals.then(async () => {
        const entry = await take();
        const entries = await changeEntries(inputs => {
          const known = inputs.find(item => entry.operationId && item.operationId === entry.operationId);
          return upsertComposerInput(inputs, { ...entry, id: known?.id ?? entry.id, previousMessageIds: known?.previousMessageIds });
        });
        select(entries.at(-1)?.id ?? null);
      });
      owner.withdrawals = next.catch(() => {});
      return next;
    },
  };
}
