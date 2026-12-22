import { useEffect, useRef, type RefObject } from "react";
import AnchoredOverlay from "../overlays/AnchoredOverlay";

export interface ComposerSuggestion {
  id: string;
  command: string;
  title: string;
  description?: string;
  disabled?: boolean;
}

export default function ComposerSuggestionMenu<T extends ComposerSuggestion>({
  label, options, activeIndex, anchorRef, onSelect, empty, onClose, hint,
}: {
  label: string;
  options: T[];
  activeIndex: number;
  anchorRef: RefObject<HTMLTextAreaElement | null>;
  onSelect: (option: T) => void;
  empty: { command: string; title: string; description?: string };
  onClose?: () => void;
  hint?: string;
}) {
  const active = useRef<HTMLButtonElement>(null);
  useEffect(() => { active.current?.scrollIntoView?.({ block: "nearest" }); }, [activeIndex]);
  return <AnchoredOverlay open anchorRef={anchorRef} placement="top-start"
    dismissible={Boolean(onClose)} onClose={onClose ?? (() => undefined)}>
    <div className="composer-slash-menu">
      <div className="composer-slash-options panel-scroll-body" role="listbox" aria-label={label}>
        {options.length ? options.map((option, index) => (
          <button key={option.id} ref={index === activeIndex ? active : undefined} type="button" tabIndex={-1}
            className={`composer-slash-menu-item${index === activeIndex && !option.disabled ? " active" : ""}${option.disabled ? " disabled" : ""}`}
            role="option" aria-selected={index === activeIndex} disabled={option.disabled}
            onMouseDown={event => event.preventDefault()} onClick={() => onSelect(option)}>
            <span className="composer-slash-command">{option.command}</span>
            <span className="composer-slash-copy">
              <span className="composer-slash-title">{option.title}</span>
              {option.description && <span className="composer-slash-description">{option.description}</span>}
            </span>
          </button>
        )) : <div className="composer-slash-empty" role="option" aria-selected={false} aria-disabled="true">
          <span className="composer-slash-command">{empty.command}</span>
          <span className="composer-slash-copy" role="status">
            <span className="composer-slash-title">{empty.title}</span>
            {empty.description && <span className="composer-slash-description">{empty.description}</span>}
          </span>
        </div>}
      </div>
      {hint && options.length > 0 && <div className="composer-slash-more picker-footer">{hint}</div>}
    </div>
  </AnchoredOverlay>;
}
