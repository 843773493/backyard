import { t } from "../../../../shared/core/i18n/index.js";
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { subscribeBrowserViews } from "../../state/browserViewStore";
import { composerDraftExceedsLimit, EMPTY_COMPOSER_DRAFT, readComposerDraft, updateComposerDraft,
  type ComposerDefaultDraft } from "../../state/composerDrafts/storage";
import { errorMessage } from "../../utils/errorMessage";

import type { ComposerSkill } from "../../api/composerReferences";

export interface ComposerDraftController {
  append(text: string, skill?: ComposerSkill): Promise<void>;
}

export function useComposerDraft(key: string | null, onError: (message: string) => void) {
  const owner = useMemo(() => ({ key, active: false, ready: false, value: EMPTY_COMPOSER_DRAFT, revision: 0,
    writes: Promise.resolve(), restoring: Promise.resolve() }), [key]);
  const [, render] = useState(0);
  const refresh = () => render(value => value + 1);
  const report = useRef(onError); report.current = onError;
  useLayoutEffect(() => {
    let alive = true;
    owner.active = true;
    const read = () => {
      const revision = owner.revision;
      return readComposerDraft(owner.key).then(value => {
        if (!alive) return;
        owner.ready = true;
        if (owner.revision === revision) owner.value = value;
        refresh();
      });
    };
    const failed = (error: unknown) => { if (alive) report.current(t("composer.draft.unsaved", errorMessage(error))); };
    owner.restoring = read();
    void owner.restoring.catch(failed);
    const unsubscribe = subscribeBrowserViews(changed => {
      if (!owner.ready || changed !== `draft:${owner.key}`) return;
      const writes = owner.writes;
      void writes.then(() => { if (alive && owner.writes === writes) return read(); }).catch(failed);
    });
    return () => { alive = false; owner.active = false; unsubscribe(); };
  }, [owner]);

  const edit = useCallback((update: (draft: ComposerDefaultDraft) => ComposerDefaultDraft, acceptedRevision?: string) => {
    if (!owner.active) return Promise.reject(new Error(t("composer.draft.closed")));
    const apply = (current: ComposerDefaultDraft) =>
      update(current.revision === acceptedRevision ? EMPTY_COMPOSER_DRAFT : current);
    const before = owner.value;
    const value = apply(before);
    if (value === before) return Promise.resolve();
    owner.value = value;
    const revision = ++owner.revision;
    refresh();
    const write = owner.writes.then(async () => {
      await owner.restoring;
      if (composerDraftExceedsLimit(value.content)) throw new Error(t("composer.draft.tooLong"));
      if (!owner.key) return;
      let skipped = false;
      const committed = await updateComposerDraft(owner.key, current => {
        const next = apply(current);
        skipped = next === current;
        return next;
      });
      if (skipped && owner.active && owner.revision === revision) {
        // 另一窗口可能已提交新版本；事务拒绝本次写入时，收回乐观修改。
        owner.value = committed;
        refresh();
      }
    });
    owner.writes = write.catch(error => {
      if (owner.active && owner.revision === revision) report.current(t("composer.draft.unsaved", errorMessage(error)));
    });
    return write;
  }, [owner]);

  const append = useCallback((text: string, skill?: ComposerSkill, acceptedRevision?: string) => {
    const revision = crypto.randomUUID();
    return edit(draft => ({ ...draft, revision,
      skills: skill && !draft.skills.some(item => item.id === skill.id) ? [...draft.skills, skill] : draft.skills,
      content: draft.content ? `${draft.content}\n${text}` : text }), acceptedRevision);
  }, [edit]);
  const setCaret = useCallback((caret: [number, number]) => {
    const revision = owner.value.revision;
    if (!owner.ready || !revision || owner.value.caret?.[0] === caret[0] && owner.value.caret[1] === caret[1]) return;
    void edit(draft => draft.revision === revision ? { ...draft, caret } : draft).catch(() => {});
  }, [owner, edit]);

  // 冻结事务已经清理磁盘版本；同步交接当前页面，避免等下一次订阅读回。
  const forgetFrozen = (revision: string) => {
    if (!owner.active || owner.value.revision !== revision) return;
    owner.revision++;
    owner.value = EMPTY_COMPOSER_DRAFT;
    refresh();
  };

  return { value: owner.value, ready: owner.ready, edit, setCaret, forgetFrozen,
    append: owner.ready ? append : undefined,
    flush: () => owner.writes,
  };
}
