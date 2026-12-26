import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from "../../../../shared/core/i18n/index.js";
import React, { useEffect, useRef, useState } from "react";
import { useWorkspaceFileReferenceContext, type WorkspaceFileReferenceResolution } from "../workspace/WorkspaceFileReferenceContext";
import { isLikelyWorkspaceFileReference, isWorkspaceRootFileReference, resourceFileRootUri } from "../../utils/workspaceFileReferences";
import { errorMessage } from "../../utils/errorMessage";
import { copyTextToClipboard } from "../../utils/clipboard";
import { useChatItemMenu, type ChatItemMenuAction } from "./itemContextMenu";
import TooltipButton from "../overlays/TooltipButton";

export async function workspaceReferenceActions(context: NonNullable<ReturnType<typeof useWorkspaceFileReferenceContext>>,
  target: string, exact?: boolean): Promise<ChatItemMenuAction[]> {
  const result = await context.resolve(target, exact, false);
  if (result.status !== "resolved") return [{
    id: "referenceUnavailable", label: t("chat.itemMenu.referenceUnavailable"),
    tooltip: result.status === "error" ? result.message : t("chat.file.notFound", target),
    enabled: false, run() {},
  }, {
    id: "copyReferenceText", label: t("chat.itemMenu.copyReferenceText"), tooltip: target,
    run: () => copyTextToClipboard(target),
  }];
  const { reference, kind, previewable, nativeReveal } = result;
  const { path, selection } = reference;
  if (kind === "capture") return [
    { id: "previewMedia", label: t("chat.media.previewMenu"), tooltip: path,
      run: async () => { await context.openReference(path, { exact: true }); } },
    { id: "copyResourceUri", label: t("workbench.resource.copyUri"), tooltip: path, run: () => copyTextToClipboard(path) },
    { id: "downloadFile", label: t("fileTree.menu.download"), tooltip: path, run: () => context.downloadReference(result) },
  ];
  return [
    ...(previewable ? [{
      id: "openInFiles", label: t("chat.itemMenu.openInFiles"), tooltip: t("chat.itemMenu.openInFilesHint", target),
      run: () => context.openInFiles(reference),
    }, {
      id: "openInEditor", label: t("chat.itemMenu.openInEditor"), tooltip: t("chat.itemMenu.openInEditorHint", target),
      run: () => context.openInEditor(reference),
    }] : []),
    { id: "revealInFiles", label: t("chat.itemMenu.revealInFiles"), tooltip: target, run: () => context.revealInFiles(result) },
    ...(nativeReveal ? [{
      id: "revealNative", label: t("chat.itemMenu.revealNative"), tooltip: target, run: () => context.revealNative(path),
    }] : []),
    { id: "copyResourceUri", label: t("workbench.resource.copyUri"), tooltip: target,
      separatorBefore: true, run: () => context.copyReferenceUri(reference) },
    ...(selection ? [{
      id: "copyReferenceSelection", label: t("chat.itemMenu.copyReferenceSelection"), tooltip: target,
      run: () => context.copyReferenceUri(reference, true),
    }] : []),
    { id: "copyAbsolutePath", label: t("fileTree.menu.copyAbsolutePath"), tooltip: target,
      run: () => context.copyReferencePath(path, false) },
    ...(isWorkspaceRootFileReference(path) ? [{
      id: "copyRelativePath", label: t("fileTree.menu.copyRelativePath"), tooltip: target,
      run: () => context.copyReferencePath(path, true),
    }] : []),
    ...(path !== resourceFileRootUri(path) ? [{
      id: "downloadFile", label: t(kind === "directory" ? "chat.itemMenu.downloadDirectory" : "fileTree.menu.download"),
      tooltip: t("chat.file.download", target), separatorBefore: true, run: () => context.downloadReference(result),
    }] : []),
  ];
}

/** 展示链接不读取文件；只有用户打开时才定位目标及读取正文。 */
export default function WorkspaceFileReferenceLink({ target, children, inlineCode = false, exact = false, explicitLink = false }: {
  target: string; children: React.ReactNode; inlineCode?: boolean; exact?: boolean; explicitLink?: boolean;
}) {
  const context = useWorkspaceFileReferenceContext();
  const [resolution, setResolution] = useState<WorkspaceFileReferenceResolution | null>(null);
  const [opening, setOpening] = useState(false);
  const request = useRef<AbortController>();
  const recognized = Boolean(context && isLikelyWorkspaceFileReference(target, explicitLink));
  const enabled = recognized && resolution?.status !== "missing";
  const menu = useChatItemMenu(() => context ? workspaceReferenceActions(context, target, exact) : [], recognized && !opening);
  useEffect(() => {
    setResolution(null); setOpening(false);
    return () => { request.current?.abort(); };
  }, [context?.resolve, target, exact]);
  const open = async () => {
    if (!context || opening) return;
    const controller = request.current = new AbortController();
    setOpening(true);
    try {
      const result = await context.openReference(target, { exact, allowDownload: explicitLink, signal: controller.signal });
      if (!controller.signal.aborted) setResolution(result);
    } catch (error) {
      if (!controller.signal.aborted) setResolution({ status: "error", message: errorMessage(error) });
    } finally {
      if (!controller.signal.aborted) setOpening(false);
    }
  };
  const errorTitle = resolution?.status === "error"
    ? failureSummary(t("chat.file.validationFailed", resolution.message)) : undefined;
  if (enabled) {
    const resolved = resolution?.status === "resolved" ? resolution : undefined;
    const actionLabel = !resolved ? t("chat.file.openPath", target)
      : resolved.kind === "directory" ? t("chat.itemMenu.openInFilesHint", target)
        : resolved.previewable ? t("chat.file.openAria", target, "")
          : t(explicitLink ? "chat.file.download" : "chat.file.notPreviewable", target);
    const icon = errorTitle ? "error" : resolved?.kind === "directory" ? "folder"
      : resolved && !resolved.previewable && explicitLink ? "cloud-download" : "file";
    return <><TooltipButton type="button" className={`chat-file-reference${inlineCode ? " inline-code" : ""}`}
      {...menu}
      tooltip={errorTitle ?? actionLabel} aria-label={actionLabel}
      aria-invalid={!!errorTitle} aria-busy={opening} disabled={opening} onClick={() => void open()}>
      <span className={`codicon codicon-${icon}`} aria-hidden="true" /><span>{children}</span>
    </TooltipButton>{errorTitle ? <span className="feedback-announcement" role="alert">{errorTitle}</span> : null}</>;
  }
  return inlineCode ? <code {...menu}>{children}</code>
    : <span {...menu} className="chat-file-reference-fallback">{children}</span>;
}
