const QUALITY = {
  economy: { pixels: 550_000, quality: -10, delivery: 0.65 },
  balanced: { pixels: 1_100_000, quality: 0, delivery: 1 },
  sharp: { pixels: 2_200_000, quality: 12, delivery: 1.6 },
};

export function browserStreamQuality(id) {
  if (!Object.hasOwn(QUALITY, id)) throw new Error("未知画面画质");
  return QUALITY[id];
}

export function limitFrameSize({ width, height, pixelRatio }, pixelBudget) {
  const scale = Math.min(pixelRatio, Math.sqrt(pixelBudget / (width * height)));
  return {
    scale,
    width: Math.max(1, Math.floor(width * scale)),
    height: Math.max(1, Math.floor(height * scale)),
  };
}

// CDP 可对输出取整；只读 JPEG 的帧头，不解码像素。
export function jpegFrameSize(jpeg) {
  for (let offset = 2; offset + 9 <= jpeg.length && jpeg[offset] === 0xff;) {
    const marker = jpeg[offset + 1];
    if (marker === 0xc0 || marker === 0xc1 || marker === 0xc2) {
      return { pixelWidth: jpeg.readUInt16BE(offset + 7), pixelHeight: jpeg.readUInt16BE(offset + 5) };
    }
    if (marker === 0xda || marker === 0xd9) break;
    const size = jpeg.readUInt16BE(offset + 2);
    if (size < 2) break;
    offset += 2 + size;
  }
  throw new Error("无法读取浏览器 JPEG 帧尺寸");
}
