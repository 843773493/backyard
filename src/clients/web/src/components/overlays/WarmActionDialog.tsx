import PanelFeedback from '../feedback/PanelFeedback.js';
import { ActionButton } from '../feedback/ActionButton.js';
import { t } from "../../../../shared/core/i18n/index.js";
import { useEffect, useId, useState, type ReactNode } from "react";
import { errorMessage } from "../../utils/errorMessage";
import ModalDialog from "./ModalDialog";

interface WarmActionDialogProps {
  open: boolean;
  title: string;
  description?: string;
  problem?: string;
  inputLabel?: string;
  initialValue?: string;
  inputMaxLength?: number;
  inputMultiline?: boolean;
  confirmText: string;
  danger?: boolean;
  confirmDisabled?: boolean;
  closeOnConfirm?: boolean;
  busy?: boolean;
  children?: ReactNode;
  onClose: () => void;
  onConfirm: (value: string) => Promise<void>;
}

export function DialogActions({ pending, disabled, danger, label, onClose }: {
  pending: boolean; disabled?: boolean; danger?: boolean; label: string; onClose: () => void;
}) {
  return <footer className="workspace-dialog-actions">
    <button type="button" disabled={pending} onClick={onClose}>{t("dialogs.cancel")}</button>
    <ActionButton type="submit" className={danger ? "workspace-dialog-danger" : "workspace-dialog-primary"}
      busy={pending} disabled={disabled} label={label} />
  </footer>;
}

export default function WarmActionDialog({
  open,
  title,
  description,
  problem,
  inputLabel,
  initialValue = "",
  inputMaxLength = 200,
  inputMultiline = false,
  confirmText,
  danger = false,
  confirmDisabled = false,
  closeOnConfirm = true,
  busy = false,
  children,
  onClose,
  onConfirm,
}: WarmActionDialogProps) {
  const [value, setValue] = useState(initialValue);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const titleId = useId();
  const pending = submitting || busy;

  useEffect(() => {
    if (!open) {
      return;
    }
    setValue(initialValue);
    setSubmitting(false);
    setError(null);
  }, [initialValue, open]);

  if (!open) {
    return null;
  }

  const normalizedValue = value.trim();
  const submit = async () => {
    if (pending || confirmDisabled) return;
    if (inputLabel && !normalizedValue) {
      setError(t("dialogs.fieldRequired", inputLabel));
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onConfirm(normalizedValue);
      if (closeOnConfirm) onClose();
    } catch (submitError) {
      setError(errorMessage(submitError));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <ModalDialog
      className={`workspace-dialog workspace-action-dialog${inputMultiline ? " workspace-action-dialog-multiline" : ""}`}
      labelledBy={titleId} initialFocus=".workspace-dialog-wide :is(input, textarea)"
      dismissOnBackdrop busy={pending} onClose={onClose}
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <header className="workspace-dialog-header">
          <h2 id={titleId}>{title}</h2>
          {(error || problem) && <PanelFeedback message={[error, problem].filter(Boolean).join("\n")} />}
          <button
            type="button"
            className="workspace-dialog-icon-button"
            aria-label={t("dialogs.close")}
            disabled={pending}
            onClick={onClose}
          >
            ×
          </button>
        </header>
        {description ? <p className="workspace-action-dialog-description">{description}</p> : null}
        {inputLabel ? (
          <div className="workspace-dialog-grid">
            <label className="workspace-dialog-wide">
              <span>{inputLabel}</span>
              {inputMultiline ? (
                <textarea
                  value={value}
                  disabled={pending}
                  maxLength={inputMaxLength}
                  rows={7}
                  onChange={(event) => {
                    setValue(event.target.value);
                    setError(null);
                  }}
                />
              ) : (
                <input
                  value={value}
                  disabled={pending}
                  maxLength={inputMaxLength}
                  onChange={(event) => {
                    setValue(event.target.value);
                    setError(null);
                  }}
                />
              )}
            </label>
          </div>
        ) : null}
        {children ? <fieldset className="workspace-dialog-grid" disabled={pending}>{children}</fieldset> : null}
        <DialogActions pending={pending} disabled={confirmDisabled || Boolean(inputLabel && !normalizedValue)}
          label={confirmText} danger={danger} onClose={onClose} />
      </form>
    </ModalDialog>
  );
}
