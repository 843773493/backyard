import { gatewayWorkspaceKey, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { sessionScopeKey } from "../session/sessionScope";
import { readBrowserView, updateBrowserView, updateBrowserViews } from "../browserViewStore";
import type { ComposerSkill } from "../../api/composerReferences";
import type { MessageRunRequest } from "../../types/backend";
import { attachmentsFromMessage, restoreComposerAttachments, type ComposerAttachment } from "./attachments";

const MAX_COMPOSER_DRAFT_LENGTH = 100_000;
const NEW_SESSION_DRAFT_ID = "__new_session_draft__";

export function composerDraftScopeKey(
  workspaceId: string | null,
  sessionId: string | null,
  browserScope?: string | null,
  threadId?: string,
): string | null {
  if (!workspaceId) return null;
  const prefix = browserScope ? `${browserScope}::` : "";
  const sessionKey = `${prefix}${sessionScopeKey(gatewayWorkspaceKey(workspaceOwnerFromKey(workspaceId)), sessionId ?? NEW_SESSION_DRAFT_ID)}`;
  return threadId === undefined ? sessionKey : `${sessionKey}::thread:${encodeURIComponent(threadId)}`;
}

export interface ComposerDefaultDraft {
  version: 1;
  revision: string;
  content: string;
  attachments: ComposerAttachment[];
  skills: ComposerSkill[];
  caret?: [number, number];
}

export const EMPTY_COMPOSER_DRAFT: ComposerDefaultDraft = {
  version: 1, revision: "", content: "", attachments: [], skills: [],
};

function parseComposerDraft(value: unknown): ComposerDefaultDraft {
  if (value === undefined) return EMPTY_COMPOSER_DRAFT;
  if (typeof value === "object" && value && "version" in value && value.version === 1
    && "revision" in value && typeof value.revision === "string"
    && "content" in value && typeof value.content === "string"
    && "attachments" in value && Array.isArray(value.attachments)
    && "skills" in value && Array.isArray(value.skills)) return value as ComposerDefaultDraft;
  throw new Error("Composer 草稿格式无法识别，原记录已保留，拒绝覆盖或删除");
}

function hasDraft(draft: ComposerDefaultDraft): boolean {
  return Boolean(draft.content || draft.attachments.length || draft.skills.length);
}

export async function readComposerDraft(scope: string | null): Promise<ComposerDefaultDraft> {
  if (!scope) return EMPTY_COMPOSER_DRAFT;
  const key = composerDraftKey(scope);
  // 同一事务消费旧版分开保存的正文、附件和技能，空草稿仍可删除。
  const draft = await updateBrowserView<unknown>(key, (current, [attachments, skills]) => {
    if (current !== undefined && typeof current !== "string") return parseComposerDraft(current);
    if (attachments !== undefined && !Array.isArray(attachments) || skills !== undefined && !Array.isArray(skills)) {
      throw new Error("Composer 草稿格式无法识别，原记录已保留，拒绝覆盖或删除");
    }
    const migrated: ComposerDefaultDraft = {
      version: 1, revision: crypto.randomUUID(), content: current ?? "",
      attachments: attachments ? restoreComposerAttachments(attachments as ComposerAttachment[]) : [],
      skills: (skills ?? []) as ComposerSkill[],
    };
    return hasDraft(migrated) ? migrated : undefined;
  }, [`attachments:${scope}`, `draft-skills:${scope}`]);
  const current = parseComposerDraft(draft);
  return { ...current, attachments: restoreComposerAttachments(current.attachments) };
}

/** 超限时界面继续持有输入，同时由调用方明确提示尚未保存。 */
export function composerDraftExceedsLimit(content: string): boolean {
  return content.length > MAX_COMPOSER_DRAFT_LENGTH;
}

export async function updateComposerDraft(scope: string | null,
  update: (current: ComposerDefaultDraft) => ComposerDefaultDraft): Promise<ComposerDefaultDraft> {
  if (!scope) return EMPTY_COMPOSER_DRAFT;
  const value = await updateBrowserView<unknown>(composerDraftKey(scope), raw => {
    const draft = parseComposerDraft(raw);
    const next = update(draft);
    if (next === draft) return raw;
    if (composerDraftExceedsLimit(next.content)) throw new Error(`Composer 草稿长度不能超过 ${MAX_COMPOSER_DRAFT_LENGTH} 个字符`);
    return hasDraft(next) ? next : undefined;
  });
  return parseComposerDraft(value);
}

export interface ComposerInputEntry {
  id: string;
  content: string;
  attachments: ComposerAttachment[];
  skills: ComposerSkill[];
  state: "recent" | "editing" | "waiting_attachments" | "submitting" | "queued";
  createdAt?: string;
  operationId?: string;
  waitingClientId?: string;
  messageId?: string;
  draftRevision?: string;
  previousMessageIds?: string[];
}

const RECENT_INPUT_LIMIT = 20;

export function compactComposerInputs(entries: ComposerInputEntry[]): ComposerInputEntry[] {
  const seen = new Set<string>();
  let recent = 0;
  return entries.slice().reverse().filter(entry => {
    if (seen.has(entry.id)) return false;
    seen.add(entry.id);
    return entry.state !== "recent" || recent++ < RECENT_INPUT_LIMIT;
  }).reverse();
}

export function upsertComposerInput(entries: ComposerInputEntry[], entry: ComposerInputEntry): ComposerInputEntry[] {
  return compactComposerInputs([...entries.filter(item => item.id !== entry.id), entry]);
}

export interface ComposerInputList {
  version: 1;
  entries: ComposerInputEntry[];
  selected: string | null;
}

export function composerDraftKey(scope: string): string {
  return `draft:${scope}`;
}

export function composerInputsKey(scope: string): string {
  return `composer-inputs:${scope}`;
}

export async function waitForComposerAttachments(scope: string, entry: ComposerInputEntry): Promise<void> {
  await updateBrowserViews([composerInputsKey(scope), composerDraftKey(scope)], ([rawList, rawDraft]) => {
    const list = rawList as ComposerInputList | undefined;
    const draft = parseComposerDraft(rawDraft);
    if (entry.draftRevision !== undefined && draft.revision !== entry.draftRevision) {
      throw new Error("准备附件时草稿已变化，请重新发送");
    }
    const selected = list?.entries.find(item => item.id === entry.id);
    if (entry.draftRevision === undefined && (!selected || list?.selected !== entry.id
        || selected.state !== "editing" && selected.state !== "recent")) {
      throw new Error("准备附件时编辑输入已变化，请重新发送");
    }
    return [{
      version: 1,
      entries: upsertComposerInput(list?.entries ?? [], { ...entry, state: "waiting_attachments" }),
      selected: list?.selected === entry.id ? null : list?.selected ?? null,
    } satisfies ComposerInputList, entry.draftRevision === undefined ? rawDraft : undefined];
  });
}

// 已在本机等待上传的输入按发起窗口领取，其余输入随提交在同一事务中写入。
export type ComposerSubmissionSource = string | ComposerInputEntry;

export function freezeComposerInput(list: ComposerInputList | undefined, rawDraft: unknown, request: MessageRunRequest,
  source?: ComposerSubmissionSource) {
  const waitingClientId = typeof source === "string" ? source : undefined;
  if (typeof source === "object") {
    if (source.operationId !== request.operation_id || source.content !== request.message.content
        || source.state !== "editing") throw new Error("待冻结的输入与消息不一致");
    const previous = list?.entries.find(item => item.id === source.id);
    if (previous && previous.state !== "editing" && previous.state !== "recent") {
      throw new Error("原输入已提交，请检查队列");
    }
    list = { version: 1, entries: upsertComposerInput(list?.entries ?? [], source), selected: list?.selected ?? null };
  }
  const expected = waitingClientId ? "waiting_attachments" : "editing";
  const entry = list?.entries.find(item => item.operationId === request.operation_id && item.state === expected);
  const files = request.message.attachments ?? [];
  if (waitingClientId && (!entry || entry.waitingClientId !== waitingClientId
    || entry.content !== request.message.content || entry.attachments.length !== files.length
    || entry.attachments.some((item, index) => item.uploadState || item.transfer || !item.directory_uri
      || item.file_id !== files[index]?.file_id || item.directory_uri !== files[index]?.directory_uri))) {
    throw new Error("原输入已取回、撤回或仍在等待附件");
  }
  if (!list || !entry) return [list, rawDraft] as const;
  const frozen = { ...list, entries: list.entries.map(item => item === entry
    ? { ...item, state: "submitting" as const } : item) };
  return [
    list.selected === entry.id ? { ...frozen, selected: null } : frozen,
    entry.draftRevision && parseComposerDraft(rawDraft).revision === entry.draftRevision ? undefined : rawDraft,
  ] as const;
}

export function changeComposerSubmissionState(list: ComposerInputList | undefined, operationId: string,
  state: "submitting" | "editing"): ComposerInputList | undefined {
  const expected = state === "submitting" ? "editing" : "submitting";
  if (!list?.entries.some(item => item.operationId === operationId && item.state === expected)) return list;
  return { ...list, entries: list.entries.map(item => item.operationId === operationId && item.state === expected
    ? { ...item, state } : item) };
}

export function replaceRejectedComposerSubmission(list: ComposerInputList | undefined, operationId: string,
  request: MessageRunRequest, createdAt: string): ComposerInputList | undefined {
  const entry = list?.entries.find(item => item.operationId === operationId && item.state === "editing");
  if (!list || !entry) return list;
  return { ...list, entries: upsertComposerInput(list.entries, {
    ...entry, operationId: request.operation_id, state: "submitting", createdAt,
    content: request.message.content, attachments: attachmentsFromMessage(request.message.attachments ?? []),
    skills: entry.skills.filter(skill => request.message.skill_selection?.skill_refs.includes(skill.id)
      || request.message.skill_selection?.plugin_refs?.includes(skill.id)),
    draftRevision: undefined,
  }) };
}

export async function readComposerInputs(scope: string | null): Promise<ComposerInputList> {
  const key = scope ? composerInputsKey(scope) : undefined;
  const raw = key ? await readBrowserView<ComposerInputList>(key) : undefined;
  const ordered = compactComposerInputs(raw?.entries ?? []);
  if (key && raw && ordered.length < raw.entries.length) {
    // 展示直接采用最新项，后台清理用事务内的现值，避免覆盖另一窗口的修改。
    void updateBrowserView<ComposerInputList>(key, current => {
      if (!current) return current;
      const entries = compactComposerInputs(current.entries);
      return entries.length < current.entries.length ? { ...current, entries } : current;
    }).catch(() => {});
  }
  const entries = ordered.map(entry => ({
    ...entry, attachments: restoreComposerAttachments(entry.attachments),
  }));
  return { version: 1, entries, selected: raw?.selected ?? null };
}

export async function updateComposerInputs(scope: string | null,
  update: (entries: ComposerInputEntry[]) => ComposerInputEntry[]): Promise<ComposerInputEntry[]> {
  if (!scope) return [];
  const updated = await updateBrowserView<ComposerInputList>(composerInputsKey(scope), previous => {
    const current = previous?.entries ?? [];
    const next = update(current);
    if (next === current) return previous;
    return next.length ? { version: 1, entries: compactComposerInputs(next), selected: previous?.selected ?? null } : undefined;
  });
  return updated?.entries ?? [];
}

export async function selectComposerInput(scope: string | null, selected: string | null): Promise<void> {
  if (scope) await updateBrowserView<ComposerInputList>(composerInputsKey(scope), current =>
    current && current.selected !== selected ? { ...current, selected } : current);
}

/** 同一事务结算列表并清理对应的草稿版本。 */
export async function acceptComposerInput(
  scope: string, operationId: string, messageId: string, queued: boolean,
): Promise<void> {
  await updateBrowserViews([composerInputsKey(scope), composerDraftKey(scope)], ([rawList, rawDraft]) => {
    const list = rawList as ComposerInputList | undefined;
    const entry = list?.entries.find(item => item.operationId === operationId
      && (item.state === "submitting" || !queued && item.state === "queued"));
    if (!list || !entry) return [rawList, rawDraft];
    // 两个界面订阅读回可能先后到达，已结算的输入仍可识别旧的草稿版本。
    const settled: ComposerInputEntry = { ...entry, messageId, state: queued ? "queued" : "recent" };
    return [
      { ...list, entries: compactComposerInputs(list.entries.map(item => item === entry ? settled : item)) },
      entry.draftRevision && parseComposerDraft(rawDraft).revision === entry.draftRevision ? undefined : rawDraft,
    ];
  });
}
