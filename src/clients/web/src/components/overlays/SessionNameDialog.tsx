import { t } from "../../../../shared/core/i18n/index.js";
import React, { useEffect, useId, useRef, useState } from 'react';
import ModalDialog from "./ModalDialog";
import { errorMessage } from "../../utils/errorMessage";
import { SESSION_TITLE_MAX_COLUMNS, sessionTitleExceedsColumnLimit } from "../../utils/sessionTitle";

interface SessionNameDialogProps {
  open: boolean;
  title: string;
  label: string;
  initialValue: string;
  confirmText: string;
  submitting: boolean;
  error: string | null;
  onCancel: () => void;
  onSubmit: (title: string, expectedRevision?: number) => void;
  suggest?: (signal: AbortSignal) => Promise<{ title: string; revision: number }>;
}

export default function SessionNameDialog({
  open,
  title,
  label,
  initialValue,
  confirmText,
  submitting,
  error,
  onCancel,
  onSubmit,
  suggest,
}: SessionNameDialogProps): React.ReactNode {
  const [draft, setDraft] = useState(initialValue);
  const [localError, setLocalError] = useState('');
  const [suggesting, setSuggesting] = useState(false);
  const targetRevision = useRef<number>();
  const suggestionRequest = useRef<AbortController>();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const inputId = useId();

  useEffect(() => {
    if (!open) {
      return;
    }

    setDraft(initialValue);
    targetRevision.current = undefined;
    setLocalError('');
    setSuggesting(false);
    inputRef.current?.select();
    return () => suggestionRequest.current?.abort();
  }, [initialValue, open]);

  const requestSuggestion = (generate: NonNullable<SessionNameDialogProps["suggest"]>) => {
    suggestionRequest.current?.abort();
    const request = new AbortController();
    suggestionRequest.current = request;
    setSuggesting(true);
    setLocalError('');
    void generate(request.signal).then(({ title: proposed, revision }) => {
      if (!request.signal.aborted) {
        targetRevision.current = revision;
        setDraft(proposed);
      }
    }).catch(cause => {
      if (!request.signal.aborted) setLocalError(errorMessage(cause));
    }).finally(() => {
      if (!request.signal.aborted) setSuggesting(false);
    });
  };

  if (!open) {
    return null;
  }

  const normalizedDraft = draft.trim();
  const overLimit = sessionTitleExceedsColumnLimit(normalizedDraft);
  const message = overLimit ? t("dialogs.sessionNameTooWide", SESSION_TITLE_MAX_COLUMNS) : localError || error;
  const confirmDisabled = submitting || !normalizedDraft || overLimit;
  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!normalizedDraft) {
      setLocalError(t("dialogs.sessionNameRequired"));
      return;
    }
    if (overLimit) return;
    setLocalError('');
    suggestionRequest.current?.abort();
    setSuggesting(false);
    onSubmit(normalizedDraft, targetRevision.current);
  };

  return (
    <ModalDialog className="compact-dialog" labelledBy={`${inputId}-title`}
      initialFocus="input" dismissOnBackdrop busy={submitting} onClose={onCancel}
    >
      <form
        onSubmit={handleSubmit}
      >
        <div className="session-name-header">
          <h2 id={`${inputId}-title`}>{title}</h2>
          <button
            type="button"
            className="session-name-close"
            aria-label={t("dialogs.close")}
            disabled={submitting}
            onClick={onCancel}
          >
            ×
          </button>
        </div>
        <label className="session-name-field" htmlFor={inputId}>
          <span>{label}</span>
          <input
            ref={inputRef}
            id={inputId}
            value={draft}
            disabled={submitting}
            aria-invalid={overLimit}
            aria-describedby={message ? `${inputId}-error` : undefined}
            required
            onChange={(event) => {
              suggestionRequest.current?.abort();
              setSuggesting(false);
              setDraft(event.target.value);
              setLocalError('');
            }}
          />
        </label>
        {message ? <div id={`${inputId}-error`} className="session-name-error" role="status">{message}</div> : null}
        <div className="compact-dialog-actions">
          {suggest ? <button type="button" disabled={submitting || suggesting} onClick={() => requestSuggestion(suggest)}>
            {t(suggesting ? 'navigation.sessions.suggestingName' : 'navigation.sessions.suggestName')}
          </button> : null}
          <button type="button" disabled={submitting} onClick={onCancel}>
            {t("dialogs.cancel")}
          </button>
          <button type="submit" className="session-name-confirm" disabled={confirmDisabled}>
            {submitting ? t("dialogs.saving") : confirmText}
          </button>
        </div>
      </form>
    </ModalDialog>
  );
}
