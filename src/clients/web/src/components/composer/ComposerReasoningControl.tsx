import { t } from "../../../../shared/core/i18n/index.js";
import { useEffect, useState, type ReactNode, type RefObject } from "react";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import TooltipButton from "../overlays/TooltipButton";

const EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;

/** Composer 本次发送的思考强度；默认不覆盖 Agent 与模型配置。 */
export default function ComposerReasoningControl({ controlRef, value, disabled, open, onToggle, onClose, onSelect }: {
  controlRef: RefObject<HTMLDivElement>;
  value?: string;
  disabled?: boolean;
  open: boolean;
  onToggle(): void;
  onClose(): void;
  onSelect(value: string | undefined): void;
}): ReactNode {
  const [pending, setPending] = useState(false);
  useEffect(() => { if (!open) setPending(false); }, [open]);
  const label = value ? t(`configuration.reasoningEffort.${value}`) : t("composer.reasoning.default");
  const hint = t("composer.reasoning.hint", label);
  return <div ref={controlRef} className="composer-agent-control">
    <TooltipButton type="button" className="composer-agent-button button-with-icon" tooltip={open ? undefined : hint}
      aria-label={hint} aria-haspopup="dialog" aria-expanded={open} aria-busy={pending}
      disabled={pending || disabled} onClick={onToggle}>
      <span className="codicon codicon-lightbulb composer-picker-button-icon" aria-hidden="true" />
      <span className="composer-agent-label button-label">{label}</span>
      <span className="codicon codicon-chevron-down composer-picker-chevron" aria-hidden="true" />
    </TooltipButton>
    <AnchoredOverlay open={open} anchorRef={controlRef} placement="top-end" manageFocus onClose={onClose}>
      <div className="composer-agent-menu" role="dialog" aria-label={t("composer.reasoning.select")}>
        <div className="composer-agent-menu-list">
          {[undefined, ...EFFORTS].map(level => <button key={level ?? "default"} type="button"
            className="composer-agent-menu-item" aria-pressed={level === value}
            onClick={() => { setPending(true); onSelect(level); }}>
            <span className="codicon codicon-check" aria-hidden="true" />
            <span className="composer-agent-menu-label">{level ? t(`configuration.reasoningEffort.${level}`) : t("composer.reasoning.default")}</span>
          </button>)}
        </div>
      </div>
    </AnchoredOverlay>
  </div>;
}
