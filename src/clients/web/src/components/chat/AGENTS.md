# 目录用途

`components/chat/` 存放主对话视图的逐轮消息、transcript 展示和待处理消息界面。按状态作用范围分层：单个 turn 放在 `turn/`，待处理队列放在 `pending/`，跨 turn 的列表、定位和共享展示留在当前目录。

```text
chat/
├── pending/                 # Composer 队列与单轮待处理策略控件
├── turn/                    # 单轮消息组合、用户动作和 Assistant response
├── ChatHistory*             # 历史加载、空状态和投影提示
├── transcriptItems.ts       # 把会话投影整理成可虚拟化的 transcript 项
├── useTranscriptVirtualScroller.ts # 跨 turn 的窗口化渲染与滚动锚点
├── useTurnBodyWindow.ts      # 将实际挂载范围交给历史 owner，保留正文占位高度
├── useTranscriptNavigation.ts
├── InternalExecutionTranscriptItem.tsx
└── MarkdownContent.tsx、TranscriptViewContext.tsx、ToolRow.tsx 等共享展示组件
```

测试与被测组件同目录；跨多个展示组件的组合测试留在 `chat/` 根目录。

# 可修改内容

- `turn/` 中单轮用户气泡、Assistant 回复及局部交互。
- `pending/` 中待处理消息队列与投递策略展示。
- 当前目录中的 transcript、滚动定位、Thinking、Tool 和 Markdown 展示。

# 不可修改内容

- 不在本目录实现 SSE、HTTP 请求或后端业务规则。
- 不在组件中直接解析原始 trace 协议。

# 规范

- 组件保持单一职责，数据聚合使用 `state/` 已有纯函数。
- 单轮专属组件放入 `turn/`；跨轮列表和定位逻辑留在 `chat/` 根目录；待处理队列控件放入 `pending/`。
- 展示组件接收上层提供的数据与回调，不直接发起请求或维护业务状态。
- 产品文案使用 `shared/core/i18n` 的启动语言和稳定 key；消息正文、工具结果、用户名称和原始诊断保留原文，派生状态只在展示时翻译。
- 交互控件必须提供可访问名称和明确状态。
- 保留“模板示例；在整理 `AGENTS.md` 时请保留此行。”这一行。

模板示例；在整理 `AGENTS.md` 时请保留此行。

阅读位置仍经原 onViewStateChange 保存；同时传出 scroll／navigation／layout 来源，供宿主区分用户滚动、定位完成与布局保持，不新增位置持久化或原生 Workbench 依赖。预览继续不发布保存事件。

`transcriptItems.ts` 是阅读锚点的行归属和读取目标 owner。新增可独立保存的节点时，同时交代稳定来源和 slot、虚拟行、冷历史的有界读法、以及普通恢复允许的真实折叠祖先；只有临时展示的内容不独立保存。几何层只量挂载位置，导航消费同一投影决定等待、补读或明确不可用；不要在 DOM、组件或控制器再写一份可保存节点表。精确跳转不能以祖先、兄弟部位或加载占位算成功。日志、终端等继续走各自 owner，不用本目录的格式。
