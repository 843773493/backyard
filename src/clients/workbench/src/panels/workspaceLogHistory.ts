import type { GatewayDiagnosticLog } from '../../../web/src/types/backend.js';
import type { GatewayDiagnosticLogRangeDTO, GatewayDiagnosticLogWindowDTO } from '../../../web/src/types/protocol_generated/backyard/gateway/v2/public.js';

const pageBytes = 64 * 1024;
const windowBytes = 256 * 1024;

interface Segment {
  text: string;
  range: GatewayDiagnosticLogRangeDTO;
}

export type LogReadDirection = 'before' | 'after';
export type LogReadingAnchor = { cursor: string; offset: number };

function size(segment: Segment): number {
  return segment.range.end_offset - segment.range.start_offset;
}

function appendSegments(segments: Segment[], next: Segment): void {
  const last = segments.at(-1);
  if (last && last.range.end_offset === next.range.start_offset && size(last) + size(next) <= pageBytes) {
    segments[segments.length - 1] = {
      text: last.text + next.text,
      range: { ...last.range, end_offset: next.range.end_offset, end_cursor: next.range.end_cursor },
    };
  } else {
    segments.push(next);
  }
}

function trim(segments: Segment[], direction: LogReadDirection): Segment[] {
  let total = segments.reduce((count, segment) => count + size(segment), 0);
  while (total > windowBytes) {
    total -= size((direction === 'before' ? segments.pop() : segments.shift())!);
  }
  return segments;
}

function frameSegments(log: GatewayDiagnosticLog): Segment[] {
  const position = log.position!;
  const range = position.range!;
  const parts: Segment[] = [];
  const points = position.cuts.length ? Array.from(log.tail) : undefined;
  let start = range.start_offset;
  let cursor = range.start_cursor;
  let codepoint = 0;
  for (const cut of position.cuts) {
    parts.push({ text: points!.slice(codepoint, cut.codepoint).join(''),
      range: { ...range, start_offset: start, start_cursor: cursor, end_offset: cut.offset, end_cursor: cut.cursor } });
    start = cut.offset;
    cursor = cut.cursor;
    codepoint = cut.codepoint;
  }
  parts.push({ text: points ? points.slice(codepoint).join('') : log.tail,
    range: { ...range, start_offset: start, start_cursor: cursor } });
  return parts;
}

/** 近期正文持续推进；只有用户的阅读动作改变屏幕上的窗口。 */
export class WorkspaceLogHistory {
  private latest: Segment[] = [];
  private legacyLatest = '';
  private reading?: { parts: Segment[]; legacy?: string; hasNewer: boolean };
  private observed?: { id: string; range: GatewayDiagnosticLogRangeDTO };
  private floor?: { file: string; offset: number };
  private waitingToFollow = false;
  stale = false;

  get positioned(): boolean { return this.observed !== undefined; }
  get following(): boolean { return !this.reading || this.waitingToFollow; }
  get text(): string {
    if (this.reading?.legacy !== undefined) return this.reading.legacy;
    if (!this.reading && !this.positioned) return this.legacyLatest;
    return (this.reading?.parts ?? this.latest).map(part => part.text).join('');
  }

  anchorAt(offset: number, eol: string): LogReadingAnchor | undefined {
    for (const part of this.reading?.parts ?? this.latest) {
      const length = part.text.replace(/\r\n|\r|\n/g, eol).length;
      if (offset < length) return { cursor: part.range.start_cursor, offset };
      offset -= length;
    }
  }

  offsetOf(anchor: LogReadingAnchor, eol: string): number | undefined {
    let offset = 0;
    for (const part of this.reading?.parts ?? this.latest) {
      if (part.range.start_cursor === anchor.cursor) return offset + anchor.offset;
      offset += part.text.replace(/\r\n|\r|\n/g, eol).length;
    }
  }

  accept(log: GatewayDiagnosticLog, append: boolean, baseline: boolean): GatewayDiagnosticLogRangeDTO | undefined {
    if (!log.position?.range) {
      this.observed = undefined;
      this.legacyLatest = (append ? this.legacyLatest + log.tail : log.tail)
        .split('\n').slice(-300).join('\n').slice(-windowBytes);
      return;
    }
    const previous = this.latest.at(-1)?.range;
    const { range, observation_id: observation } = log.position;
    const observed = this.observed;
    // 清除下限可能领先实时观察。重连只比较真实帧的文件和尾端。
    const reset = observed && (observed.range.file_id !== range.file_id || (baseline
      ? range.end_offset < observed.range.end_offset
        || range.end_offset === observed.range.end_offset && range.end_cursor !== observed.range.end_cursor
      : observed.id !== observation));
    if (reset) {
      this.stale = !!this.reading;
      this.floor = undefined;
      if (this.waitingToFollow) this.follow(true);
    }
    this.observed = { id: observation, range };
    const parts = frameSegments(log);
    const floor = this.floor?.file === range.file_id ? this.floor.offset : 0;
    const split = parts.find(part => part.range.start_offset < floor && part.range.end_offset > floor);
    const visible = parts.filter(part => part.range.start_offset >= floor);
    if (append && !split && previous?.end_cursor === range.start_cursor) {
      for (const part of visible) if (size(part)) appendSegments(this.latest, part);
      trim(this.latest, 'after');
    } else if (!append || !previous || range.end_offset >= previous.end_offset) {
      this.latest = visible.length ? visible : [{
        text: '', range: { ...range, start_offset: range.end_offset, start_cursor: range.end_cursor },
      }];
    }
    if (this.waitingToFollow) this.follow();
    return split?.range;
  }

  lock(): void {
    if (!this.reading) {
      this.reading = { parts: [...this.latest], legacy: this.positioned ? undefined : this.legacyLatest, hasNewer: false };
    }
    this.waitingToFollow = false;
  }

  follow(force = false): void {
    const shown = this.reading?.parts.at(-1)?.range;
    const latest = this.latest.at(-1)?.range;
    this.waitingToFollow = !force && !!shown && !!latest && !this.stale
      && shown.file_id === latest.file_id && shown.end_offset > latest.end_offset;
    if (!this.waitingToFollow) this.reading = undefined;
    this.stale = false;
  }

  atLiveEdge(): boolean {
    const shown = this.reading?.parts.at(-1)?.range;
    const latest = this.latest.at(-1)?.range;
    return shown ? !this.stale && shown.end_cursor === latest?.end_cursor
      : this.reading?.legacy === this.legacyLatest;
  }

  clear(): void {
    const latest = this.latest.at(-1)?.range;
    const shown = this.reading?.parts.at(-1)?.range;
    const end = shown?.file_id === latest?.file_id && shown && latest && shown.end_offset > latest.end_offset ? shown : latest;
    this.floor = end ? { file: end.file_id, offset: end.end_offset } : undefined;
    this.latest = end ? [{ text: '', range: { ...end, start_offset: end.end_offset, start_cursor: end.end_cursor } }] : [];
    this.legacyLatest = '';
    this.follow(true);
  }

  locate(text: string, window?: GatewayDiagnosticLogWindowDTO): void {
    const latest = this.latest.at(-1)?.range;
    const range = window?.range;
    this.floor = undefined;
    this.stale = !!range && !!latest && range.file_id !== latest.file_id;
    this.waitingToFollow = false;
    this.reading = window && range ? { parts: [{ text, range }], hasNewer: window.has_newer }
      : { parts: [], legacy: text, hasNewer: false };
  }

  boundary(direction: LogReadDirection): GatewayDiagnosticLogRangeDTO | undefined {
    if (!this.positioned || this.stale) return;
    const parts = this.reading?.parts ?? this.latest;
    if (direction === 'before') {
      const start = parts[0]?.range;
      return start && start.start_offset > this.floorOffset(start.file_id) ? start : undefined;
    }
    const end = this.reading?.parts.at(-1)?.range;
    const latest = this.latest.at(-1)?.range;
    if (end && (this.reading?.hasNewer || latest?.file_id === end.file_id && latest.end_offset > end.end_offset)) return end;
  }

  floorOffset(file: string): number {
    return this.floor?.file === file ? this.floor.offset : 0;
  }

  merge(direction: LogReadDirection, window: GatewayDiagnosticLogWindowDTO, repair = false): boolean {
    const range = window.range;
    const reading = this.reading;
    const parts = repair ? this.latest : reading?.parts;
    if (!range || !parts?.length || !repair && this.stale) return false;
    const edge = (direction === 'before' ? parts[0] : parts.at(-1))!.range;
    if (edge.file_id !== range.file_id || (direction === 'before'
      ? edge.start_cursor !== range.end_cursor : edge.end_cursor !== range.start_cursor)) return false;
    if (range.end_offset > range.start_offset) {
      if (direction === 'before') parts.unshift({ text: window.text, range });
      else appendSegments(parts, { text: window.text, range });
      trim(parts, repair ? 'after' : direction);
    }
    if (!repair && direction === 'after' && reading) reading.hasNewer = window.has_newer;
    return true;
  }
}
