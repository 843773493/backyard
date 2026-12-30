import { useContext, useLayoutEffect, useRef, useState, type ComponentPropsWithoutRef, type ReactNode, type RefObject } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { buttonThemeSlots } from "../../theme/buttonTextures";
import { attachmentFilesFromClipboard } from "../../utils/media/mediaAttachments";
import TooltipButton from "../overlays/TooltipButton";
import { ChatItemMenuContext } from "../chat/itemContextMenu";
import ComposerAttachmentTray from "./ComposerAttachmentTray";
import ComposerSelectionControls, { type useComposerSelection } from "./ComposerSelectionControls";

type InputProps = ComponentPropsWithoutRef<"textarea"> & { "data-testid"?: string };

export default function ComposerInput({
  input, inputRef, attachments, onAttachFiles, onConfigureVoice, selection, attachButtonId, agentButtonId,
  beforeInput, afterInput, prediction, toolbarLeft, actions, hidden, backendBlocked,
}: {
  input: InputProps;
  inputRef?: RefObject<HTMLTextAreaElement>;
  attachments: ComponentPropsWithoutRef<typeof ComposerAttachmentTray>;
  onConfigureVoice?: () => void;
  onAttachFiles: (files: File[]) => void;
  selection?: ReturnType<typeof useComposerSelection>;
  attachButtonId?: string;
  agentButtonId?: string;
  beforeInput?: ReactNode;
  afterInput?: ReactNode;
  prediction?: string;
  toolbarLeft?: ReactNode;
  actions: ReactNode;
  hidden?: boolean;
  backendBlocked?: boolean;
}) {
  const localInputRef = useRef<HTMLTextAreaElement>(null);
  const textareaRef = inputRef ?? localInputRef;
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const disabled = Boolean(input.disabled || input.readOnly || backendBlocked);
  const showMenu = useContext(ChatItemMenuContext);
  const [menuOpen, setMenuOpen] = useState(false);
  const attachLabel = t("composer.attach");

  const hasMenu = Boolean(showMenu && onConfigureVoice);
  const menuLabel = hasMenu ? t("voice.composer.more") : attachLabel;
  const attach = () => fileInputRef.current?.click();

  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea || hidden) return;
    textarea.style.height = "0px";
    textarea.style.height = `${textarea.scrollHeight}px`;
    setScrollTop(textarea.scrollTop);
  }, [textareaRef, hidden, input.value]);

  return <div className="composer-surface new-chat-input-container" style={hidden ? { display: "none" } : undefined}>
    <span className="composer-ornament composer-ornament-backdrop" aria-hidden="true">
      <span className="composer-ornament-band top">
        <span className="composer-ornament-cap" />
        <span className="composer-ornament-body" />
        <span className="composer-ornament-cap right" />
      </span>
    </span>
    <div className="new-chat-input-area">
      <span className="composer-ornament" aria-hidden="true">
        {["bottom-left", "bottom-right"].map(position => (
          <span key={position} className={`composer-ornament-band ${position}`}>
            {position !== "bottom-left" && <span className="composer-ornament-cap" />}
            <span className="composer-ornament-body" />
            {position !== "bottom-right" && <span className="composer-ornament-cap right" />}
          </span>
        ))}
        <span className="composer-ornament-corner left" /><span className="composer-ornament-corner right" />
        <span className="composer-ornament-edging top" /><span className="composer-ornament-edging bottom" />
      </span>
      <div className="composer-copy sessions-chat-editor">
        {beforeInput}
        <div className={prediction ? "composer-text-entry has-composer-prediction" : "composer-text-entry"}>
          <textarea {...input} ref={textareaRef} rows={1} data-accept-attachments={disabled ? undefined : ""}
          onScroll={event => setScrollTop(event.currentTarget.scrollTop)}
          onPaste={event => {
            const files = attachmentFilesFromClipboard(event.clipboardData);
            if (disabled || files.length === 0) return;
            event.preventDefault();
            onAttachFiles(files);
          }}
          onDragOver={event => {
            if (!disabled && event.dataTransfer.types.includes("Files")) event.preventDefault();
          }}
          onDrop={event => {
            const files = Array.from(event.dataTransfer.files);
            if (files.length === 0) return;
            event.preventDefault();
            event.stopPropagation();
            if (!disabled) onAttachFiles(files);
          }} />
          {prediction && <div className="composer-prediction-mirror">
            <div style={{ transform: `translateY(${-scrollTop}px)` }}>
              <span className="composer-prediction-prefix" aria-hidden="true">{input.value}</span>
              <span className="composer-prediction-suffix" aria-live="polite">{prediction}</span>
            </div>
          </div>}
        </div>
        <ComposerAttachmentTray {...attachments} disabled={disabled} />
        {afterInput}
      </div>
      <div className="composer-actions sessions-chat-toolbar">
        <div className="composer-actions-left">
          <input ref={fileInputRef} type="file" multiple hidden disabled={disabled} className="composer-file-input"
            onChange={event => {
              const files = Array.from(event.target.files ?? []);
              event.target.value = "";
              if (!disabled && files.length) onAttachFiles(files);
            }} />
          <TooltipButton id={attachButtonId} type="button" className="composer-icon-button sessions-chat-attach-button"
            aria-label={menuLabel} tooltip={menuOpen ? "" : menuLabel} disabled={!hasMenu && disabled}
            aria-haspopup={hasMenu ? "menu" : undefined} aria-expanded={hasMenu ? menuOpen : undefined}
            onClick={({ currentTarget }) => {
              if (!showMenu || !onConfigureVoice) return attach();
              const configure = t("voice.composer.configure");
              showMenu({ source: currentTarget, anchor: currentTarget, label: menuLabel, compact: true,
                onVisibilityChange: setMenuOpen, actions: [
                  { id: "attach", label: attachLabel, tooltip: attachLabel, enabled: !disabled, run: attach },
                  { id: "voice", label: configure, tooltip: configure, run: onConfigureVoice },
                ] });
            }}>
            +
          </TooltipButton>
          {toolbarLeft}
        </div>
        <div className="composer-actions-right">
          <div className="composer-actions-row sessions-chat-config-toolbar">
            {selection && <ComposerSelectionControls selection={selection} disabled={disabled} agentButtonId={agentButtonId} />}
            {actions}
          </div>
        </div>
      </div>
    </div>
  </div>;
}

export function ComposerSendButton({ label, tooltip = label, children, ...button }: Omit<ComponentPropsWithoutRef<"button">, "title" | "className"> & {
  label: string; tooltip?: string;
}) {
  return <TooltipButton {...button} className="send-button" data-bkyd-button-slot={buttonThemeSlots.composerPrimaryAction}
    aria-label={label} tooltip={tooltip}>
    {children ?? <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
      <path d="M1.5 1.5L14.5 8L1.5 14.5V9L10 8L1.5 7V1.5Z" />
    </svg>}
  </TooltipButton>;
}
