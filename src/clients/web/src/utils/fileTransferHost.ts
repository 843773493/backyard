import type { WorkspaceFileDownloadRequest } from "../api";
import { requestJson, unwrapApiData } from "../api/http";
import type { APIResponse } from "../types/backend";

interface DownloadHandoff {
  readonly id: string;
  readonly workspace: string | null;
  readonly name: string;
}

let handoffs: readonly DownloadHandoff[] = [];
const changes = new EventTarget();
export const localDownloadHandoffs = {
  getSnapshot: () => handoffs,
  subscribe(listener: () => void) {
    changes.addEventListener("change", listener);
    return () => changes.removeEventListener("change", listener);
  },
};

export interface FileTransferHost {
  downloadWorkspaceFile(request: WorkspaceFileDownloadRequest): Promise<void>;
}

declare global {
  interface Window {
    backyardFileTransferHost?: FileTransferHost;
  }
}

export const browserFileTransferHost: FileTransferHost = {
  async downloadWorkspaceFile(request) {
    const query = new URL(request.path, document.baseURI).search;
    const { url } = unwrapApiData(await requestJson<APIResponse<{ url: string }>>(
      request.port, `/api/gateway/files/download-binding${query}`, { headers: request.headers },
    ));
    if (typeof url !== "string" || !/^\/api\/gateway\/files\/download\/[A-Za-z0-9_-]{32}$/.test(url)) {
      throw new Error("下载交接地址无效");
    }
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "";
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    try {
      anchor.click();
    } finally {
      anchor.remove();
    }
    handoffs = [{
      id: url,
      workspace: request.workspace,
      name: request.suggestedName,
    }, ...handoffs].slice(0, 100);
    changes.dispatchEvent(new Event("change"));
  },
};

export function getFileTransferHost(): FileTransferHost {
  return window.backyardFileTransferHost ?? browserFileTransferHost;
}

export function filesFromClipboardData(
  clipboardData: Pick<DataTransfer, "files"> | null,
): File[] {
  return Array.from(clipboardData?.files ?? []);
}
