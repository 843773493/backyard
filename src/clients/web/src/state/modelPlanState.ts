import type { ModelPlan } from "../types/backend";
import type { ModelPlanDirectory } from "../api/workspaceDirectories";

export interface ModelPreferences {
  favorites: string[];
  hidden: string[];
  recent: string[];
}
export const EMPTY_MODEL_PREFERENCES: ModelPreferences = { favorites: [], hidden: [], recent: [] };

export interface ModelPickerRequest {
  anchor?: HTMLElement;
  directory: ReturnType<typeof ModelPlanDirectory.forWorkspace>;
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
