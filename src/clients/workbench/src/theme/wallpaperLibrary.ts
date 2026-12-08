import type { LocalWallpaperSelection } from '../../../web/src/theme/appearance.js';
import { gateway } from '../workspace/agentApi.js';

export interface WallpaperCatalog {
  items: (Pick<LocalWallpaperSelection, 'library_id' | 'project_id'> & { title: string })[];
  has_directory: boolean;
  skipped: number;
}

function library(gatewayId: string): string {
  return '/api/gateway/wallpaper-library/' + encodeURIComponent(gatewayId);
}

export function browseWallpaperLibrary(gatewayId: string, source: LocalWallpaperSelection['source'], signal: AbortSignal) {
  return gateway.request<WallpaperCatalog>(`${library(gatewayId)}/sources/${source}`, { signal });
}

export function configureWallpaperDirectory(gatewayId: string, directory: string, signal: AbortSignal) {
  return gateway.request<WallpaperCatalog>(`${library(gatewayId)}/sources/manual`, {
    method: 'PUT', body: JSON.stringify({ directory }), signal,
  });
}

export function wallpaperAssetUrl(selection: LocalWallpaperSelection, asset?: 'thumbnail' | 'preview', base = location.href): string {
  const key = [selection.source, selection.library_id, selection.project_id].map(encodeURIComponent).join('/');
  return new URL(`${library(selection.gateway_id)}/assets/${key}${asset ? '/' + asset : ''}`, base).href;
}
