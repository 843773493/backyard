import { t } from "../../../../shared/core/i18n/index.js";
import React from "react";
import type { SlashCommandOption } from "../../state/slashCommands";
import AnchoredOverlay from "../overlays/AnchoredOverlay";

export default function ComposerSlashCommandMenu({
  query,
  commands,
  activeIndex,
  anchorRef,
  onSelect,
}: {
  query: string | null;
  commands: SlashCommandOption[];
  activeIndex: number;
  anchorRef: React.RefObject<HTMLTextAreaElement | null>;
  onSelect: (command: SlashCommandOption) => void;
}): React.ReactNode {
  if (query === null) {
    return null;
  }

  return (
    <AnchoredOverlay
      open
      anchorRef={anchorRef}
      placement="top-start"
      dismissible={false}
      onClose={() => undefined}
    >
    <div
      className="composer-slash-menu"
      role="listbox"
      aria-label={t("composer.slash.label")}
    >
      {commands.length > 0 ? (
        <>
          {commands.map((command, index) => (
            <button
              key={command.id}
              type="button"
              className={`composer-slash-menu-item${index === activeIndex && !command.disabled ? " active" : ""}${command.disabled ? " disabled" : ""}`}
              role="option"
              aria-selected={index === activeIndex}
              disabled={command.disabled}
              onMouseDown={event => event.preventDefault()}
              onClick={() => onSelect(command)}
            >
              <span className="composer-slash-command">{command.command}</span>
              <span className="composer-slash-copy">
                <span className="composer-slash-title">{command.title}</span>
                <span className="composer-slash-description">
                  {command.description}
                </span>
              </span>
            </button>
          ))}
          {commands.length > 8 ? (
            <div className="composer-slash-more" role="presentation">
              {t("composer.slash.more")}
            </div>
          ) : null}
        </>
      ) : (
        <div
          className="composer-slash-empty"
          role="option"
          aria-selected={false}
          aria-disabled="true"
        >
          <span className="composer-slash-command">/{query}</span>
          <span className="composer-slash-copy">
            <span className="composer-slash-title">{t("composer.slash.missing")}</span>
            <span className="composer-slash-description">
              {t("composer.slash.hint")}
            </span>
          </span>
        </div>
      )}
    </div>
    </AnchoredOverlay>
  );
}
