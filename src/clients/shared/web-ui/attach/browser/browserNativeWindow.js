import { encodeBrowserClientMessage } from "@backyard/plugin-sdk/browser-protocol";

/** 只连接已签发的附着，不启动 Chromium，也不复用失效的一次性授权。 */
export async function attachNativeWindow(target, { url, browserId, grantToken, onConnected, onDisconnected, signal }) {
  const { default: RFB } = await import("./vendor/novnc.js");
  signal.throwIfAborted();
  const socket = new WebSocket(url);
  let client;
  const release = () => {
    if (client) client.disconnect();
    else socket.close();
    target.replaceChildren();
  };
  signal.addEventListener("abort", release, { once: true });
  socket.addEventListener("open", () => {
    if (signal.aborted) return;
    socket.send(encodeBrowserClientMessage({ type: "attach", browserId, grantToken }));
    client = new RFB(target, socket, { shared: true });
    client.scaleViewport = true;
    client.addEventListener("connect", onConnected);
  }, { once: true });
  socket.addEventListener("close", event => {
    signal.removeEventListener("abort", release);
    if (!signal.aborted) {
      target.replaceChildren();
      onDisconnected(event);
    }
  }, { once: true });
}
