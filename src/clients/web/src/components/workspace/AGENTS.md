# 目录用途

`components/workspace/` 存放 Web 工作区工作台的组件：Thread 编辑器右侧资源标签、共享文件树、内容与运行时预览、Gateway 控制面板。该目录既包含组合外壳，也包含按功能拆分的子目录。

## 代码树

```text
SessionResourceTabs                         会话资源标签导航
SessionResourcePanel                        Thread 编辑器右侧资源视图组合
    ├── fileTree/                            工作区文件树、目录缓存、操作入口
    └── 外部注入的资源、Thread 索引、任务、调试、附件视图

WorkspaceFilePreviewArea                    会话文件预览、编辑
├── preview/                                 Markdown、图片、附件、Mermaid 渲染器
└── NodeDebugBreakpointGutter                预览中的 Node 调试断点操作
WorkspaceRuntimePreviewArea                 终端与浏览器运行时预览
WorkspaceFileReferenceContext               文件资源引用上下文

gateway/                                    原生设置内的连接、设备、运行、诊断与背景资源
portLiteral.ts                              共用端口字面量校验；端口网格归 workbench/src/ports/
persistentTasks/                            会话与工作区共用的持久任务管理、表单及运行记录
WorkspaceAddDialog.tsx                      添加对话框轻量入口与延迟加载
└── workspaceAddDialog/                     设备选项与添加流程
GatewayDirectoryPicker.tsx                 添加工作区的 Gateway 主机目录浏览
WorkspaceRenameDialog                       工作区重命名对话框
workspaceOptions.ts                         工作区选项和选中标题的同名区分
SessionCopyDialog                           跨工作区批量复制会话
```

子目录分别用自己的 `AGENTS.md` 说明细节；维护时先按上面的职责树定位 owner，再遵守对应子目录规范。`gateway/` 展示 Gateway 控制面数据，不因此变成工作区业务状态的 owner。

# 可修改内容

- 顶层辅助标签、编辑器标题和工作区组合视图。
- 顶层文件资源引用和预览接线，以及工作区管理对话框。

# 不可修改内容

- 不放入会话消息流、Agent State、请求日志等无关组件。
- 不在组件里实现后端业务规则、Gateway 路由或工作区文件系统规则。
- 不在顶层重复实现子目录已有的文件树、预览、Gateway 职责。

# 规范

- 组合组件通过 props 接收权威状态与动作；请求和业务状态仍由对应 API、hook 或 state owner 管理。
- 错误必须清楚呈现，提示不得导致周边面板大面积移动。
- 子目录的专用约束以其 `AGENTS.md` 为准；协议与业务规则不在展示组件内复制。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

HTML 网页与源码选择由 WorkspaceFilePreviewArea 负责，网页交给宿主受管浏览器，禁止在工作台同源执行文件正文。浏览器截图和录制 URI 由 WorkspaceFileReferenceContext 按原工作区打开，按需读取并在关闭时释放 Blob；仅提供预览、复制 URI、下载，不走普通文件解析、树定位或路径推断。
