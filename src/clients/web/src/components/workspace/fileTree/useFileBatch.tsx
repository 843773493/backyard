import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type { WorkspaceFilePlacement } from "@backyard/protocol/json/workspace/v2/public";
import { t } from "../../../../../shared/core/i18n/index.js";
import { decodeFileTreePath, previewWorkspaceFilePlacements } from "../../../api/workspaceFilesystem";
import { WorkspaceFileIntentRejectedError } from "../../../state/workspaceFiles/dispatcher";
import { errorMessage } from "../../../utils/errorMessage";
import WarmActionDialog from "../../overlays/WarmActionDialog";
import type { useWorkspaceFileOperations } from "./useWorkspaceFileOperations";
import { parentFileTreePath } from "./workspaceFileTreePaths";

export type FileSource = { uri: string; label: string; kind: string; version?: string };
type Placement = Omit<WorkspaceFilePlacement, "kind"> & { kind: "move" | "copy" | "delete"; sourceKind: string };
type Item = { reversing?: boolean; operationId?: string; placement: Placement; state: "staged" | "submitted" | "accepted" | "done" | "failed" | "unknown" | "skip"; detail?: string };
type Choice = { keep: boolean; repeat: boolean };
type Conflict = { name: string; suggestion: string; decide: (choice?: Choice) => void };

export function topLevelFiles(sources: readonly FileSource[]) {
  const keys = new Set(sources.map(source => source.uri));
  return sources.filter(source => {
    for (let path = parentFileTreePath(source.uri); path; path = parentFileTreePath(path)) {
      if (keys.has(path)) return false;
      if (path === parentFileTreePath(path)) break;
    }
    return true;
  });
}

function ConflictDialog({ conflict }: { conflict: Conflict }) {
  const [repeat, setRepeat] = useState(false);
  return <WarmActionDialog open title={t("tree.conflict", conflict.name)} description={t("tree.replace")}
    confirmText={t("tree.keep", conflict.suggestion)} onClose={() => conflict.decide()} closeOnConfirm={false}
    onConfirm={async () => conflict.decide({ keep: true, repeat })}>
    <label className="workspace-dialog-wide">
      <input type="checkbox" checked={repeat} onChange={event => setRepeat(event.target.checked)} />
      {t("tree.similar")}
    </label>
    <button type="button" onClick={() => conflict.decide({ keep: false, repeat })}>{t("tree.skip")}</button>
  </WarmActionDialog>;
}

export function useFileBatch(port: number, workspaceId: string | null, submit: ReturnType<typeof useWorkspaceFileOperations>["submit"],
  report: (message: string) => void) {
  const [items, setItems] = useState<Item[]>([]);
  const [conflict, setConflict] = useState<Conflict>();
  const [undo, setUndo] = useState<Placement[]>([]);
  const running = useRef<AbortController>();
  const [busy, setBusy] = useState(false);
  const scope = useMemo(() => ({ port, workspaceId }), [port, workspaceId]);
  const owner = useRef<typeof scope>();
  useLayoutEffect(() => {
    owner.current = scope;
    setItems([]); setUndo([]); setConflict(undefined); setBusy(false);
    return () => { owner.current = undefined; running.current?.abort(); running.current = undefined; };
  }, [scope]);

  const execute = async (placements: Placement[], { reversing = false, inline = false, retry = false } = {}) => {
    if (!placements.length) return;
    if (!workspaceId || owner.current !== scope) throw new Error(t("tree.changed"));
    if (running.current) throw new Error(t("tree.busy"));
    const controller = new AbortController();
    const { signal } = controller;
    running.current = controller;
    setBusy(true);
    const rows: Item[] = placements.map(placement => ({ placement, reversing, state: "staged" }));
    // 重试只替换失败行，保留同批原有的成功、未知和未执行项及其操作身份。
    const snapshot = () => {
      if (!retry) return [...rows];
      let index = 0;
      return items.map(item => item.state === "failed" ? rows[index++] : item);
    };
    const publish = () => { if (running.current === controller) setItems(snapshot()); };
    const inverse: Placement[] = [];
    try {
      publish();
      const previews = await previewWorkspaceFilePlacements(port, workspaceId,
        placements.map(({ sourceKind: _, ...item }) => item), signal);
      if (signal.aborted) return;
      if ((inline || reversing) && previews.some(item => item.conflict)) {
        throw new Error(reversing ? t("tree.undoUnavailable") : t("tree.conflict", placements[0].name));
      }
      const choices = new Map<string, Choice>();
      for (const [index, preview] of previews.entries()) {
        if (signal.aborted) return;
        const row = rows[index];
        const item = row.placement;
        let name = item.name;
        if (preview.conflict) {
          const key = item.sourceKind + "/" + preview.conflict;
          const choice = choices.get(key) ?? await new Promise<Choice | undefined>(resolve => {
            signal.addEventListener("abort", () => resolve(undefined), { once: true });
            setConflict({ name, suggestion: preview.available_name, decide: resolve });
          });
          if (running.current === controller) setConflict(undefined);
          if (!choice || signal.aborted) return;
          if (choice.repeat) choices.set(key, choice);
          if (!choice.keep) row.state = "skip";
          else name = preview.available_name;
        }
        row.placement = { ...item, name, expected_source_version: preview.source_version };
      }
      if (reversing) setUndo([]);
      for (const row of rows) {
        if (signal.aborted) break;
        if (row.state === "skip") continue;
        const { kind, name, directory_path, source_path, expected_source_version } = row.placement;
        row.state = "submitted";
        publish();
        try {
          const command = { sourcePath: source_path, sourceVersion: expected_source_version };
          const receipt = await submit(directory_path, kind === "copy"
            ? { ...command, kind, name, sourceScope: decodeFileTreePath(source_path).scope }
            : kind === "move" ? { ...command, kind, name } : { ...command, kind }, undefined,
            () => { row.state = "accepted"; publish(); }, id => { row.operationId = id; publish(); });
          if (!receipt) throw new Error(t("tree.changed"));
          row.state = receipt.state === "committed" ? "done" : receipt.effect === "none" ? "failed" : "unknown";
          row.detail = receipt.error_detail ?? undefined;
          const result = receipt.items[0];
          if (!reversing && kind === "move" && row.state === "done" && result?.published_version) {
            inverse.push({ kind, sourceKind: row.placement.sourceKind, source_path: result.path,
              directory_path: parentFileTreePath(source_path), name: decodeURIComponent(source_path.split("/").at(-1)!),
              expected_source_version: result.published_version });
          }
        } catch (error) {
          row.state = error instanceof WorkspaceFileIntentRejectedError ? "failed" : "unknown";
          row.detail = errorMessage(error);
        }
        publish();
        if (inline && row.state !== "done") throw new Error(row.detail || t(`tree.${row.state}`));
        if (row.state === "unknown") break;
      }
      if (running.current === controller && placements[0].kind === "move") {
        setUndo(inverse.length === rows.length ? inverse : []);
      }
    } catch (error) {
      if (!signal.aborted) throw error;
    } finally {
      if (running.current === controller) {
        running.current = undefined;
        setBusy(false);
        setItems(inline || (!retry && rows.length === 1 && rows[0].state === "done") ? [] : snapshot());
      }
    }
  };
  const place = (sources: readonly FileSource[], kind: Placement["kind"], directory?: string, name?: string) =>
    execute(topLevelFiles(sources).flatMap(source => {
      const parent = parentFileTreePath(source.uri);
      if (kind === "move" && !name && directory === parent) return [];
      return [{ kind, sourceKind: source.kind, source_path: source.uri, directory_path: directory ?? parent,
        name: name ?? source.label, expected_source_version: source.version }];
    }), { inline: name !== undefined });
  const failed = items.filter(item => item.state === "failed");
  const feedback = <>
    {conflict && <ConflictDialog key={conflict.suggestion} conflict={conflict} />}
    {!!items.length && <details className="tree-file-results">
      <summary aria-live="polite">{t("tree.fileBatch", items.filter(row => row.state === "done").length, items.length)}</summary>
      {items.map((row, index) => <div key={index}>{row.placement.source_path} → {row.placement.name} · {t(`tree.${row.state}`)} {row.detail} {row.operationId}</div>)}
      {busy ? <button type="button" onClick={() => running.current?.abort()}>{t("tree.stop")}</button>
        : <>{!!failed.length && <button type="button" onClick={() => void execute(failed.map(row => row.placement), { retry: true, reversing: failed[0].reversing })
          .catch(error => report(errorMessage(error)))}>{t("tree.retry")}</button>}
        <button type="button" onClick={() => setItems([])}>{t("dialogs.close")}</button></>}
    </details>}
  </>;
  return { place, feedback, canUndo: !busy && !!undo.length, undo: async () => {
    if (!undo.length) throw new Error(t("tree.undoUnavailable"));
    await execute(undo, { reversing: true });
  } };
}
