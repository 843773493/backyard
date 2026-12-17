import type { ModelReference } from "../types/backend";

export function sameModel(
  left: ModelReference | null | undefined,
  right: ModelReference | null | undefined,
): boolean {
  return left != null && right != null
    && left.provider_id === right.provider_id && left.model_id === right.model_id;
}

export function modelReferenceKey(reference: ModelReference): string {
  return JSON.stringify([reference.provider_id, reference.model_id]);
}

export function configuredModelLabel(model: { name?: string | null; model: string; provider_name?: string | null }): string {
  const name = model.name?.trim() || model.model;
  return [name, model.provider_name?.trim()].filter(Boolean).join(" · ");
}
