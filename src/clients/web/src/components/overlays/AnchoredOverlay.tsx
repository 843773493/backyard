import { OverlayRootContext } from "./OverlayRootContext";
import {
  autoUpdate,
  flip,
  FloatingFocusManager,
  FloatingPortal,
  offset as floatingOffset,
  shift,
  size,
  type Placement,
  type VirtualElement,
  useDismiss,
  useFloating,
  useInteractions,
} from "@floating-ui/react";
import React, { useContext, useEffect, useLayoutEffect, useMemo } from "react";

export interface OverlayPoint {
  x: number;
  y: number;
}

export interface AnchoredOverlayProps {
  open: boolean;
  anchorRef?: React.RefObject<HTMLElement | null>;
  point?: OverlayPoint;
  placement?: Placement;
  /** 首选方向及反向都放不下时，允许切换定位轴。 */
  fallbackAxisSideDirection?: "start" | "end" | "none";
  offset?: number;
  viewportPadding?: number;
  dismissible?: boolean;
  /** 键盘菜单在定位完成后聚焦首项，关闭后归焦原按钮。 */
  manageFocus?: boolean;
  /** -1 保留输入焦点，供可输入的下拉框使用。 */
  initialFocus?: number;
  onClose: () => void;
  children: React.ReactNode;
}

// 断线时也必须能打开提示，首次显示不能再向已离线的入口请求定位模块。
export default function AnchoredOverlay(props: AnchoredOverlayProps): React.ReactNode {
  if (!props.open) return null;
  if (typeof document === "undefined") return <>{props.children}</>;
  return <PositionedAnchoredOverlay {...props} />;
}

const useIsomorphicLayoutEffect =
  typeof window === "undefined" ? useEffect : useLayoutEffect;

function pointReference(point: OverlayPoint): VirtualElement {
  return {
    getBoundingClientRect: () => ({
      x: point.x,
      y: point.y,
      top: point.y,
      right: point.x,
      bottom: point.y,
      left: point.x,
      width: 0,
      height: 0,
      toJSON: () => undefined,
    }),
  };
}

/**
 * 将锚点浮层提升到所属宿主的 Portal 根，避免被工作台分栏的 overflow 裁切。
 * Floating UI 负责翻转、视口边界移动、可用尺寸约束和布局变化跟随。
 */
function PositionedAnchoredOverlay({
  open,
  anchorRef,
  point,
  placement = "bottom-start",
  fallbackAxisSideDirection = "none",
  offset = 6,
  viewportPadding = 8,
  dismissible = true,
  manageFocus = false,
  initialFocus = 0,
  onClose,
  children,
}: AnchoredOverlayProps): React.ReactNode {
  const overlayRoot = useContext(OverlayRootContext);
  const virtualReference = useMemo(
    () => (point ? pointReference(point) : null),
    [point],
  );
  const middleware = useMemo(
    () => [
      floatingOffset(offset),
      flip({ padding: viewportPadding, fallbackAxisSideDirection }),
      shift({ padding: viewportPadding }),
      size({
        padding: viewportPadding,
        apply({ availableWidth, availableHeight, elements }) {
          elements.floating.style.setProperty(
            "--anchored-overlay-available-width",
            `${Math.max(0, availableWidth)}px`,
          );
          elements.floating.style.setProperty(
            "--anchored-overlay-available-height",
            `${Math.max(0, availableHeight)}px`,
          );
        },
      }),
    ],
    [offset, viewportPadding, fallbackAxisSideDirection],
  );
  const { refs, floatingStyles, context, isPositioned, update } = useFloating({
    open,
    onOpenChange: (nextOpen) => {
      if (!nextOpen) {
        onClose();
      }
    },
    placement,
    strategy: "fixed",
    whileElementsMounted: autoUpdate,
    middleware,
  });
  const dismiss = useDismiss(context, {
    enabled: dismissible,
    escapeKey: !manageFocus,
    outsidePress: true,
  });
  const { getFloatingProps } = useInteractions([dismiss]);

  useEffect(() => {
    const floating = refs.floating.current;
    if (!open || !isPositioned || !dismissible || !manageFocus || !floating) return;
    // 原生模态编辑器在捕获阶段处理 Esc；先关闭拥有焦点的浮层，不能连带关闭编辑器。
    const onKeyDown = (event: KeyboardEvent) => {
      const path = event.composedPath();
      const reference = refs.domReference.current;
      if (event.key !== 'Escape' || event.isComposing
        || !path.includes(floating) && !(reference && path.includes(reference))) return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    const owner = floating.ownerDocument;
    owner.addEventListener('keydown', onKeyDown, true);
    return () => owner.removeEventListener('keydown', onKeyDown, true);
  }, [open, isPositioned, dismissible, manageFocus, onClose, refs]);

  useIsomorphicLayoutEffect(() => {
    const reference = anchorRef?.current ?? null;
    refs.setPositionReference(virtualReference);
    refs.setReference(reference);
    if (open && (virtualReference || reference)) {
      void update();
    }
  }, [anchorRef, open, refs, update, virtualReference]);

  return (
    <FloatingPortal root={overlayRoot ?? undefined}>
      <FloatingFocusManager context={context} modal={false} initialFocus={initialFocus} disabled={!manageFocus || !isPositioned}>
        <div
          ref={refs.setFloating}
          className="anchored-overlay-positioner"
          style={{
            ...floatingStyles,
            visibility: isPositioned ? "visible" : "hidden",
          }}
          {...getFloatingProps()}
        >
          {children}
        </div>
      </FloatingFocusManager>
    </FloatingPortal>
  );
}
