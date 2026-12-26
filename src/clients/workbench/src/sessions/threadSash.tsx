import { useEffect, useRef } from 'react';
import { installPointerDrag } from '../../../web/src/utils/pointerDrag.js';
import { LAYOUT_RESIZING_CLASS } from '../../../web/src/layout/workbenchLayout.js';

export function ThreadSash({ label, onReset, onResize }: {
  label: string;
  onReset: () => void;
  onResize: (sizes: { leftWidth: number; rightWidth: number; deltaX: number }) => void;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const stop = useRef<(() => void) | null>(null);
  const measure = () => ({
    leftWidth: ref.current!.previousElementSibling!.getBoundingClientRect().width,
    rightWidth: ref.current!.nextElementSibling!.getBoundingClientRect().width,
  });
  useEffect(() => {
    const sash = ref.current!;
    const observer = new ResizeObserver(() => {
      const { leftWidth, rightWidth } = measure();
      if (leftWidth + rightWidth) sash.setAttribute('aria-valuenow', String(Math.round(100 * leftWidth / (leftWidth + rightWidth))));
    });
    observer.observe(sash.previousElementSibling!);
    observer.observe(sash.nextElementSibling!);
    return () => { observer.disconnect(); stop.current?.(); };
  }, []);
  return <button ref={ref} type="button" className="layout-sash" aria-label={label} role="separator"
    aria-orientation="vertical" aria-valuemin={0} aria-valuemax={100} onDoubleClick={onReset}
    onKeyDown={event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || event.ctrlKey || event.altKey || event.metaKey) return;
      event.preventDefault(); event.stopPropagation();
      const sizes = measure();
      onResize({ ...sizes, deltaX: event.key === 'Home' ? -sizes.leftWidth : event.key === 'End' ? sizes.rightWidth : event.key === 'ArrowLeft' ? -20 : 20 });
    }}
    onLostPointerCapture={() => stop.current?.()}
    onPointerDown={event => {
      if (event.button !== 0) return;
      event.preventDefault(); stop.current?.();
      event.currentTarget.setPointerCapture(event.pointerId);
      const sizes = measure();
      const startX = event.clientX;
      stop.current = installPointerDrag(LAYOUT_RESIZING_CLASS, move => {
        onResize({ ...sizes, deltaX: move.clientX - startX });
      }, () => { stop.current = null; }, event.currentTarget.ownerDocument);
    }} />;
}
