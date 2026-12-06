import { useEffect, useId, useState, type KeyboardEvent, type RefObject } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { listComposerSkills, searchComposerFiles, type ComposerSkill } from "../../api/composerReferences";
import { errorMessage } from "../../utils/errorMessage";
import ComposerSuggestionMenu from "./ComposerSuggestionMenu";
import TooltipButton from "../overlays/TooltipButton";

const MAX_SKILLS = 8;
const MAX_QUERY = 256;

export function messageSkills(metadata: Record<string, unknown> | undefined): ComposerSkill[] {
  const value = metadata?.message_skills;
  return Array.isArray(value) ? value.filter((item): item is ComposerSkill =>
    item !== null && typeof item === "object" && typeof item.id === "string" && typeof item.name === "string") : [];
}

type ReferenceToken = { prefix: "@" | "$"; query: string; start: number; end: number };
type Option = { id: string; command: string; title: string; description?: string; disabled?: boolean };

export function composerReferenceAt(input: string, start: number, end: number): ReferenceToken | undefined {
  if (start !== end) return;
  const match = /(?:^|\s)([@$])([^\s@$]{0,256})$/u.exec(input.slice(0, start));
  if (!match) return;
  const prefix = match[1] === "@" ? "@" : "$";
  return { prefix, query: match[2]!, start: start - match[2]!.length - 1,
    end: start + (input.slice(start).match(/^[^\s@$]*/u)?.[0].length ?? 0) };
}

export function useComposerReferences({
  port, workspace, scope, text, setText, skills, setSkills, anchorRef, disabled,
}: {
  port: number; workspace: string | null | undefined; scope: string | null;
  text: string; setText: (text: string) => void;
  skills: ComposerSkill[]; setSkills: React.Dispatch<React.SetStateAction<ComposerSkill[]>>;
  anchorRef: RefObject<HTMLTextAreaElement | null>; disabled?: boolean;
}) {
  const [cursor, setCursor] = useState<{ scope: string | null; start: number; end: number }>();
  const [closed, setClosed] = useState<string>();
  const [activeIndex, setActiveIndex] = useState(0);
  const [result, setResult] = useState<{ key: string; options: Option[]; error?: string }>();
  const editorId = useId();
  const token = !disabled && workspace && cursor && cursor.scope === scope
    ? composerReferenceAt(text, cursor.start, cursor.end) : undefined;
  const prefix = token?.prefix;
  const query = token?.query;
  const key = token ? JSON.stringify([editorId, scope, workspace, token.start, prefix, query]) : undefined;
  const open = key !== undefined && key !== closed;
  const queryReady = query !== undefined && query.length <= MAX_QUERY && (prefix === "$" || query.length > 0);
  useEffect(() => {
    if (!open || !key || !workspace || !queryReady || query === undefined) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      const request = prefix === "$"
        ? listComposerSkills(port, workspace, query, controller.signal).then(items =>
          items.map(item => ({ id: item.id, command: "$", title: item.name, description: item.description })))
        : searchComposerFiles(port, workspace, query, controller.signal).then(page =>
          page.entries.map(item => {
            const uri = item.canonical_uri ?? item.uri;
            const path = uri.slice(uri.indexOf("/resources/files/") + "/resources/files/".length).split("/").slice(1);
            return { id: uri, command: "@", title: path.map(segment => decodeURIComponent(segment)).join("/") };
          }));
      void request.then(options => {
        if (!controller.signal.aborted) { setActiveIndex(0); setResult({ key, options }); }
      }).catch((error: unknown) => {
        if (!controller.signal.aborted) setResult({ key, options: [], error: errorMessage(error) });
      });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [key, open, port, prefix, query, queryReady, workspace]);

  function capture(changed = false) {
    const element = anchorRef.current;
    if (!element) return;
    const { selectionStart: start, selectionEnd: end } = element;
    if (changed) setClosed(undefined);
    setCursor({ scope, start, end });
  }
  const current = open && result?.key === key ? result : undefined;
  const options = (current?.options ?? []).map(option => ({
    ...option, disabled: prefix === "$" && (skills.length >= MAX_SKILLS || skills.some(skill => skill.id === option.id)),
  }));
  const close = () => setClosed(key);
  function select(option: Option) {
    if (!token || option.disabled) return;
    const suffix = text.slice(token.end);
    const before = text.slice(0, token.start);
    const insertion = prefix === "$" ? "" : option.id + (/^\s/u.test(suffix) ? "" : " ");
    const next = before + insertion + suffix;
    if (prefix === "$") setSkills(previous => previous.length >= MAX_SKILLS || previous.some(skill => skill.id === option.id)
      ? previous : [...previous, { id: option.id, name: option.title }]);
    setText(next);
    close();
    const position = before.length + insertion.length;
    setCursor({ scope, start: position, end: position });
    // 受控 textarea 更新后再恢复光标；不向已切换的编辑器写入。
    const element = anchorRef.current;
    requestAnimationFrame(() => {
      if (!element || anchorRef.current !== element || element.value !== next) return;
      element.focus();
      element.setSelectionRange(position, position);
    });
  }
  const selectable = options.flatMap((option, index) => option.disabled ? [] : [index]);
  const active = selectable.includes(activeIndex) ? activeIndex : selectable[0] ?? -1;

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!open || event.nativeEvent.isComposing || event.keyCode === 229 || event.ctrlKey || event.metaKey || event.altKey) return false;
    if (event.key === "Escape") close();
    else if (!event.shiftKey && (event.key === "ArrowUp" || event.key === "ArrowDown") && selectable.length) {
      const position = selectable.indexOf(active);
      const step = event.key === "ArrowUp" ? -1 : 1;
      setActiveIndex(selectable[(position + step + selectable.length) % selectable.length]!);
    } else if (!event.shiftKey && event.key === "Tab" && options[active]) {
      select(options[active]);
    } else return false;
    event.preventDefault();
    event.stopPropagation();
    return true;
  }

  const label = t(prefix === "$" ? "composer.reference.skills" : "composer.reference.files");
  const empty = {
    command: prefix ?? "",
    title: !queryReady ? t("composer.reference.typePath") : !current ? t("composer.reference.loading")
      : current.error ? t("composer.reference.failed") : t("composer.reference.empty"),
    description: current?.error,
  };
  const menu = open ? <ComposerSuggestionMenu label={label} options={options} activeIndex={active}
    anchorRef={anchorRef} onSelect={select} empty={empty} onClose={close} hint={t("composer.reference.choose")} /> : null;
  return { capture, keyDown, menu, close, reset: () => { setCursor(undefined); setClosed(undefined); } };
}

export function ComposerSkillChips({ skills, onRemove, disabled }: {
  skills: ComposerSkill[]; onRemove?: (id: string) => void; disabled?: boolean;
}) {
  if (!skills.length) return null;
  return <div className="composer-skill-chips" aria-label={t("composer.reference.skills")}>
    {skills.map(skill => <span className="composer-skill-chip" key={skill.id}>
      <span className="composer-browser-element-name">{`$${skill.name}`}</span>
      {onRemove && <TooltipButton type="button" className="composer-browser-element-remove" disabled={disabled}
        aria-label={t("composer.reference.removeSkill", skill.name)} tooltip={t("composer.reference.removeSkill", skill.name)}
        onClick={() => onRemove(skill.id)}>
        <span className="codicon codicon-close" aria-hidden="true" />
      </TooltipButton>}
    </span>)}
  </div>;
}
