const button = document.querySelector('button[data-copy]');
const example = document.getElementById(button?.getAttribute('data-copy') ?? '');
const copyStatus = document.querySelector('[data-copy-status]');
const clipboard = navigator.clipboard;

if (button && example && copyStatus && typeof clipboard?.writeText === 'function') {
  button.addEventListener('click', async () => {
    copyStatus.textContent = '';
    try {
      await clipboard.writeText(example.textContent?.trim() ?? '');
      copyStatus.textContent = '已复制示例。';
    } catch {
      copyStatus.textContent = '无法复制，请手动选中示例文字并复制。';
    }
  });
  button.removeAttribute('hidden');
}
