# 目录用途

`src/clients/web/src/utils/media/` 存放浏览器前端的媒体附件纯工具。上传和粘贴使用文件分类和元数据，消息展示使用现有 `AttachmentRef` 和媒体类型。

## 职责树

```text
media/
├── mediaAttachments.ts          上传或粘贴的 File → 文件名、类型和媒体分类
├── mediaAttachments.test.ts     文件类型和剪贴板输入合同
├── messageMedia.ts              后端 AttachmentRef → 消息展示用 MessageMediaItem
└── messageMedia.test.ts         媒体分类与重复附件标识合同
```

本地 `File` 处理走 `mediaAttachments`，消息资源展示走 `messageMedia`。Composer 的卡片身份、回填及发送投影归 `state/composerDrafts/attachments.ts`。

与相邻文件的边界：

- `utils/fileTransferHost.ts`：工作区文件下载执行器（`FileTransferHost.downloadWorkspaceFile` 以 anchor 触发浏览器原生导航），服务于 `api/workspaceFilesystem.ts` 的下载链路，不含任何媒体类型判定，**不属于本包**。
- `utils/selection/`：浏览器元素选择与工作区目录选择工具，与媒体附件无关。
- `utils/markdown/workspaceMarkdown.ts`：工作区 Markdown 链接与图片目标解析，与媒体附件无关。
- `types/`：后端协议类型（如 `AttachmentRef`）的权威来源，本包只消费不定义。

# 可修改内容

- 附件媒体类型判定（图片/视频/文件）与视频扩展名/内容类型白名单。
- `File` 的媒体元数据、兜底文件名和剪贴板文件提取。
- 后端 `AttachmentRef` 到 `MessageMediaItem` 的映射与媒体类型归一。
- 本包内部的模块拆分与符号导出调整。

# 不可修改内容

- 不放 React 组件，不发起 HTTP 请求，不读写业务状态。
- 不实现工作区文件下载/传输（那属于 `utils/fileTransferHost.ts` 与 api 下载链路）。
- 不定义后端协议类型的权威来源；协议类型只能来自 `src/clients/web/src/types/`。
- 不在工具函数中静默吞掉错误；遇到不合法输入（如非法 data URL）时应暴露明确错误。

# 规范

- 工具函数保持输入输出明确，避免依赖全局可变状态；仅在职责确需时使用浏览器对象（`FileReader`、`crypto`、`DataTransfer`）。
- 媒体类型判定与兜底策略属于用户可见契约，新增或修改判定分支必须同步对应测试。
- 导入上级共享模块使用显式相对路径（如 `../../types/backend`），禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行前端静态检查和 `bun run build`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
