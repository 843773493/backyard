import '../../../../../src/clients/workbench/src/bootstrap.js';

// 只在测试构建中提供。由浏览器场景在工作台恢复后加载，复用当前窗口的真实注册表。
Object.assign(globalThis, { registerExamplePanel: () => import('./examplePanel.js').then(module => module.register()) });

import { bindResourceAppearance } from '../../../../../src/clients/web/src/hooks/workspace/useResourceAppearance.js';
Object.assign(globalThis, { bindResourceAppearance });
