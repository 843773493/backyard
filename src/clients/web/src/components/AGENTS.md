# 目录用途

存放浏览器前端的 React 展示组件，负责 UI 渲染、局部交互和组合已有状态/API 能力。

## 按职责查找

```text
components/
├── shell/               共享错误边界、内容槽和确认 Provider
├── panels/              可停靠面板及其子树：资源树、会话面板、底部面板、只读诊断面板
├── workspace/           工作区文件树、预览、Gateway 控制面与端口转发
├── agentSessions/       会话树、资源浏览与 Gateway 工作区导航展示
├── chat/                对话 transcript、turn 展示、滚动定位与待处理队列
├── composer/            消息输入、附件、工具选择和发送交互
├── overlays/            锚定浮层、菜单和确认/命名对话框
├── feedback/            操作、列表和错误反馈
├── cards/               附件图标等嵌入式展示
├── contextInspection/   冻结请求的 selection 与 history 只读检查
├── eventQueue/          诊断事件历史的分页与滚动窗口
├── settings/            原来源 JSONC 模型上的 Provider／Agent 表单
└── queueDispatchPolicyPresentation.ts 消息投递策略的纯展示文案
```

先按聊天、输入、资源或工作区内容进入对应功能子树；原版工作台外壳位于 `src/clients/workbench/`。`agentSessions/` 提供会话树和 Gateway 工作区导航展示，所需数据由工作台导航控制器通过 props 传入。`workspace/gateway/` 放 原生设置内的 Gateway 管理内容。浮层放在 `overlays/`，不可停靠的嵌入卡片放在 `cards/`；诊断专用视图按功能放入 `contextInspection/` 或 `eventQueue/`；源码调试由原生 Workbench 的 `src/clients/workbench/src/debug/` 承担。各目录的 `AGENTS.md` 负责更细的文件树与边界。

# 可修改内容

- 新增或调整页面组件、局部 UI 组件和组件私有交互逻辑。
- 将组件中过大的展示片段拆成同目录下的小组件。
- 引入来自 `state`、`utils`、`hooks` 和 `types` 的既有能力。

# 不可修改内容

- 不在本目录实现后端 API 协议、业务状态权威逻辑或持久化规则。
- 不在组件中硬编码环境变量、服务地址或后端配置。
- 不在组件中放置可复用的复杂数据转换逻辑；应下沉到 `state` 或 `utils`。

# 规范

- 组件应优先保持单一职责，避免一个文件同时承担数据聚合、请求协议和大量 UI 分支。
- 产品控件、Tooltip、ARIA 和状态提示消费共享 i18n 资源；用户及外部内容保持原文。
- 修改本目录后需要运行前端静态检查和 `bun run build`。
