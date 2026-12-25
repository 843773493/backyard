import { forwardRef, useEffect, useId, useImperativeHandle, useRef, useState, type ComponentPropsWithoutRef, type HTMLAttributes, type ReactNode } from "react";
import AnchoredOverlay, { type AnchoredOverlayProps } from "./AnchoredOverlay";

interface HoverOverlayOptions {
  /** 仅文本提示进入 aria-describedby；结构化卡片的事实以正文为准，不重复播报。 */
  ariaText?: string;
  className?: string;
  placement?: AnchoredOverlayProps["placement"];
}

function useAnchoredHover<T extends HTMLElement>(
  content: ReactNode,
  target: HTMLAttributes<T>,
  options: HoverOverlayOptions = {},
) {
  const anchor = useRef<T | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const focus = useRef(false);
  const hovering = useRef(false);
  const [open, setOpen] = useState(false);
  const id = useId();
  const hasContent = content !== undefined && content !== null && content !== false;
  const ariaText = options.ariaText;

  const close = () => {
    clearTimeout(timer.current);
    setOpen(false);
  };
  const leave = () => {
    clearTimeout(timer.current);
    if (!focus.current) timer.current = setTimeout(() => setOpen(false), 120);
  };

  useEffect(() => () => clearTimeout(timer.current), []);
  useEffect(() => {
    if (!open || !hasContent) return;
    const element = anchor.current;
    if (!element) return;
    const owner = element.ownerDocument;
    const keyboard = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing && !event.defaultPrevented) {
        if (event.composedPath().includes(element)) {
          event.preventDefault();
          event.stopPropagation();
        }
        close();
      }
    };
    owner.addEventListener("keydown", keyboard, true);
    return () => owner.removeEventListener("keydown", keyboard, true);
  }, [open, hasContent]);

  const trigger: HTMLAttributes<T> = {
      "aria-describedby": open && ariaText ? [target["aria-describedby"], id].filter(Boolean).join(" ") : target["aria-describedby"],
      onPointerEnter: event => {
        target.onPointerEnter?.(event);
        if (event.pointerType === "touch" || !hasContent) return;
        hovering.current = true;
        clearTimeout(timer.current);
        if (!open) timer.current = setTimeout(() => setOpen(true), 350);
      },
      onPointerLeave: event => {
        target.onPointerLeave?.(event);
        hovering.current = false;
        leave();
      },
      onFocus: event => {
        target.onFocus?.(event);
        if (!event.currentTarget.matches(":focus-visible") || !ariaText) return;
        focus.current = true;
        clearTimeout(timer.current);
        setOpen(true);
      },
      onBlur: event => {
        target.onBlur?.(event);
        focus.current = false;
        if (!hovering.current) close();
      },
      onPointerDown: event => { close(); target.onPointerDown?.(event); },
      onClick: event => { close(); target.onClick?.(event); },
  };
  const overlay = open && hasContent ?
    <AnchoredOverlay anchorRef={anchor} open placement={options.placement ?? "bottom"}
      offset={0} dismissible={false} onClose={close}>
      <div className={options.className ? `product-tooltip ${options.className}` : "product-tooltip"} role="tooltip" id={id}
        onPointerEnter={() => { hovering.current = true; clearTimeout(timer.current); }}
        onPointerLeave={() => { hovering.current = false; leave(); }}>
        {content}
      </div>
    </AnchoredOverlay> : null;
  return { anchor, trigger, overlay };
}

function useTooltip<T extends HTMLElement>(tooltip: string | undefined, target: HTMLAttributes<T>, placement?: AnchoredOverlayProps["placement"]) {
  return useAnchoredHover<T>(tooltip, target, { ariaText: tooltip, placement });
}

/** 结构化悬浮卡：悬停即显示完整内容，键盘用户经原控件展开同一事实。 */
export function useHoverCard<T extends HTMLElement>(
  content: ReactNode,
  target: HTMLAttributes<T> = {},
  className?: string,
) {
  return useAnchoredHover<T>(content, target, { className });
}

/** 保留原生按钮和归焦能力，提示由当前主题的浮层容器渲染。 */
const TooltipButton = forwardRef<HTMLButtonElement, Omit<ComponentPropsWithoutRef<"button">, "title"> & {
  tooltip?: string;
  tooltipPlacement?: AnchoredOverlayProps["placement"];
}>(
  function TooltipButton({ tooltip, tooltipPlacement, ...button }, ref) {
    const { anchor, trigger, overlay } = useTooltip<HTMLButtonElement>(tooltip, button, tooltipPlacement);
    useImperativeHandle(ref, () => anchor.current!, []);
    return <><button {...button} {...trigger} ref={anchor} />{overlay}</>;
  },
);

export default TooltipButton;

/** 截断的状态或正文可用鼠标及键盘查看全文。 */
export function TooltipText({ tooltip, tooltipPlacement, ...text }: Omit<ComponentPropsWithoutRef<"span">, "title"> & {
  tooltip?: string;
  tooltipPlacement?: AnchoredOverlayProps["placement"];
}) {
  const { anchor, trigger, overlay } = useTooltip<HTMLSpanElement>(tooltip, text, tooltipPlacement);
  return <><span tabIndex={tooltip ? 0 : undefined} data-bkyd-tooltip-text={tooltip ? "" : undefined} {...text} {...trigger} ref={anchor} />{overlay}</>;
}
