import { stripCommandMarkerLines } from "@backyard/plugin-sdk/terminal-command-markers";

const MAX_SIZE_CHANGES = 256;

/**
 * 边界以原始 buffer 的 UTF-16 偏移表示。只保留实际产生输出的尺寸。
 * @typedef {{offset: number, cols: number, rows: number}} Dimension
 */

/** @param {Dimension[]} dimensions */
export function recordOutputDimensions(dimensions, offset, cols, rows, trimmedLength) {
  const last = dimensions.at(-1);
  if (cols > 0 && rows > 0 && (last?.cols !== cols || last.rows !== rows)) {
    dimensions = [...dimensions.slice(1 - MAX_SIZE_CHANGES), { offset, cols, rows }];
  }
  if (!trimmedLength) return dimensions;
  // 裁掉正文前缀时，保留对第一个剩余字符生效的尺寸。
  const firstRemaining = dimensions.findLastIndex(size => size.offset <= trimmedLength);
  return dimensions.slice(Math.max(0, firstRemaining)).map(size => ({
    ...size, offset: Math.max(0, size.offset - trimmedLength),
  }));
}

/** @param {string} buffer @param {Dimension[]} dimensions */
export function displayOutputSnapshot(buffer, dimensions) {
  let index = 0;
  let removedLength = 0;
  const displayDimensions = [];
  const displayBuffer = stripCommandMarkerLines(buffer, (start, end) => {
    while (index < dimensions.length && dimensions[index].offset < end) {
      const size = dimensions[index++];
      displayDimensions.push({ ...size, offset: Math.min(size.offset, start) - removedLength });
    }
    removedLength += end - start;
  });
  for (; index < dimensions.length; index++) {
    const size = dimensions[index];
    displayDimensions.push({ ...size, offset: size.offset - removedLength });
  }
  // 同一标记行内发生多次变化时，只保留下一段可见输出生效的尺寸。
  return {
    display_buffer: displayBuffer,
    display_dimensions: displayDimensions.filter((size, index) => size.offset < displayBuffer.length
      && size.offset !== displayDimensions[index + 1]?.offset),
  };
}
