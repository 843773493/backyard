/** 只接受本窗口本次拖动，DataTransfer 中的 URI 文本不授予整理资格。 */
export const TREE_DRAG = "application/x-backyard-tree";
export const TREE_FILES = "application/x-backyard-tree-files";
export interface TreeDragResource {
  uri: string;
  path: string;
  label: string;
  kind: string;
  version?: string;
}
export interface TreeDrag {
  type: "files" | "sessions";
  workspaceId: string;
  resources: readonly TreeDragResource[];
  valid: () => boolean;
}
let active: (TreeDrag & { token: string; document: Document }) | undefined;

export function beginTreeDrag(data: DataTransfer, source: HTMLElement, drag: TreeDrag) {
  const token = crypto.randomUUID();
  const document = source.ownerDocument;
  active = { ...drag, token, document };
  data.effectAllowed = "copyMove";
  data.setData(TREE_DRAG, token);
  if (drag.type === "files" && drag.resources.every(item => item.kind === "file")) data.setData(TREE_FILES, token);
  data.setData("text/plain", drag.resources.map(item => item.uri).join("\n"));
  document?.addEventListener("dragend", () => { if (active?.token === token) active = undefined; }, { once: true, capture: true });
}

export function treeDrag(document: Document, data: DataTransfer, dropping = false) {
  if (!active || active.document !== document || !data.types.includes(TREE_DRAG)) return;
  if (dropping && (data.getData(TREE_DRAG) !== active.token || !active.valid())) return;
  return active;
}
/** 原生编辑器贡献只接收放下时传入的本次标识，不接受外部 URI 自行构造输入。 */
export function droppedTreeFiles(token: string) {
  if (active?.token !== token || active.type !== "files" || !active.resources.every(item => item.kind === "file") || !active.valid()) return;
  return active;
}
export function endTreeDrag() { active = undefined; }
