import { useLayoutEffect, useRef, useState, type RefObject } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { copyTextToClipboard, copyTextToClipboardFromPromise } from "../../utils/clipboard";
import { errorMessage } from "../../utils/errorMessage";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import TooltipButton from "../overlays/TooltipButton";
import { useActionFeedback } from "./ActionButton";

export default function CopyButton({ text, resolveText, label, className, iconOnly, buttonRef }: {
  text: string; resolveText?: (reference: string) => Promise<string>; label: string; className?: string; iconOnly?: boolean; buttonRef?: RefObject<HTMLButtonElement>;
}) {
  const localAnchor = useRef<HTMLButtonElement>(null);
  const anchor = buttonRef ?? localAnchor;
  const [notice, setNotice] = useActionFeedback();
  const [error, setFailure] = useState<string>();
  const attempt = useRef(0);
  useLayoutEffect(() => {
    attempt.current++;
    setFailure(undefined);
    setNotice(undefined);
  }, [text, setNotice]);
  const copy = async () => {
    const current = ++attempt.current;
    setFailure(undefined);
    setNotice(undefined);
    try {
      if (resolveText) await copyTextToClipboardFromPromise(resolveText(text));
      else await copyTextToClipboard(text);
      if (current === attempt.current) setNotice({ id: text, message: t("chat.actions.copied") });
    } catch (cause) {
      if (current === attempt.current) setFailure(t("child.copyFailed", errorMessage(cause)));
    }
  };
  const success = notice?.id === text;
  return <>
    <TooltipButton ref={anchor} type="button" className={className} aria-label={label}
      tooltip={error ? undefined : success ? notice.message : iconOnly ? label : undefined} onClick={() => void copy()}>
      <span className="action-progress">
        <span style={{ opacity: success ? 0 : 1 }}>{iconOnly ? <span className="codicon codicon-copy" aria-hidden="true" /> : label}</span>
        {success && <span className="codicon codicon-check" role="status" aria-label={notice.message} />}
      </span>
    </TooltipButton>
    <AnchoredOverlay anchorRef={anchor} open={Boolean(error)} placement="bottom-end" onClose={() => setFailure(undefined)}>
      <div className="product-tooltip" role="alert">{error}</div>
    </AnchoredOverlay>
  </>;
}
