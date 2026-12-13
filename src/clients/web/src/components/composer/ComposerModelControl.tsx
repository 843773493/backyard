import { t } from "../../../../shared/core/i18n/index.js";
import { useState, type ReactNode } from "react";
import TooltipButton from "../overlays/TooltipButton";

export default function ComposerModelControl({ name, isAgentDefault, invalid, pending, catalogLoading, catalogError, unconfirmed, disabled, onOpen }: {
  name?: string;
  isAgentDefault?: boolean;
  invalid: boolean;
  pending: boolean;
  catalogLoading?: boolean;
  catalogError?: string;
  unconfirmed: boolean;
  disabled?: boolean;
  onOpen(anchor?: HTMLButtonElement): void | Promise<void>;
}): ReactNode {
  const [open, setOpen] = useState(false);
  const label = unconfirmed ? t("composer.plan.retrySelection") : catalogLoading ? t("composer.model.loading") : invalid || !name ? t("composer.plan.choose")
    : isAgentDefault ? t("composer.plan.default") : name;
  const hint = unconfirmed ? label : catalogError ?? (catalogLoading ? label : invalid ? t("composer.plan.missing")
    : t("composer.plan.select", isAgentDefault && name && name !== label ? `${label} · ${name}` : label));
  return <div className="composer-model-control"><TooltipButton type="button"
    className={`composer-model-pill button-with-icon${invalid ? " configuration-error" : ""}`}
    tooltip={open ? undefined : hint} aria-label={hint} aria-busy={pending || catalogLoading} aria-disabled={pending || disabled}
    aria-haspopup={unconfirmed ? undefined : "listbox"} aria-expanded={unconfirmed ? undefined : open} onClick={async event => {
      if (pending || disabled) return;
      setOpen(true);
      try { await onOpen(event.shiftKey ? undefined : event.currentTarget); }
      finally { setOpen(false); }
    }}>
    <span className={`codicon codicon-${pending ? "loading codicon-modifier-spin" : unconfirmed ? "refresh" : invalid ? "warning composer-picker-warning" : "layers"} composer-picker-button-icon`} aria-hidden="true" />
    <span className="composer-model-label button-label">{label}</span>
    {!unconfirmed && <span className="codicon codicon-chevron-down composer-picker-chevron" aria-hidden="true" />}
  </TooltipButton></div>;
}
