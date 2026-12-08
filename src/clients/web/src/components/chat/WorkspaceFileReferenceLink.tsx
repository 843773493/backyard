import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from "../../../../shared/core/i18n/index.js";
import React, { useEffect, useRef, useState } from "react";
import { useWorkspaceFileReferenceContext, type WorkspaceFileReferenceResolution } from "../workspace/WorkspaceFileReferenceContext";
import { isLikelyWorkspaceFileReference, isWorkspaceTextFilePath, shouldResolveWorkspaceFileReference } from "../../utils/workspaceFileReferences";
import { errorMessage } from "../../utils/errorMessage";
import { useChatItemMenu, type ChatItemMenuAction } from "./itemContextMenu";
import TooltipButton from "../overlays/TooltipButton";

export function workspaceReferenceActions(context: NonNullable<ReturnType<typeof useWorkspaceFileReferenceContext>>,
  target: string, exact?: boolean): ChatItemMenuAction[] {
  const actions: ChatItemMenuAction[] = [{
    id: "openInEditor", label: t("chat.itemMenu.openInEditor"),
    tooltip: t("chat.itemMenu.openInEditorHint", target), run: () => context.openInEditor(target, exact),
  }];
  if (context.openInFiles && isWorkspaceTextFilePath(target)) actions.push({
    id: "openInFiles", label: t("chat.itemMenu.openInFiles"), tooltip: t("chat.itemMenu.openInFilesHint", target),
    run: () => context.openInFiles?.(target, exact),
  });
  actions.push({
    id: "copyResourceUri", label: t("workbench.resource.copyUri"), tooltip: target,
    run: () => context.copyReferenceUri(target, exact),
  });
  actions.push({
    id: "downloadFile", label: t("fileTree.menu.download"), tooltip: t("chat.file.download", target),
    run: () => context.downloadReference(target),
  });
  return actions;
}

/** 展示链接不读取文件；只有用户打开时才定位目标及读取正文。 */
export default function WorkspaceFileReferenceLink({ target, children, inlineCode = false, exact = false, explicitLink = false }: {
  target: string; children: React.ReactNode; inlineCode?: boolean; exact?: boolean; explicitLink?: boolean;
}) {
  const context = useWorkspaceFileReferenceContext();
  const [resolution, setResolution] = useState<WorkspaceFileReferenceResolution | null>(null);
  const [opening, setOpening] = useState(false);
  const lifetime = useRef(0);
  const previewable = isWorkspaceTextFilePath(target);
  const enabled = Boolean(context && isLikelyWorkspaceFileReference(target, explicitLink)
    && shouldResolveWorkspaceFileReference(target) && resolution?.status !== "missing");
  const menu = useChatItemMenu(() => context ? workspaceReferenceActions(context, target, exact) : [], enabled && !opening);
  useEffect(() => {
    setResolution(null); setOpening(false);
    return () => { lifetime.current++; };
  }, [context?.resolve, target, exact]);
  const open = async () => {
    if (!context || opening) return;
    const generation = lifetime.current;
    setOpening(true);
    try {
      if (previewable) {
        const result = await context.resolve(target, exact);
        if (generation !== lifetime.current) return;
        setResolution(result);
        if (result.status === "resolved") await context.open(result);
      } else {
        setResolution(null);
        await context.downloadReference(target);
      }
    } catch (error) {
      if (generation === lifetime.current) setResolution({ status: "error", message: errorMessage(error) });
    } finally { if (generation === lifetime.current) setOpening(false); }
  };
  const errorTitle = resolution?.status === "error" ? failureSummary(previewable
    ? t("chat.file.validationFailed", resolution.message)
    : `${t("fileTree.menu.downloadFailed")}: ${resolution.message}`) : undefined;
  if (enabled) {
    const actionLabel = previewable ? t("chat.file.openAria", target, "") : t("chat.file.download", target);
    return <><TooltipButton type="button" className={`chat-file-reference${inlineCode ? " inline-code" : ""}`}
      {...menu}
      tooltip={errorTitle ?? (previewable ? t("chat.file.open", target, "") : actionLabel)} aria-label={actionLabel}
      aria-busy={opening} disabled={opening} onClick={() => void open()}>
      <span className={`codicon ${previewable ? "codicon-file" : "codicon-cloud-download"}`} aria-hidden="true" /><span>{children}</span>
    </TooltipButton>{errorTitle ? <span className="chat-inline-error bt-error-notice" role="alert">{errorTitle}</span> : null}</>;
  }
  return inlineCode ? <code>{children}</code>
    : <span className="chat-file-reference-fallback">{children}</span>;
}
