import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect } from 'playwright/test';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';

/** 在真实 Composer 上验证主题包声明的真实装饰、输入与发送，不注入测试样式。 */
export async function previewComposerFrame({ page, artifacts, sessionId, modelUrl }) {
  const threads = page.locator(`section.backyard-thread[data-session-id="${sessionId}"]`);
  const result = { layouts: [], devicePixelRatio: await page.evaluate(() => devicePixelRatio) };
  const errors = [];
  const pickers = thread => thread.locator('.composer-agent-button, .composer-model-pill');
  const inspect = async (name, thread) => {
    result.phase = name;
    const composer = thread.locator('.new-chat-input-area');
    await expect(composer.locator('.composer-ornament')).toHaveCSS('pointer-events', 'none');
    await expect(composer.locator('.composer-ornament')).toBeVisible();
    await expect(composer.locator('.composer-ornament-corner.left')).toBeVisible();
    await expect(composer.locator('.composer-ornament-corner.right')).toBeVisible();
    assert.equal(await composer.locator('.composer-ornament-edging').count(), 2);
    for (const role of ['center', 'cap', 'body', 'corner', 'edging']) {
      assert((await composer.evaluate((node, role) => getComputedStyle(node).getPropertyValue('--backyard-theme-composer-ornament-' + role), role))
        .includes('/ornament/' + role), '必须由主题包资源入口提供装饰 ' + role);
    }
    await thread.getByTestId('composer-input').click();
    await expect(thread.getByTestId('composer-input')).toBeFocused();
    await thread.getByTestId('composer-send').click({ trial: true });
    const geometry = await composer.evaluate(node => {
      const frame = node.querySelector('.composer-ornament');
      const backdrop = node.previousElementSibling;
      const leaves = getComputedStyle(backdrop, '::after');
      return { composer: node.getBoundingClientRect().toJSON(), frame: frame.getBoundingClientRect().toJSON(),
        backdrop: backdrop.getBoundingClientRect().toJSON(),
        input: node.querySelector('[data-testid="composer-input"]').getBoundingClientRect().toJSON(),
        leavesWidth: parseFloat(leaves.width), leavesHeight: parseFloat(leaves.height), leavesCenter: parseFloat(leaves.left),
        band: backdrop.querySelector('.composer-ornament-band.top').getBoundingClientRect().toJSON(),
        bottomBands: [...frame.querySelectorAll('.composer-ornament-band:is(.bottom-left, .bottom-right)')]
          .map(band => band.getBoundingClientRect().toJSON()),
        topEdging: frame.querySelector('.composer-ornament-edging.top').getBoundingClientRect().toJSON(),
        cap: backdrop.querySelector('.composer-ornament-cap').getBoundingClientRect().toJSON(),
        repeat: getComputedStyle(frame.querySelector('.composer-ornament-body')).backgroundRepeat,
      };
    });
    assert(Math.abs(geometry.leavesWidth / geometry.leavesHeight - 772 / 275) < .01);
    assert(Math.abs(geometry.leavesCenter - geometry.backdrop.width / 2) < 1);
    assert(geometry.input.top >= Math.max(geometry.band.bottom, geometry.topEdging.bottom), '输入文字必须避开顶部藤蔓与细藤边');
    assert(geometry.input.top - geometry.topEdging.bottom <= 16, '细藤边与输入行之间应保持紧凑');
    assert(Math.abs(geometry.band.width / geometry.backdrop.width - .8) < .001);
    assert.equal(geometry.bottomBands.length, 2);
    for (const band of geometry.bottomBands) {
      assert(Math.abs(band.width / geometry.frame.width - .2) < .001, '两侧横藤各占 Composer 装饰宽度的 20%');
    }
    assert(Math.abs(geometry.cap.width / geometry.cap.height - 180 / 81) < .01);
    // 布局尺寸按 1/64 CSS 像素取整；直接核对高度误差，避免窄图放大比例误差。
    assert(Math.abs(geometry.band.height - geometry.band.width * 81 / 1228) < 1 / 32);
    assert.equal(geometry.repeat, 'repeat-x');
    await page.screenshot({ path: path.join(artifacts, `composer-frame-${name}.png`) });
    await thread.locator('footer.composer').screenshot({ path: path.join(artifacts, `composer-frame-${name}-detail.png`) });
    result.layouts.push({ name, viewport: page.viewportSize(), ...geometry });
  };
  try {
    await page.setViewportSize({ width: 1480, height: 900 });
    await threads.first().getByTestId('composer-input').fill('枝叶映着湖面，让输入框融入这片风景。');
    await inspect('desktop', threads.first());
    const desktopPickers = pickers(threads.first());
    await expect(desktopPickers).toHaveCount(2);
    for (const button of await desktopPickers.all()) await expect(button.locator('.button-label')).toBeVisible();
    await testControl({ action: 'plan_chat', session_id: sessionId,
      thread_id: await threads.first().getAttribute('data-thread-id'), model: 'theme-preview', url: modelUrl,
      responses: [{ response_id: 'composer-frame-preview', deltas: [{ role: 'assistant', content: '装饰边框下的输入与发送正常。' }], finish_reason: 'stop' }] });
    await threads.first().getByTestId('composer-send').click();
    await expect(threads.first().locator('.chat-response-bubble').filter({ hasText: '装饰边框下的输入与发送正常。' })).toBeVisible({ timeout: 60000 });
    await expect(threads.first().locator('#interruptButton')).toBeHidden({ timeout: 60000 });
    await threads.first().getByTestId('composer-input').fill(Array.from({ length: 18 }, (_, i) => `第 ${i + 1} 行：边缘随输入增高，叶簇与藤蔓保持比例。`).join('\n'));
    await inspect('tall', threads.first());
    assert(result.layouts.at(-1).composer.height > result.layouts[0].composer.height + 80);
    await threads.first().getByTestId('composer-input').fill('窄窗口与分屏也能输入。');
    await page.setViewportSize({ width: 1920, height: 960 });
    await inspect('wide', threads.first());
    await page.setViewportSize({ width: 620, height: 760 });
    await inspect('narrow', threads.first());
    assert(result.layouts.at(-1).composer.width < 400, '窄屏必须实际触发 Composer 容器规则');
    const narrowPickers = pickers(threads.first());
    for (const button of await narrowPickers.all()) {
      await expect(button).toHaveAccessibleName(/\S/);
      await expect(button.locator('.button-label')).toBeHidden();
    }
    const agent = narrowPickers.first();
    await agent.click();
    await expect(page.getByRole('searchbox', { name: '搜索 Agent' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(agent).toBeFocused();
    result.compactSelectors = true;
    await page.setViewportSize({ width: 1480, height: 900 });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.splitEditorRight'));
    await expect(threads).toHaveCount(2);
    await threads.nth(1).getByTestId('composer-input').fill('右侧分屏。');
    await expect.poll(() => threads.evaluateAll(nodes => {
      const [left, right] = nodes.map(node => node.getBoundingClientRect().width);
      return Math.abs(right - left);
    }), { message: '两个编辑器组应均分可用区域' }).toBeLessThan(2);
    await inspect('split', threads.nth(1));
    const split = result.layouts.at(-1).composer;
    const rightThread = await threads.nth(1).boundingBox();
    assert(split.width < result.layouts[0].composer.width, '分屏后边框应跟随输入框收窄');
    assert(split.left >= rightThread.x && split.right <= rightThread.x + rightThread.width, '输入框不得溢出所属编辑器组');
    result.sentAndReplied = true;
    result.phase = 'complete';
  } catch (error) {
    errors.push(error);
  } finally {
    try {
      for (const composer of await threads.locator('.new-chat-input-area').all()) {
        await composer.getByTestId('composer-input').fill('');
      }
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.joinAllGroups'));
    } catch (error) {
      errors.push(error);
    }
    result.errors = errors.map(error => String(error.stack ?? error));
    await writeFile(path.join(artifacts, 'composer-frame-result.json'), JSON.stringify(result, null, 2));
  }
  if (errors.length) throw new AggregateError(errors, 'Composer 装饰试验或清理失败');
  return result;
}
