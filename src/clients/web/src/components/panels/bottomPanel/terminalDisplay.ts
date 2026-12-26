import { DEFAULT_API_REQUEST_TIMEOUT_MS, onGatewayTokenInvalidated } from "../../../api/http";
import type { GatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import { bindResourceAppearance } from "../../../hooks/workspace/useResourceAppearance";
import { observeTerminalFrame } from "../../../hooks/workspace/useTerminalFrameObservation";
import { buildGatewayAttachUrl } from "../../../utils/attachUrls";

// Web 的 TypeScript 5.9 尚未声明此 DOM 标准方法，实际支持由 beginMove 检查。
declare global {
  interface ParentNode {
    moveBefore(node: Node, child: Node | null): void;
  }
}

export type TerminalDisplayStatus = "loading" | "ready" | "stalled";
type TerminalPlacement = "panel" | "editor";
type DisplayListener = (status: TerminalDisplayStatus, frame: HTMLIFrameElement) => void;
const FRAME_READY_TIMEOUT_MS = 15_000;
const displays = new Map<string, TerminalDisplay>();

function terminalScope(source: string): string {
  const url = new URL(source);
  // 此身份只用于找到源显示，目标认领仍须匹配完整的 attach 授权范围。
  for (const name of ["sessionId", "threadId", "autoAttach"]) url.searchParams.delete(name);
  return url.href;
}

function attachScope(source: string): string {
  const url = new URL(source);
  // 已运行页面自行管理连接，启动时的连接意图不参与授权匹配。
  url.searchParams.delete("autoAttach");
  return url.href;
}

export function terminalDisplayId(document: Document, route: GatewayWorkspaceRequestTarget, id: string, place: TerminalPlacement): string | undefined {
  const source = buildGatewayAttachUrl("terminal", route, id, true);
  return [...displays.values()].find(display => display.matches(document, source, place))?.id;
}

export function beginTerminalDisplayMove(document: Document, id: string | undefined, route: GatewayWorkspaceRequestTarget, terminalId: string, from: TerminalPlacement): (() => void) | undefined {
  const display = id ? displays.get(id) : undefined;
  if (!display?.matches(document, buildGatewayAttachUrl("terminal", route, terminalId, true), from)) return;
  return display.beginMove();
}

export function mountTerminalDisplay(slot: HTMLElement, source: string, place: TerminalPlacement, listen: DisplayListener): { frame: HTMLIFrameElement; release(): void } {
  let display = [...displays.values()].find(item => item.claim(slot, source, place, listen));
  if (!display) {
    display = new TerminalDisplay(slot, source, place, listen);
    displays.set(display.id, display);
  }
  const mounted = display;
  return { frame: mounted.frame, release: () => mounted.unmount(slot) };
}

class TerminalDisplay {
  readonly id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
  readonly frame: HTMLIFrameElement;
  private status: TerminalDisplayStatus = "loading";
  private slot: HTMLElement | undefined;
  private listen: DisplayListener | undefined;
  private cancelMove: (() => void) | undefined;
  private bounds: DOMRect | undefined;
  private readonly disposeBindings: () => void;
  private readonly refreshAppearance: () => void;

  constructor(slot: HTMLElement, private readonly source: string, private place: TerminalPlacement, listen: DisplayListener) {
    this.slot = slot;
    this.listen = listen;
    const document = slot.ownerDocument;
    const host = document.defaultView!;
    const frame = this.frame = document.createElement("iframe");
    frame.className = "terminal-panel-frame";
    const setStatus = (status: TerminalDisplayStatus) => {
      this.status = status;
      this.listen?.(status, frame);
    };
    const timer = host.setTimeout(() => setStatus("stalled"), FRAME_READY_TIMEOUT_MS);
    const failed = () => { host.clearTimeout(timer); setStatus("stalled"); };
    frame.addEventListener("error", failed);
    const stopObservation = observeTerminalFrame(frame, source);
    frame.src = source;
    slot.append(frame);
    const appearance = bindResourceAppearance(frame, source, "terminal", () => {
      host.clearTimeout(timer);
      setStatus("ready");
    });
    this.refreshAppearance = appearance.refresh;
    this.disposeBindings = () => {
      appearance.dispose();
      stopObservation?.();
      host.clearTimeout(timer);
      frame.removeEventListener("error", failed);
    };
    setStatus("loading");
  }

  matches(document: Document, source: string, place: TerminalPlacement): boolean {
    return Boolean(this.slot && this.frame.ownerDocument === document && this.place === place
      && terminalScope(this.source) === source);
  }

  beginMove(): (() => void) | undefined {
    const document = this.frame.ownerDocument;
    if (!this.slot?.isConnected || typeof document.body.moveBefore !== "function" || this.status !== "ready") return;
    this.cancelMove?.();
    this.bounds = this.frame.getBoundingClientRect();
    const host = document.defaultView!;
    const end = () => {
      if (this.cancelMove !== end) return;
      this.cancelMove = undefined;
      this.bounds = undefined;
      host.clearTimeout(timer);
      releaseAuth();
      if (!this.slot) this.dispose();
    };
    const timer = host.setTimeout(end, DEFAULT_API_REQUEST_TIMEOUT_MS);
    const releaseAuth = onGatewayTokenInvalidated(0, end);
    this.cancelMove = end;
    return end;
  }

  claim(slot: HTMLElement, source: string, place: TerminalPlacement, listen: DisplayListener): boolean {
    if (!this.cancelMove || this.place === place || slot.ownerDocument !== this.frame.ownerDocument
      || !slot.isConnected || !this.frame.isConnected || attachScope(this.source) !== attachScope(source)) return false;
    slot.moveBefore(this.frame, null);
    this.frame.removeAttribute("style");
    this.frame.removeAttribute("aria-hidden");
    this.slot = slot;
    this.place = place;
    this.listen = listen;
    this.cancelMove();
    this.refreshAppearance();
    listen(this.status, this.frame);
    return true;
  }

  unmount(slot: HTMLElement): void {
    if (this.slot !== slot) return;
    this.slot = undefined;
    this.listen = undefined;
    if (!this.bounds || !this.frame.isConnected) {
      this.cancelMove?.();
      this.dispose();
      return;
    }
    // 接受移动后，目标可能还在向 owner 读取。短暂保留原文档与尺寸，避免触发隐藏断线或 PTY 重排。
    const { width, height } = this.bounds;
    const frame = this.frame;
    Object.assign(frame.style, { position: "fixed", inset: "0 auto auto 0", opacity: "0", pointerEvents: "none",
      width: `${width}px`, height: `${height}px`, border: "0" });
    frame.setAttribute("aria-hidden", "true");
    frame.ownerDocument.body.moveBefore(frame, null);
  }

  private dispose(): void {
    if (!displays.delete(this.id)) return;
    this.disposeBindings();
    this.frame.remove();
  }
}
