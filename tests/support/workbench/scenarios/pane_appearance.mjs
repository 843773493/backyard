import assert from 'node:assert/strict';
import path from 'node:path';

/** 取实际合成画面中的典型底面和笔画。装饰性边线不参与采样。 */
export async function paneSample(locator, artifacts, id, minimum = 4.5) {
  assert.equal(await locator.count(), 1, id + ' 未唯一命中');
  assert.ok(await locator.isVisible(), id + ' 不可见');
  const png = await locator.screenshot({ path: path.join(artifacts, id + '.png'), animations: 'disabled' });
  const sample = await locator.evaluate(async (node, data) => {
    const image = await createImageBitmap(new Blob([Uint8Array.from(atob(data), c => c.charCodeAt(0))], { type: 'image/png' }));
    const canvas = new OffscreenCanvas(image.width, image.height);
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0);
    image.close();
    const { width, height } = canvas;
    const pixels = context.getImageData(2, 3, width - 4, height - 6).data;
    const values = [];
    const linear = v => v <= 10 ? v / 3294.6 : ((v / 255 + .055) / 1.055) ** 2.4;
    for (let i = 0; i < pixels.length; i += 4) {
      values.push(.2126 * linear(pixels[i]) + .7152 * linear(pixels[i + 1]) + .0722 * linear(pixels[i + 2]));
    }
    values.sort((a, b) => a - b);
    const median = values[Math.floor(values.length / 2)];
    const offset = Math.floor(values.length * .005);
    const contrast = Math.max((median + .05) / (values[offset] + .05), (values.at(-1 - offset) + .05) / (median + .05));
    return { width, height, color: getComputedStyle(node).color, median, contrast };
  }, png.toString('base64'));
  assert.ok(sample.contrast >= minimum, id + ' 合成对比不足 ' + JSON.stringify(sample));
  return { id, ...sample };
}
