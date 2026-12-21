import { useEffect, type RefObject } from "react";
import { observeWorkspaceResources } from "../../api/workspaceResources";
import { errorMessage } from "../../utils/errorMessage";

/** iframe 只登记可见订阅；网络观察由宿主统一实时入口按工作区共享逻辑订阅。 */
export function useTerminalFrameObservation(frame: RefObject<HTMLIFrameElement>, source: string | null, reload?: number): void {
  useEffect(() => {
    if (!source) return;
    const node = frame.current;
    if (node) return observeTerminalFrame(node, source);
  }, [frame, source, reload]);
}

/** 同一个 iframe 迁移插槽时，原观察订阅随其继续使用。 */
export function observeTerminalFrame(node: HTMLIFrameElement, source: string): (() => void) | undefined {
  const host = node.ownerDocument.defaultView;
  if (!host) return;
  const url = new URL(source, node.ownerDocument.baseURI);
  const terminalId = url.searchParams.get("terminalId");
  const workspaceId = url.searchParams.get("workspaceId");
  const gatewayId = url.searchParams.get("target_gateway_id");
  if (!terminalId || !workspaceId || !gatewayId) return;
  const route = { gateway_id: gatewayId, workspace_id: workspaceId,
    gateway_connection_id: url.searchParams.get("gateway_connection_id") ?? undefined };
  let controller: AbortController | null = null;
  let subscriptionId: string | undefined;
  const stop = () => { controller?.abort(); controller = null; };
  const start = (id: string, target: Window) => {
    const observing = new AbortController();
    controller = observing;
    const post = (error?: string) => target.postMessage({
      type: "backyard.terminal.resources", terminalId, subscriptionId: id, error,
    }, url.origin);
    void observeWorkspaceResources(0, route, ids => {
      if (!observing.signal.aborted && (ids === null || ids.includes(terminalId))) post();
    }, observing.signal).then(() => {
      if (!observing.signal.aborted) throw new Error("终端资源观察流已结束");
    }).catch(cause => {
      if (observing.signal.aborted) return;
      post(errorMessage(cause));
    });
  };
  const receive = (event: MessageEvent<unknown>) => {
    if (event.origin !== url.origin || event.source !== node.contentWindow
      || !event.data || typeof event.data !== "object") return;
    const message = event.data as { type?: string; terminalId?: string; subscriptionId?: string };
    if (message.terminalId !== terminalId || !message.subscriptionId) return;
    if (message.type === "backyard.terminal.observe") {
      if (subscriptionId === message.subscriptionId && controller) return;
      stop(); subscriptionId = message.subscriptionId;
      start(subscriptionId, node.contentWindow!);
    } else if (message.type === "backyard.terminal.unobserve" && message.subscriptionId === subscriptionId) {
      stop(); subscriptionId = undefined;
    }
  };
  host.addEventListener("message", receive);
  return () => { host.removeEventListener("message", receive); stop(); };
}
