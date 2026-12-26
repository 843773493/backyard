function filePayload(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => {
      const result = String(reader.result || "");
      const commaIndex = result.indexOf(",");
      if (commaIndex < 0) {
        reject(new Error(`读取文件失败: ${file.name}`));
        return;
      }
      resolve({
        name: file.name,
        mimeType: file.type || "application/octet-stream",
        data: result.slice(commaIndex + 1),
      });
    });
    reader.addEventListener("error", () => reject(reader.error || new Error(`读取文件失败: ${file.name}`)));
    reader.readAsDataURL(file);
  });
}

export function createBrowserModalUi({
  modal,
  form,
  title,
  message,
  prompt,
  files,
  cancelButton,
  acceptButton,
  isAttached,
  sendIfAttached,
  setStatus,
}) {
  let currentKind = null;

  function sync(snapshot) {
    const dialog = snapshot.pending_dialog;
    const nextKind = dialog ? `dialog:${dialog.type}` : snapshot.pending_file_chooser ? "filechooser" : null;
    if (!nextKind) {
      currentKind = null;
      if (modal.open) {
        modal.close();
      }
      return;
    }

    if (dialog) {
      const labels = {
        alert: "页面提示",
        confirm: "页面确认",
        prompt: "页面输入",
        beforeunload: "离开页面？",
      };
      title.textContent = labels[dialog.type] || "页面对话框";
      message.textContent = dialog.message || "该页面需要你的确认。";
      prompt.hidden = dialog.type !== "prompt";
      files.hidden = true;
      acceptButton.textContent = "确定";
      cancelButton.textContent = dialog.type === "alert" ? "关闭" : "取消";
      if (currentKind !== nextKind) {
        prompt.value = dialog.defaultValue || "";
      }
    } else {
      title.textContent = "选择上传文件";
      message.textContent = "选择的文件会直接交给当前网页，不会复制到工作区。单次最多 20 个、合计 25 MiB。";
      prompt.hidden = true;
      files.hidden = false;
      acceptButton.textContent = "使用所选文件";
      cancelButton.textContent = "取消";
      if (currentKind !== nextKind) {
        files.value = "";
      }
    }
    currentKind = nextKind;
    if (!modal.open) {
      modal.showModal();
    }
  }

  async function submit(accept) {
    if (!currentKind || !isAttached()) {
      return;
    }
    acceptButton.disabled = true;
    cancelButton.disabled = true;
    try {
      if (currentKind === "filechooser") {
        const selectedFiles = accept ? [...files.files] : [];
        const totalBytes = selectedFiles.reduce((total, file) => total + file.size, 0);
        if (selectedFiles.length > 20 || totalBytes > 25 * 1024 * 1024) {
          throw new Error("单次最多选择 20 个文件，且合计不能超过 25 MiB");
        }
        sendIfAttached({
          type: "selectFiles",
          files: await Promise.all(selectedFiles.map(filePayload)),
        });
        setStatus(selectedFiles.length > 0 ? `正在上传 ${selectedFiles.length} 个文件...` : "已取消文件选择");
        return;
      }
      sendIfAttached({
        type: "handleDialog",
        accept,
        ...(prompt.hidden ? {} : { promptText: prompt.value }),
      });
      setStatus(accept ? "正在确认页面对话框..." : "正在取消页面对话框...");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : String(error), true);
    } finally {
      acceptButton.disabled = false;
      cancelButton.disabled = false;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void submit(true);
  });
  cancelButton.addEventListener("click", () => void submit(false));
  modal.addEventListener("cancel", (event) => {
    event.preventDefault();
    void submit(false);
  });

  return { sync };
}

/** 仅在已连接的独占原生窗口内确认。页面只接触别名与版本，秘密由 Gateway 交付。 */
export function bindWebsiteFill({ gateway, signal, browserId, grant, setStatus }) {
  const trigger = document.querySelector("#website-fill");
  const dialog = document.querySelector("#website-fill-dialog");
  const message = dialog.querySelector("#website-fill-message");
  const picker = dialog.querySelector("#website-fill-picker");
  const select = dialog.querySelector("select");
  const confirm = dialog.querySelector('[value="confirm"]');
  const cancel = dialog.querySelector('[value="cancel"]');
  const { gateway_id, workspace_id, instance_id, package_version } = grant.service;
  const request = async (path, operation) => {
    const response = await gateway.request(path, {
      cache: "no-store", signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
      ...(operation && { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gateway_id, workspace_id, instance_id, package_version, browser_id: browserId,
          grant_token: grant.grant_token, ...operation }) }),
    });
    if (!response.ok) throw new Error(`Gateway 拒绝请求（HTTP ${response.status}）`);
    const envelope = await response.json();
    signal.throwIfAborted();
    if (!envelope.data || !envelope.request_id || envelope.request_id !== response.headers.get("X-Request-ID")) {
      throw new Error("无法核实 Gateway 回执");
    }
    return envelope.data;
  };
  const fill = operation => request("/api/gateway/website-fill", operation);
  signal.addEventListener("abort", () => {
    trigger.hidden = true;
    dialog.close();
    select.replaceChildren();
  }, { once: true });
  trigger.hidden = false;
  trigger.disabled = false;
  trigger.addEventListener("click", async () => {
    if (trigger.disabled || signal.aborted) return;
    trigger.disabled = true;
    picker.hidden = confirm.hidden = true;
    cancel.textContent = "取消";
    dialog.returnValue = "cancel";
    select.replaceChildren();
    message.textContent = "正在核对当前登录页…";
    dialog.showModal();
    try {
      const preview = await fill({ action: "preview" });
      const { origin, submission_url, confirmation_id } = preview;
      if (!confirmation_id || !preview.page_id || !origin || !submission_url) throw new Error("网站填充预览信息不完整");
      const identity = { origin, confirmation_id };
      let chosen;
      try {
        if (dialog.open) {
          const list = await request("/api/gateway/secrets");
          if (list.gateway_id !== gateway_id) throw new Error("凭据不属于原 Gateway");
          const matches = list.items.filter(item => item.purpose === "website" && item.bindings.length === 1 &&
            item.bindings[0].workspace_id === workspace_id && item.bindings[0].target === origin);
          if (dialog.open && matches.length) {
            message.textContent = `登录网站　${origin}\n提交地址　${submission_url}\n` +
              "该网站可读取填入的账号和密码。请自行核对并提交。停止此浏览器前，仅当前窗口可用。关闭窗口前请先停止浏览器。";
            select.replaceChildren(...matches.map(item => new Option(`${item.name} · 版本 ${item.revision}`, item.id)));
            picker.hidden = confirm.hidden = false;
            select.focus();
            await new Promise(resolve => dialog.addEventListener("close", resolve, { once: true }));
            if (dialog.returnValue === "confirm") chosen = matches.find(item => item.id === select.value);
          } else if (dialog.open) {
            message.textContent = `当前工作区没有绑定到 ${origin} 的网站账号。请在设置的“凭据”中添加，或手动登录。`;
            cancel.textContent = "关闭";
          }
        }
      } finally {
        if (!chosen && !signal.aborted) {
          const result = await fill({ ...identity, action: "cancel" });
          if (result.status !== "cancelled") throw new Error("未收到取消填充的确认");
        }
      }
      if (!chosen || signal.aborted) return;
      const result = await fill({ ...identity, action: "confirm", secret_id: chosen.id, expected_revision: chosen.revision });
      if (result.status !== "filled") throw new Error("填充结果未确认");
      setStatus("已填充网站账号，请自行提交。关闭窗口前请停止浏览器。");
    } catch (error) {
      if (signal.aborted) return;
      message.textContent = `${error.message}。请检查当前页面并手动接管，不会自动重试。`;
      picker.hidden = confirm.hidden = true;
      cancel.textContent = "关闭";
      if (!dialog.open) dialog.showModal();
    } finally {
      if (!signal.aborted) {
        select.replaceChildren();
        trigger.disabled = false;
      }
    }
  }, { signal });
}
