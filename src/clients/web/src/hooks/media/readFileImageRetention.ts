import { TRANSCRIPT_COLLAPSE_GRACE_MS } from "../../state/threadHistoryCache";

const MAX_IMAGES = 96;
const MAX_BYTES = 8 * 1024 * 1024;

/** 只保留已经读到的图片源，和历史快照分开计量。 */
export class ReadFileImageRetention {
  private readonly images = new Map<string, { source: string; expires: number }>();
  private bytes = 0;
  private timer?: ReturnType<typeof setTimeout>;

  read(key: string): string | undefined {
    const image = this.images.get(key);
    return image && image.expires > performance.now() ? image.source : undefined;
  }

  retain(key: string, source: string): void {
    // data URL 用 UTF-16 上界计量，单张图片超过预算时不进入缓存。
    if (source.length * 2 > MAX_BYTES) return;
    this.remove(key);
    this.images.set(key, { source, expires: performance.now() + TRANSCRIPT_COLLAPSE_GRACE_MS });
    this.bytes += source.length * 2;
    this.prune();
  }

  private remove(key: string): void {
    const image = this.images.get(key);
    if (!image) return;
    this.images.delete(key);
    this.bytes -= image.source.length * 2;
  }

  private prune(): void {
    const now = performance.now();
    clearTimeout(this.timer);
    for (const [key, { expires }] of this.images) {
      if (expires > now && this.bytes <= MAX_BYTES && this.images.size <= MAX_IMAGES) {
        this.timer = setTimeout(() => this.prune(), expires - now);
        return;
      }
      this.remove(key);
    }
    this.timer = undefined;
  }
}
