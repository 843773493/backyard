import React, { useState } from "react";
import AnchoredOverlay from "../../../../../src/clients/web/src/components/overlays/AnchoredOverlay";
import type { FileTreeMenuRequest, ShowFileTreeMenu } from "../../../../../src/clients/web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu";

// 组件装具没有 Workbench，注入菜单入口以驱动文件操作和错误反馈。
export function useFileTreeMenuFixture(): { showFileTreeMenu: ShowFileTreeMenu; overlay: React.ReactNode } {
  const [request, setRequest] = useState<FileTreeMenuRequest>();
  const close = (request: FileTreeMenuRequest) => {
    setRequest(current => current === request ? undefined : current);
    request.onHide();
  };
  return {
    showFileTreeMenu: request => { setRequest(request); return () => close(request); },
    overlay: request && <AnchoredOverlay open {...("x" in request.anchor
      ? { point: request.anchor } : { anchorRef: { current: request.anchor } })}
      placement="bottom-start" onClose={() => close(request)}>
      <div role="menu" style={{ display: "grid", background: "white", color: "black", padding: 4 }}>
        {request.groups.flat().map(action => <button type="button" role="menuitem" key={action.id} onClick={() => {
          close(request);
          action.run();
        }}>{action.label}</button>)}
      </div>
    </AnchoredOverlay>,
  };
}
