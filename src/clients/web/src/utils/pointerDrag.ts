/**
 * 安装一次性的指针拖拽生命周期：进入拖拽态、监听 window 的
 * pointermove / pointerup / pointercancel，并返回可提前结束拖拽的清理函数。
 */
export function installPointerDrag(
  className: string,
  onMove: (event: PointerEvent) => void,
  onFinish: () => void,
  documentOwner: Document = document,
): () => void {
  const windowOwner = documentOwner.defaultView!;
  const finish = () => {
    windowOwner.removeEventListener("pointermove", onMove);
    windowOwner.removeEventListener("pointerup", finish);
    windowOwner.removeEventListener("pointercancel", finish);
    documentOwner.body.classList.remove(className);
    onFinish();
  };
  documentOwner.body.classList.add(className);
  windowOwner.addEventListener("pointermove", onMove);
  windowOwner.addEventListener("pointerup", finish);
  windowOwner.addEventListener("pointercancel", finish);
  return finish;
}
