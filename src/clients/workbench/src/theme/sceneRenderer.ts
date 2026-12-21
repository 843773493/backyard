import { createScene } from 'webwallgl';

declare global {
  interface Window {
    backyardCreateScene?: (options: Parameters<typeof createScene>[1]) => ReturnType<typeof createScene>;
  }
}

// 独立文档持有 WebGL、动画帧和输入监听，不修改工作台窗口的 DOM 构造域。
window.backyardCreateScene = options => createScene(document.body, options);
