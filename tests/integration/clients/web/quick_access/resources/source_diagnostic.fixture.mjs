import { t } from '../../../../../../src/clients/shared/core/i18n/index.js';

export async function copySourceDiagnostic(picker, itemButtons) {
  const failed = picker.items.find(item => item.id?.endsWith('/failed'));
  const button = failed?.buttons?.find(item => item.tooltip === t('shell.copyDiagnostic'));
  if (!button) throw new Error('失败来源缺少安全诊断按钮');
  await navigator.clipboard.writeText('');
  itemButtons.fire({ item: failed, button });
  for (let attempt = 0; attempt < 300; attempt++) {
    const diagnostic = await navigator.clipboard.readText();
    if (diagnostic) return diagnostic;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  throw new Error('失败来源未复制原始诊断');
}
