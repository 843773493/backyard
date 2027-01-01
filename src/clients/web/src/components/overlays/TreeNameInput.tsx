import { useLayoutEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { errorMessage } from "../../utils/errorMessage";

export default function TreeNameInput({ name, submit, close }: {
  name: string; submit: (value: string) => Promise<void>; close: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const cancel = () => {
    const tree = input.current?.closest('[role="tree"]');
    close();
    tree?.ownerDocument.defaultView?.requestAnimationFrame(() => {
      tree.querySelector<HTMLElement>('[data-selection-key][data-focused]')?.focus({ preventScroll: true });
    });
  };
  useLayoutEffect(() => { input.current?.focus(); input.current?.select(); }, []);
  return <form className="tree-name-input" onSubmit={event => {
    event.preventDefault();
    if (busy || !input.current) return;
    const value = input.current.value;
    if (value === name) { cancel(); return; }
    setBusy(true);
    void submit(value).then(close, reason => {
      setError(errorMessage(reason));
      setBusy(false);
      input.current?.focus();
    });
  }}>
    <input ref={input} aria-label={t("tree.rename", name)} defaultValue={name} readOnly={busy} required
      aria-invalid={!!error} onKeyDown={event => {
        event.stopPropagation();
        if (event.nativeEvent.isComposing || busy || event.key !== "Escape") return;
        event.preventDefault();
        cancel();
      }} />
    {error && <span role="alert">{error}</span>}
  </form>;
}
