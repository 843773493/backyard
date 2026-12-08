import { watchConfigChanges } from "../api/configSources";
import { getApiBaseUrl } from "../api/http";
import { listModelPlans } from "../api/workspace";
import { gatewayWorkspaceKey, workspaceOwnerFromKey, type GatewayWorkspaceRequestTarget } from "../api/workspaceIdentity";
import type { ModelPlan, ModelPlans } from "../types/backend";

export interface ModelPreferences {
  favorites: string[];
  hidden: string[];
  recent: string[];
}
export const EMPTY_MODEL_PREFERENCES: ModelPreferences = { favorites: [], hidden: [], recent: [] };

export interface ModelPickerRequest {
  anchor?: HTMLElement;
  directory: ModelPlanDirectory;
  currentPlanId: string | null;
  agentId: string;
  onSelect(planId: string | null): Promise<void>;
  onManage?(planId?: string): void;
}

export function updateModelPreference(current: ModelPreferences, id: string,
  action: "favorite" | "hide" | "use"): ModelPreferences {
  if (action === "use") return { ...current, recent: [id, ...current.recent.filter(item => item !== id)].slice(0, 10) };
  const field = action === "favorite" ? "favorites" : "hidden";
  return { ...current, [field]: current[field].includes(id)
    ? current[field].filter(item => item !== id) : [...current[field], id] };
}

export function modelPlanSearch(plan: ModelPlan): string {
  return [plan.name, plan.model_plan_id, ...[plan.primary, ...plan.fallbacks].flatMap(model =>
    [model.name, model.model, model.provider_name, model.model_ref.provider_id, model.model_ref.model_id])].join(" ");
}

type DirectorySnapshot = { value?: ModelPlans; error?: unknown; loading: boolean };
const emptyDirectory: DirectorySnapshot = { loading: true };
const directories = new Map<string, ModelPlanDirectory>();

/** 同一工作区的 Composer 和设置共用已生效目录。 */
export class ModelPlanDirectory {
  /** 只读取现有订阅已确认的结果，首页浏览不会创建目录或触发请求。 */
  static peekLoaded(port: number, target: GatewayWorkspaceRequestTarget): ModelPlans | undefined {
    const snapshot = directories.get(JSON.stringify([getApiBaseUrl(port), gatewayWorkspaceKey(target)]))?.getSnapshot();
    return snapshot && !snapshot.loading && !snapshot.error ? snapshot.value : undefined;
  }

  static forWorkspace(port: number, selection: string | GatewayWorkspaceRequestTarget): ModelPlanDirectory {
    const key = typeof selection === "string" ? selection : gatewayWorkspaceKey(selection);
    const id = JSON.stringify([getApiBaseUrl(port), key]);
    const owner = workspaceOwnerFromKey(key);
    const target = typeof selection === "string"
      ? { gateway_id: owner.gatewayId, workspace_id: owner.workspaceId } : selection;
    const directory = directories.get(id) ?? new ModelPlanDirectory(port, target, id);
    directories.set(id, directory);
    return directory;
  }

  private snapshot = emptyDirectory;
  private readonly listeners = new Set<() => void>();
  private abort?: AbortController;
  private inFlight?: Promise<void>;
  private invalidation = 0;
  private requiredRevision = 0;
  private constructor(private readonly port: number, private readonly target: GatewayWorkspaceRequestTarget, private readonly id: string) {}

  getSnapshot = (): DirectorySnapshot => this.snapshot;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    if (!this.abort) {
      directories.set(this.id, this);
      const abort = this.abort = new AbortController();
      let connected = false;
      void watchConfigChanges(this.target, abort.signal, event => {
        if (!event) {
          if (connected) this.invalidate();
          connected = true;
          return;
        }
        if (event.source === "session-defaults" || event.result !== "applied") return;
        const revision = event.active_revision;
        if (event.applied_paths.length ? !event.applied_paths.some(path =>
          /^\/llm(?:$|\/(?:model_plans|providers)(?:\/|$))/.test(path)) : revision == null) return;
        if (revision != null) {
          if (revision <= Math.max(this.requiredRevision, this.snapshot.value?.active_revision ?? 0)) return;
          this.requiredRevision = revision;
        }
        this.invalidate();
      }).catch(error => {
        if (!abort.signal.aborted) this.publish({ ...this.snapshot, loading: false, error });
      });
      void this.refresh();
    }
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size) return;
      this.abort?.abort();
      this.abort = undefined;
      this.inFlight = undefined;
      if (directories.get(this.id) === this) directories.delete(this.id);
    };
  };

  private publish(snapshot: DirectorySnapshot): void {
    this.snapshot = snapshot;
    for (const listener of this.listeners) listener();
  }

  private invalidate(): void {
    this.invalidation++;
    void this.refresh();
  }

  refresh = (): Promise<void> => {
    if (this.inFlight) return this.inFlight;
    const abort = this.abort;
    if (!abort) return Promise.resolve();
    const generation = this.invalidation;
    this.publish({ value: this.snapshot.value, loading: true });
    this.inFlight = listModelPlans(this.port, this.target, false, abort.signal).then(value => {
      if (!abort.signal.aborted && this.invalidation === generation && value.active_revision >= this.requiredRevision
        && value.active_revision >= (this.snapshot.value?.active_revision ?? 0)) {
        this.publish({ value, loading: false });
      }
    }).catch(error => {
      if (!abort.signal.aborted && this.invalidation === generation) {
        this.publish({ value: this.snapshot.value, error, loading: false });
      }
    }).finally(() => {
      if (abort.signal.aborted) return;
      this.inFlight = undefined;
      if (this.invalidation !== generation) void this.refresh();
    });
    return this.inFlight;
  };
}

type SelectionStatus = "pending" | "unconfirmed";
const selections = new Map<string, SelectionStatus>();
const selectionListeners = new Set<() => void>();
export const planSelectionStatus = (key: string | null): SelectionStatus | undefined => key ? selections.get(key) : undefined;
export class UnconfirmedPlanSelectionError extends Error {}
export function observePlanSelection(listener: () => void): () => void {
  selectionListeners.add(listener);
  return () => { selectionListeners.delete(listener); };
}
export async function withPlanSelection(key: string, select: () => Promise<void>): Promise<void> {
  if (selections.get(key) === "pending") return;
  selections.set(key, "pending");
  for (const listener of selectionListeners) listener();
  try { await select(); }
  catch (error) {
    if (error instanceof UnconfirmedPlanSelectionError) selections.set(key, "unconfirmed");
    throw error;
  }
  finally {
    if (selections.get(key) === "pending") selections.delete(key);
    for (const listener of selectionListeners) listener();
  }
}
