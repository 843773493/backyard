import { AsyncLocalStorage } from "node:async_hooks";
import { createHash } from "node:crypto";

// 只在真正创建上下文时使用。请求排队期间不能借用另一个请求的复核结果。
export const networkRevision = new AsyncLocalStorage();

export function validateBrowserNetwork(network) {
  if (network === undefined) return;
  if (network?.version !== 1 || typeof network.profile !== "string"
      || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(network.profile) || network.profile === "native") {
    throw new Error("浏览器网络绑定版本或出口无效");
  }
  const { profile, mode, server, bypass, revision } = network;
  if (mode === "explicit") {
    const url = new URL(server);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.pathname !== "/"
        || url.search || url.hash || !Array.isArray(bypass) || bypass.some(rule =>
          typeof rule !== "string" || !/^[a-z0-9*_.:/[\]-]+$/i.test(rule))) {
      throw new Error("浏览器代理只允许无认证的 HTTP 或 HTTPS 地址及支持的绕过规则");
    }
  } else if (mode !== "direct" || server !== undefined || bypass !== undefined) {
    throw new Error("浏览器网络模式无效");
  }
  const digest = createHash("sha256").update(JSON.stringify([1, profile, mode, server, bypass])).digest("hex");
  if (digest !== revision || Object.keys(network).length !== (mode === "direct" ? 4 : 6)) {
    throw new Error("浏览器网络策略与绑定不符");
  }
}

export function assertNetworkCurrent(network) {
  if (network && network.revision !== networkRevision.getStore()) {
    throw Object.assign(new Error("原浏览器网络出口已变更或不可用，请恢复原配置或重新打开浏览器"), {
      code: "browser_network_changed", statusCode: 409,
    });
  }
}

export function contextNetworkOptions(network) {
  if (!network) return {};
  // Playwright 会把无主机的 direct:// 改写为 HTTP 地址。显式覆盖系统代理并绕过全部目标。
  if (network.mode === "direct") return { proxy: { server: "http://127.0.0.1:0", bypass: "*" } };
  return { proxy: { server: network.server, bypass: ["<-loopback>", ...network.bypass].join(",") } };
}
