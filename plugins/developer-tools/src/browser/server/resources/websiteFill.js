import { randomUUID } from "node:crypto";

function rejected() {
  return Object.assign(new Error("登录页、授权或独占条件已失效，请在原生窗口手动接管"), { statusCode: 409 });
}

function checkWindow(browser, token) {
  const [[client, grant] = []] = browser.transports;
  if (!browser.persistent || !browser.nativeWindow || browser.closingRequested || browser.manager.scriptUsed
      || browser.transports.size !== 1 || !token || grant?.nativeToken !== token
      || browser.clients.size || browser.pendingAttachRequests || browser.inFlightOperations !== 1
      || browser.pendingOperations || browser.operationQueue.acceptedOperationExecutions.size !== 1
      || browser.recording && !["saved", "failed"].includes(browser.recording.phase)
      || browser.pageEntries.size !== 1 || browser.context.pages().length !== 1) throw rejected();
  browser.assertTransport(client);
  return client;
}

// 不从页面返回正文。闭包保存原文档、表单和控件引用，提交时在同一次页面调用中复核再填入。
function bindLoginForm() {
  if (location.protocol !== "https:" || !isSecureContext || document.visibilityState !== "visible"
      || window !== top || window.frames.length) return null;
  const passwords = document.querySelectorAll('input[type="password"]');
  const password = passwords[0];
  const form = password?.form;
  if (!form || passwords.length !== 1 || form.method !== "post") return null;
  const usernames = [...form.elements].filter(element => element instanceof HTMLInputElement
    && ["email", "text", "tel"].includes(element.type) && !element.disabled && !element.readOnly);
  if (usernames.length !== 1) return null;
  const username = usernames[0];
  const url = location.href;
  const destination = new URL(form.action);
  const valid = () => location.href === url && document.visibilityState === "visible" && !window.frames.length
    && destination.origin === location.origin && !destination.username && !destination.password
    && !destination.search && !destination.hash && form.action === destination.href && form.method === "post"
    && (!form.target || form.target === "_self") && !document.querySelector("base[target]")
    && ![...form.elements].some(item => item.hasAttribute("formaction") || item.hasAttribute("formtarget")
      || item.hasAttribute("formmethod"))
    && password.type === "password" && ["email", "text", "tel"].includes(username.type)
    && [password, username].every(item => item.isConnected && item.form === form && !item.disabled
      && !item.readOnly && item.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
  if (!valid()) return null;
  return {
    origin: location.origin, submission_url: destination.href, valid,
    fill(account) {
      if (!valid()) return false;
      username.value = account.username;
      password.value = account.password;
      for (const field of [username, password]) {
        field.setAttribute("data-backyard-credential", "");
        field.dispatchEvent(new Event("input", { bubbles: true }));
        field.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return true;
    },
  };
}

async function verifyCertificate(entry) {
  let state;
  const receive = event => { state = event.visibleSecurityState; };
  entry.cdpSession.on("Security.visibleSecurityStateChanged", receive);
  try {
    await entry.cdpSession.send("Security.enable");
    if (state?.securityState !== "secure" || !state.certificateSecurityState
        || state.certificateSecurityState.certificateNetworkError) throw rejected();
  } finally {
    entry.cdpSession.off("Security.visibleSecurityStateChanged", receive);
    await entry.cdpSession.send("Security.disable");
  }
}

export async function websiteFill(browser, payload) {
  const { action, grant_token: token } = payload;
  const operation = action === "confirm" ? "website-delivery" : "website-fill";
  return browser.enqueueOperation({ actor: "user:http", action: operation, visible: false }, async () => {
    const previous = browser.websiteConfirmation;
    browser.websiteConfirmation = null;
    let handle = previous?.handle;
    try {
      const client = checkWindow(browser, token);
      const [entry] = browser.pageEntries.values();
      const revision = entry.documentRevision;
      if (action !== "preview" && (!previous || previous.id !== payload.confirmation_id
          || previous.client !== client || previous.origin !== payload.origin || previous.entry !== entry
          || previous.revision !== revision || previous.expires < performance.now())) throw rejected();
      if (action === "confirm") {
        if (browser.privateViewer !== client || !payload.account || !previous.ready
            || !await handle.evaluate((form, account) => form.fill(account), payload.account)) throw rejected();
        return { status: "filled" };
      }
      if (action === "cancel") return { status: "cancelled" };
      await verifyCertificate(entry);
      if (action === "preview") {
        await handle?.dispose();
        handle = await entry.page.evaluateHandle(bindLoginForm);
        const target = await handle.evaluate(form => form && ({ origin: form.origin, submission_url: form.submission_url }));
        if (!target || entry.documentRevision !== revision || checkWindow(browser, token) !== client) throw rejected();
        const id = randomUUID();
        browser.websiteConfirmation = { id, client, entry, revision, origin: target.origin, handle, expires: performance.now() + 60000 };
        return { ...target, page_id: entry.pageId, confirmation_id: id };
      }
      if (action !== "isolate" || !await handle.evaluate(form => form.valid())
          || checkWindow(browser, token) !== client) throw rejected();
      // 保持隔离到整个原生 Context 释放，跳转、标签页关闭、后退和连接重建均不解除。
      browser.privateViewer = client;
      await browser.context.removeAllListeners("page");
      await entry.page.removeAllListeners(undefined, { behavior: "wait" });
      await entry.cdpSession.detach();
      if (entry.documentRevision !== revision || checkWindow(browser, token) !== client
          || !await handle.evaluate(form => form.valid())) throw rejected();
      browser.websiteConfirmation = { ...previous, ready: true };
      return { status: "isolated" };
    } catch {
      // 页面异常可能含表单内容，不把第三方文本带入操作、诊断日志或 HTTP。
      throw rejected();
    } finally {
      if (browser.websiteConfirmation?.handle !== handle) await handle?.dispose();
    }
  });
}
