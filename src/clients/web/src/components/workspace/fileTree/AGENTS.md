# 目录用途

`components/workspace/fileTree/` 存放工作区文件树族的实现：主组件 WorkspaceFileTree、右键菜单渲染 WorkspaceFileTreeContextMenu、右键菜单动作 hook useWorkspaceFileTreeContextMenu、目录缓存与懒加载 hook useWorkspaceFileTreeDirectories、路径语义纯逻辑 workspaceFileTreePaths、目录缓存纯逻辑 workspaceFileTreeCache、虚拟滚动行构建纯逻辑 workspaceFileTreeRows，以及对应测试。

职责依赖树（当前文件仍平铺在同一目录；缩进表示调用/依赖关系）：

```text
WorkspaceFileTreeWithFavorites.tsx   # 按宿主选择工作区或会话收藏
└── WorkspaceFileTree.tsx     # 工作区文件入口也直接复用
├── useWorkspaceFileTreeDirectories.ts
│   └── workspaceFileTreeCache.ts
├── workspaceFileTreeRows.ts
├── workspaceFileTreePaths.ts
└── WorkspaceFileTreeContextMenu.tsx
    └── useWorkspaceFileTreeContextMenu.ts
        └── useWorkspaceFileOperations.ts

*.test.ts(x)
└── workspaceFileTreeTestFixtures.ts
```

测试 fixture 只集中构造通用文件/目录节点；每个测试继续负责自己的 Gateway 响应、请求时序和交互状态。

文件分工：

- `WorkspaceFileTree.tsx`：文件树组件外壳与交互编排（展开/选择状态、渲染行、恢复与文件变更消费）；只调用下面的 hook 与纯逻辑模块，不内联路径算法、目录缓存规则或菜单动作。
- `WorkspaceFileTreeContextMenu.tsx`：把右键目标及文件操作交给宿主菜单，新建、重命名和删除使用主题化操作对话框。
- `useWorkspaceFileTreeContextMenu.ts`：管理菜单目标、文件操作及失败反馈。剪贴板由同目录 fileClipboard.ts 读取，只有当前剪切标记和资源同时匹配才执行移动。集合写入口的持久请求与恢复委托给 `useWorkspaceFileOperations.ts`；收藏通过 `WorkspaceFileTreeWithFavorites.tsx` 绑定到具体工作区或会话。
- 例如紧凑文件夹由 `FileTreePreferences.tsx` 消费当前 Workbench Profile，两处树共享显示偏好，各自保留选区。菜单冻结原视图与资源，异步选择后调用目标的 `check`。撤销沿 `useTreeUndo` 分派到当前树的批次，行内输入由文本控件处理。
- `useFileBatch.tsx` 固定选中的有序来源，调用文件服务预检和原操作泵，按项核实回执，仅撤销具有目标版本凭证的已确认移动。
- `useWorkspaceFileOperations.ts`：新建、粘贴文本、复制、上传、移动和删除的持久 intent 提交与目录视图协调；使用 `state/workspaceFiles/` 的 intent store 和唯一 dispatcher，不另存目录业务权威或定义文件执行规则。
- `useWorkspaceFileTreeDirectories.ts`：目录缓存与懒加载的唯一所有者，负责请求去重、分页合并、失败登记和 LRU 保护。`reloadExpandedDirectories` 在普通变化时只刷新直接受影响的目录，事件丢失时才核对指定范围内的已缓存分支。刷新保留可见行，折叠目录按需重读。确认目录删除时由 `invalidateDirectoriesUnder` 移除子树并中止在途请求。展开态与活动文件夹经 ref 传入。
- `workspaceFileTreePaths.ts`：已解析文件 URI 的父子关系、根内判断和剪贴板输入处理；根 URI 由固定目标后端提供，原生路径交目标机器解析，不在浏览器拼接真实路径。
- `workspaceFileTreeCache.ts`：目录缓存条目结构与唯一构造入口（加载中/成功/失败/过期四种形态）、LRU 淘汰与按层恢复的并发控制。任何目录条目字面量都必须复用这里的工厂函数。
- `workspaceFileTreeRows.ts`：唯一搜索匹配器和扁平行构建；组件的虚拟行和递归 DOM 共用同一个目录递归命中缓存。
- `workspaceFileTreeTestFixtures.ts`：仅供本目录测试复用稳定的文件/目录节点字段，测试专属响应、状态和请求行为仍留在各自用例中。

本目录与相邻子包的边界：

- `components/workspace/`：工作区会话级组件的平铺实现，本目录是文件树单一逻辑链路的下沉实现。
- `components/panels/`：可停靠面板容器；本目录只提供文件树内容，面板组合由 `components/workspace/SessionResourcePanel` 承担。
- `components/overlays/`：通用浮层；本目录复用 WarmActionDialog。
- `state/display/`：展示态镜像；本目录不持有文件树业务权威状态，目录缓存只是渲染加速的派生数据。

# 可修改内容

- 文件树的选中、展开、拖放、剪贴板与虚拟滚动交互。
- 目录缓存与可见行构建的纯逻辑及其测试。

# 不可修改内容

- 不定义文件树协议类型权威（来自 `types/backend` 与 `api`）。
- 不在本目录实现后端文件操作规则、工作区路径安全校验或面板外壳布局。
- 不吞掉请求或交互错误；错误必须显式呈现。

# 规范

- 文件数据只以 `api` 返回和后端事件流为准，不在本目录伪造成功状态。
- 用户操作冻结目标、directory_key 与请求 ID；工作区切换、重连及响应丢失后沿原目标查询，owner 不匹配不能按 404 删除未确认 intent。发送、查询、依赖与终态等待统一由 `state/workspaceFiles/dispatcher.ts` 执行，hook 负责目录快照协调并仅清理明确终态；目录缓存及 SSE 消费后端目录版本与 cursor，只收敛受影响目录。
- 目录、操作源及持久引用使用后端返回的 URI；原生路径输入在写入 intent 之前通过同一目标文件 owner 解析。
- 导入共享模块使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行 `bun run --cwd src/clients/web build`。
