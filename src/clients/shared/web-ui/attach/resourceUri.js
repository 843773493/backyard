/** 可移交的资源地址只包含不可变归属，不带查看凭据或连接参数。 */
export function workspaceResourceUri({ gatewayId, workspaceId }) {
  if (!gatewayId || !workspaceId || /[/?#@:\\]/.test(gatewayId + workspaceId)) throw new Error("缺少有效的资源归属");
  return `backyard://${gatewayId}/workspace/${workspaceId}`;
}

export function runtimeResourceUri(owner, kind, id, pageId) {
  if ((kind !== "terminal" && kind !== "browser") || !(kind === "terminal" ? /^term_[a-f0-9]{32}$/ : /^browser_[a-f0-9]{32}$/).test(id)
      || (pageId !== undefined && (kind !== "browser" || !/^page_[a-f0-9]{32}$/.test(pageId)))) {
    throw new Error("资源或标签页身份无效");
  }
  return `${workspaceResourceUri(owner)}/resources/${kind}/${id}${pageId === undefined ? "" : `/tabs/${pageId}`}`;
}
