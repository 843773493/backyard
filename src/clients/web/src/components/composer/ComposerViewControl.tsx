import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import {
  VIEW_OPTIONS,
  type ViewOption,
} from "../../state/contentViews";
import type { ConversationContentView } from "../../types/frontend";
import AnchoredOverlay from "../overlays/AnchoredOverlay";

export default function ComposerViewControl({
  controlRef,
  currentView,
  selectedView,
  disabled,
  open,
  onToggle,
  onClose,
  onSelect,
  onKeyDown,
}: {
  controlRef: React.RefObject<HTMLDivElement>;
  currentView: ViewOption;
  selectedView: ConversationContentView;
  disabled?: boolean;
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  onSelect: (view: ConversationContentView) => void;
  onKeyDown: (event: React.KeyboardEvent<HTMLDivElement>) => void;
}): React.ReactNode {
  return (
    <div
      ref={controlRef}
      className="composer-view-control"
      onKeyDown={onKeyDown}
    >
      <button
        id="viewModeButton"
        type="button"
        className="composer-icon-button composer-view-button"
        disabled={disabled}
        onClick={onToggle}
        title={t("composer.view.openDetail", currentView.label, currentView.description)}
        aria-label={t("composer.view.open", currentView.label)}
        aria-haspopup="menu"
        aria-expanded={open}
      >
        <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
          <path
            d="M2.5 4.5A1.5 1.5 0 0 1 4 3h8a1.5 1.5 0 0 1 1.5 1.5v7A1.5 1.5 0 0 1 12 13H4a1.5 1.5 0 0 1-1.5-1.5v-7Zm3 0v7M7.5 6h4M7.5 8.5h4"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
      <AnchoredOverlay
        open={open}
        anchorRef={controlRef}
        placement="top-start"
        onClose={onClose}
      >
        <div className="composer-view-menu" role="menu">
          {VIEW_OPTIONS.map((option) => (
            <button
              key={option.id}
              type="button"
              className={`composer-view-menu-item${
                option.id === selectedView ? " active" : ""
              }`}
              role="menuitemradio"
              aria-checked={option.id === selectedView}
              title={option.description}
              onClick={() => onSelect(option.id)}
            >
              <span className="composer-view-menu-label">{option.label}</span>
              <span className="composer-view-menu-description">
                {option.description}
              </span>
            </button>
          ))}
        </div>
      </AnchoredOverlay>
    </div>
  );
}
