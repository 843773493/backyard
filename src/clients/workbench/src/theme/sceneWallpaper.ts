import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { SceneInstance } from 'webwallgl';
import type { SceneFit } from '../../../web/src/theme/appearance.js';

export interface SceneBackground { url: string; fit: SceneFit }
export type SceneWallpaperStatus = 'none' | 'loading' | 'playing' | 'still' | 'reduced' | 'unavailable' | 'failed';

// 仅发布主窗口的实际播放结果；设置页不探测素材或创建另一个播放器。
let status: SceneWallpaperStatus = 'none';
const statusChange = new Emitter<void>();
export const sceneWallpaperStatus = { get: () => status, subscribe: (listener: () => void) => {
  const subscription = statusChange.event(listener);
  return () => subscription.dispose();
} };
function publish(value: SceneWallpaperStatus): void {
  if (value === status) return;
  status = value;
  statusChange.fire();
}

interface Playback {
  abort: AbortController;
  layer: HTMLElement;
  player?: SceneInstance;
  deadline?: number;
  remaining: number;
  startedAt: number;
  ready: boolean;
}

export class SceneWallpaper extends Disposable {
  private scene?: SceneBackground;
  private playback?: Playback;
  private readonly window: Window;

  constructor(private readonly container: HTMLElement, private readonly onFailure: (error: unknown) => void) {
    super();
    this.window = container.ownerDocument.defaultView!;
    this.container.ownerDocument.addEventListener('visibilitychange', this.visibilityChanged);
  }

  set(scene?: SceneBackground, idle: SceneWallpaperStatus = 'none'): void {
    if (scene && scene.url === this.scene?.url) {
      if (scene.fit !== this.scene.fit) this.playback?.player?.setFit(scene.fit);
      this.scene = scene;
      return;
    }
    this.clearPlayback();
    this.scene = scene;
    publish(scene ? 'loading' : idle);
    if (scene) this.visibilityChanged();
  }

  private readonly visibilityChanged = (): void => {
    const visible = !this.container.ownerDocument.hidden;
    const playback = this.playback;
    if (playback) {
      if (visible) {
        playback.player?.resume();
        if (!playback.ready) this.armDeadline(playback);
      } else {
        playback.player?.pause();
        this.stopDeadline(playback);
      }
    } else if (visible && this.scene && status === 'loading') {
      const layer = this.container.ownerDocument.createElement('div');
      layer.className = 'boxteam-scene-wallpaper';
      layer.setAttribute('aria-hidden', 'true');
      this.container.prepend(layer);
      const playback: Playback = { layer, abort: new AbortController(), remaining: 30_000, startedAt: 0, ready: false };
      this.playback = playback;
      this.armDeadline(playback);
      void this.load(playback, this.scene.url).catch(error => this.fail(playback, error));
    }
  };

  private armDeadline(playback: Playback): void {
    if (playback.deadline !== undefined) return;
    playback.startedAt = performance.now();
    playback.deadline = this.window.setTimeout(() => {
      this.fail(playback, new Error('Scene wallpaper did not produce its first frame within 30 seconds'));
    }, playback.remaining);
  }

  private stopDeadline(playback: Playback): void {
    if (playback.deadline === undefined) return;
    this.window.clearTimeout(playback.deadline);
    playback.deadline = undefined;
    playback.remaining = Math.max(0, playback.remaining - (performance.now() - playback.startedAt));
  }

  private async load(playback: Playback, url: string): Promise<void> {
    const { signal } = playback.abort;
    const { createScene } = await import('webwallgl');
    signal.throwIfAborted();
    const readAsset = async (name: 'project.json' | 'scene.pkg', assetSignal: AbortSignal) => {
      const response = await fetch(`${url}/${name}`, { signal: assetSignal, credentials: 'same-origin', redirect: 'error' });
      if (!response.ok) throw new Error(`${name}: HTTP ${response.status} (${response.headers.get('X-Request-ID') ?? 'no request ID'})`);
      return response;
    };
    const project: unknown = await (await readAsset('project.json', signal)).json();
    signal.throwIfAborted();
    // 注册后的开发包也可能被外部修改；不用上游的多媒体入口或散装目录探测。
    if (typeof project !== 'object' || project === null
      || !('type' in project) || typeof project.type !== 'string' || project.type.toLowerCase() !== 'scene'
      || !('file' in project) || (project.file !== 'scene.json' && project.file !== 'scene.pkg')
      || ('dependency' in project && project.dependency)) throw new Error(`Invalid or inaccessible Scene project: ${url}`);

    const document = this.container.ownerDocument;
    if (document.hidden) {
      await new Promise<void>(resolve => {
        const done = () => {
          document.removeEventListener('visibilitychange', listener);
          signal.removeEventListener('abort', done);
          resolve();
        };
        const listener = () => { if (!document.hidden) done(); };
        document.addEventListener('visibilitychange', listener);
        signal.addEventListener('abort', done, { once: true });
      });
    }
    signal.throwIfAborted();
    const player = playback.player = createScene(playback.layer, {
      fit: this.scene!.fit, fps: 24, renderDpr: 1, volume: 0, scripts: false, audio: null, media: null,
      localAssets: 'off', mountTimeoutMs: 0, onError: error => this.fail(playback, error),
    });
    await player.load({
      key: url, project: async () => project,
      scenePkg: async assetSignal => (await readAsset('scene.pkg', assetSignal ?? signal)).arrayBuffer(),
    });
    signal.throwIfAborted();
    playback.ready = true;
    this.stopDeadline(playback);
    if (document.hidden) player.pause();
    player.setFit(this.scene!.fit);
    playback.layer.classList.add('is-ready');
    publish('playing');
  }

  private fail(playback: Playback, error: unknown): void {
    if (this.playback !== playback) return;
    this.clearPlayback();
    publish('failed');
    this.onFailure(error);
  }

  private clearPlayback(): void {
    const current = this.playback;
    if (!current) return;
    this.playback = undefined;
    current.layer.remove();
    this.stopDeadline(current);
    current.abort.abort();
    current.player?.destroy({ releasePkgCache: true });
  }

  override dispose(): void {
    this.container.ownerDocument.removeEventListener('visibilitychange', this.visibilityChanged);
    this.set();
    super.dispose();
  }
}
