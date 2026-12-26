import { validateWorkspaceId } from "@backyard/plugin-sdk/workspace";

export function normalizePathname(request) {
  const url = new URL(request.url || "/", "http://127.0.0.1");
  return { url, pathname: decodeURIComponent(url.pathname) };
}

export function isAgentRequest(request) {
  return String(request.headers["x-backyard-actor"] || "").startsWith("agent");
}

const activityActions = new Set([
  "read", "navigate:url", "navigate:reload", "navigate:back", "navigate:forward",
  "navigate:new_tab", "navigate:activate_tab", "navigate:close_tab", "click", "hover", "type", "drag",
  "dialog", "screenshot", "run", "open-html", "recording", "agent-lock", "start", "close", "delete",
  "capture-screenshot", "selectElement", "selectFiles", "command:goto", "command:reload",
  "command:back", "command:forward", "command:newPage", "command:activatePage", "command:closePage",
]);

export function activityFacts(browser, action, entry, request) {
  if (!browser.persistent || !activityActions.has(action)) return undefined;
  let source = { kind: "user" };
  if (request && isAgentRequest(request)) {
    const raw = request.headers["x-backyard-browser-activity"];
    if (typeof raw !== "string" || raw.length > 2048) throw new Error("持久 Browser 操作缺少实际 Agent 执行身份");
    const facts = JSON.parse(Buffer.from(raw, "base64url").toString());
    source = { kind: "agent" };
    for (const key of ["agent_id", "execution_id", "session_id", "thread_id"]) {
      if (typeof facts[key] !== "string" || !facts[key] || facts[key].length > 256) {
        throw new Error("持久 Browser Agent 执行身份不完整");
      }
      source[key] = facts[key];
    }
  }
  return { action, source, pageId: entry?.pageId, generation: browser.chromiumInstanceGeneration };
}

export function requestWorkspace(request, url, mountedId) {
  const header = request.headers["x-backyard-workspace-id"];
  const queries = url.searchParams.getAll("workspace_id");
  if (Array.isArray(header) || queries.length > 1 || (header && queries[0] && header !== queries[0])) {
    const error = new Error("Browser workspace_id 请求载体冲突");
    error.statusCode = 400;
    throw error;
  }
  const selected = header ?? queries[0];
  try { validateWorkspaceId(selected); } catch (error) { error.statusCode = 400; throw error; }
  if (selected !== mountedId) {
    const error = new Error("Browser 工作区 UUID 未挂载");
    error.statusCode = 404;
    throw error;
  }
}
