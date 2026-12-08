import { useContext, useLayoutEffect, useState, type ComponentPropsWithoutRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { OverlayRootContext } from "./OverlayRootContext";

/** 将模态框和它打开的浮层放在同一浏览器顶层区域。 */
export default function ModalDialog({ className, labelledBy, initialFocus, dismissOnBackdrop, busy, onClose, onKeyDown, children, ...interaction }: {
  className: string;
  labelledBy?: string;
  initialFocus?: string;
  dismissOnBackdrop?: boolean;
  busy?: boolean;
  onClose: () => void;
  children: ReactNode;
} & Pick<ComponentPropsWithoutRef<"dialog">, "aria-label" | "aria-busy" | "onClick" | "onKeyDown">) {
  const overlayRoot = useContext(OverlayRootContext);
  const [dialog, setDialog] = useState<HTMLDialogElement | null>(null);
  useLayoutEffect(() => {
    if (!dialog) return;
    let prior = dialog.ownerDocument.activeElement;
    while (prior?.shadowRoot?.activeElement) prior = prior.shadowRoot.activeElement;
    dialog.showModal();
    if (initialFocus) dialog.querySelector<HTMLElement>(initialFocus)?.focus();
    return () => {
      dialog.close();
      if (prior?.isConnected && "focus" in prior && typeof prior.focus === "function") prior.focus({ preventScroll: true });
    };
  }, [dialog, initialFocus]);

  const content = (
    <dialog {...interaction} ref={setDialog} className={`product-modal ${className}`} aria-labelledby={labelledBy}
      onKeyDown={event => {
        onKeyDown?.(event);
        if (event.key !== "Escape" || event.nativeEvent.isComposing || event.defaultPrevented) return;
        // 宿主快捷键可能消费 Escape，先由仍持有焦点的产品模态层处理。
        event.preventDefault();
        event.stopPropagation();
        if (!busy) onClose();
      }}
      onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}
      onPointerDown={event => {
        if (!dismissOnBackdrop || busy || event.target !== event.currentTarget) return;
        const { left, top, right, bottom } = event.currentTarget.getBoundingClientRect();
        if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom) onClose();
      }}>
      <OverlayRootContext.Provider value={dialog}>{children}</OverlayRootContext.Provider>
    </dialog>
  );
  return overlayRoot ? createPortal(content, overlayRoot) : content;
}
