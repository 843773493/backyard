# 目录用途

Web 与 Electron 共用的唯一完整 Code OSS 工作台入口。复用同级 web 的 React 会话产品，不维护第二套外层工作台。

# 可修改内容

本目录的启动、构建、宿主和业务贡献。upstream 是固定提交的官方 Git 子模块；项目定制放在宿主及贡献中，保持上游可核验。

# 不可修改内容

不得导入旧 web 的 App 或外层工作台布局；允许复用会话 React 组件、业务 hook 与组件样式，样式必须限制在 React 宿主中；不得依赖 reference_repo；不得伪造 Gateway/后端业务状态；不得运行 upstream 的测试。

# 规范

保留完整原版 Workbench 的服务和行为，不以 Grid 仿制替代。bun 管理独立依赖；生成文件写 dist 并忽略；测试及临时工作区遵守根 AGENTS。原版子模块沿用其目录和上游指引，项目新增源码目录须有四段式 AGENTS。

`server.mjs` 是 Electron 与独立静态服务的同一 HTTP／SSE／WebSocket 代理；响应关闭时释放对应 HTTP 上游请求，不等待已经结束的请求体再次触发 aborted，也不能关闭其它 owner 的连接。传输边界验证归 `tests/integration/clients/web/workbench_server.test.mjs`，不替代真实 Gateway 或原生宿主验收。

`dependencies.mjs` 按上游根与 remote 的 pnpm 多文档锁及实际 importer 解析依赖。升级时从 Workbench 目录运行 `bun scripts/dependencies.mjs` 和 `bun install`，复核独立锁、翻译来源、子模块 gitlink 和实际检出。禁止在 upstream 内安装依赖或手改制品回执。Webview 使用同一固定提交对应的隔离宿主资源。

`sourceTransform.mjs` 同时服务正式构建、Vite 和真实转换源码类型检查。日志及设置共用的 IndexedDB 连接随浏览器文档释放，不能在同步 shutdown 开始时主动关闭并中止仍在提交的日志；不得屏蔽存储错误或替换持久日志。正式元数据页面回归同时验证真实刷新恢复与受控生命周期后的日志提交。

根目录保留构建、启动、静态服务和转换总入口。领域转换与定向测试分布在 `extensions/`、`mcp/`、`panels/`、`plugins/`、`search/`、`settings/`、`shell/` 和 `workspace/`。领域转换声明覆盖的上游路径，由 `sourceTransform.mjs` 汇入构建、Vite 和类型检查共用的清单。

`buildEnvironment.mjs` 为正式构建和局部源码测试提供 Workbench 声明的 esbuild 及统一产品元数据。产品版本取明确的 checkout；打包使用发布入口已核验的同一 checkout 的 Git 身份，独立构建才直接读取 Git。

原 Layout 隐藏底部面板前先记录焦点是否属于该面板；仅此时交回编辑器，自动恢复不得抢走 Quick Input 等外部控件焦点。工作区面板的标签／尺寸恢复仍沿原 owner 和原生面板服务，不能另存选中状态或靠隐藏后重新 focus 补偿。

`dev.mjs` 为统一开发栈提供 JSON `/health`；`--outdir` 沿用构建入口的静态资源输出语义，`--cache` 只指定 Vite 派生缓存目录。正常开发默认使用本目录 dist 和 Vite 默认缓存，正式测试必须显式传入自己 runtime 下的输出／缓存目录；两者都不能改变业务工作区或用户配置。

`devConfig.mjs` 使用 Vite 原生源码服务。`devDependencies.mjs` 从 Workbench 业务入口收集直接引用的上游模块，以单次 esbuild 多入口 split build 共享上游模块身份；业务源码继续由 Vite／React SWC 按需转换和热更新，上游反向引用业务模块时保留真实 `/src` 或 `/@fs` URL。esbuild 与 Vite 复用 `sourceTransform`，保留参数装饰器及类字段赋值语义。依赖预构建关闭自动发现，显式预构建业务源码使用的 React 与直接或间接依赖 CommonJS 的包；大型纯 ESM 依赖由 Vite 按需服务。开发输出位于显式 `--outdir` 下的 `out/dev-upstream/`，启动或配置重载时重建，普通模块热更新不触发重建。

开发服务的 health 等待源码入口预热及依赖预构建完成后才返回 200／ok，错误保留原原因；源码和转换脚本仍由 Vite 监视、热更新或配置重载，不用发布 bundle 回退代替开发入口。

业务文件的原图片编辑器沿同一源码转换消费删除事件；重新读取失败时按当前加载代际撤下旧图、释放 object URL 并显示原错误。恢复后的真实 watcher 仍沿原编辑器重读，不新增图片 Pane 或字节缓存，也不改其它原生文件的行为。

原 FileEditorInput 的并发 resolve 共用同一在途模型引用获取，失败后允许明确重试，取得的引用仍由原 input 关闭／迟到关闭分支释放；不另建模型或引用账本。

原 TextEditorService 的输入创建点统一归一项目只读引用；旧更改 FileEditorInput、历史和新打开都收敛为相同资源身份及原只读输入。转换仍走同一精确锚点管线并纳入实际转换源码类型检查，不在各消费者保留旧投影解析。

原 HistoryService 对已有稳定输入和 resolver 的 Thread／文件／来源／更改保存原 untyped resource input；只读 TextResourceEditorInput 只投影引用与标签，不保存模型正文。关闭、去重、移除与恢复继续用原历史存储和 URI identity，不为无文件系统 Provider 的业务资源伪造 Provider 或另建历史库；其它 scheme 保持原行为。

业务文件 `backyard-file` 沿原 WorkingCopyHistoryTracker、创建历史命令和 Timeline 保存与读取本地历史，保留 Gateway／Workspace 资源身份及原大小、启用和排除规则；不得投影为容器目录或另建文件快照库。

ConfigurationCache 继续使用原 type／key、cacheHome 与单条目队列；目录准备和正文写入必须一起排队，防止迟到保存越过后发更新或删除。目录或写入失败保留原原因，不以返回成功掩盖；本地 workbench 设置仍不重复缓存，非本地配置由原消费者更新。FolderConfiguration 的默认值／scope／信任重解析只使用已加载正文，不重新读盘刷新原文缓存；首次 provider 就绪与真实文件变化仍由原 onDidFolderConfigurationChange 更新缓存。

扩展只复制一次上游源码到 staging，过滤相对路径中的测试及依赖目录。编译后移除 staging 内的构建依赖，再把扩展目录移入制品。源码祖先目录名不得影响结果。`extensions.test.mjs` 用真实文件复制验证祖先目录、内部测试／依赖排除及上游原件不变；不代替完整扩展编译与 Workbench 页面验收。

Webview 允许根中的 HTTP 扩展资源沿原 `asWebviewUri`／隔离 Worker／FileService 加载；根外 URL 保留原直接加载规则。Markdown 在首次生成贡献资源地址前更新同一允许根，HTTP Provider 的占位 stat 不充当缓存 validator；业务文件保留原 ETag／NotModified。字体 MIME 在原映射补齐，不复制 Worker、放宽 CSP 或建立第二份字节缓存。构建与 Vite 共用转换清单；类型检查按原 Workbench 与各扩展的宿主声明和精确依赖别名分别检查全部转换源码。

原 OutlineModelService 的旧版本最后消费者取消只释放自己的缓存条目，不能按模型 ID 删除后来建立的新版本；沿原 LRU／模型版本与引用生命周期，不新建分析缓存。

`fileDialogTransform.mjs` 只沿原 FileService／SimpleFileDialog 传递工作区目录错误；真实 stat 缺失仍用原 FILE_NOT_FOUND 候选合同，readdir 拒绝保留原原因，不添加探针、目录缓存或另一套选择器。所有原更新入口回到同一对话框终结器；取消只释放当前更新，失败先终结再清 busy，避免排队接受消费旧项。确认 prompt 由原对话框释放，关闭后迟到验证不能复活控件或开始创建目录；非工作区 scheme 和保存新文件候选保持原合同。

`pluginCommandTransform.mjs` 将自有命令接入原 CommandService、菜单动作和 Quick Access 的冻结参数，并为原 KeybindingsRegistry 提供可释放的单条登记及 resolver 失效通知；保留键盘布局和用户覆盖。不得按目标调用全量 `setExtensionKeybindings` 或复制原解析器，不修改固定上游。新增接缝纳入实际转换源码类型检查。

`harnessWelcomeTransform.mjs` 将 Getting Started 首页交给 `src/shell/welcomePage.ts`，保留原编辑器、启动设置和指南详情。只改构建／开发时转换结果，独立测试调用完整 sourceTransform 并确认固定上游文件未被修改。


原用户 Node／Web Extension Host、VSIX／Gallery 安装与专用构建脚本已退役。浏览器 scanner 只保留产品内置贡献和派生缓存，原 Worker 与 Registry 继续运行；自有包管理沿原配置及 Gateway 插件 owner。

产品内置 Worker 使用随产品交付的可信同源 iframe，其无效的同源 sandbox 不作为插件隔离边界；自有用户插件仍由 Gateway 独立进程托管。窗口容器 `workbench` 不参与内置扩展的 workspaceContains 激活，业务搜索沿 `backyard-file` 的真实工作区。浏览器文档退出通过原宿主集合同步释放内置 Worker，不登记 Web 不支持的异步 shutdown join；原 Copilot 云端自动连接与使用统计贡献不启动。

没有原版 Chat／编辑会话时不创建空的异步保存任务；真实会话继续沿原存储保存。语言检测库的 CPU 分块在构建时静态合并，保留实际模型推断，不在浏览器模拟 Node require 或关闭检测。设置布局先消费细分类再消费类别父项，诊断排除主动隐藏和有意多组展示的设置，真正遗漏的类别仍报告警告。

`build.mjs` 不导出无消费者的 esbuild metafile；`immutable-assets.json` 只列实际存在内容地址名称的 chunks、media 与本地化资源。固定名 manifest 保持 revalidation 缓存，不假装 immutable。

内容地址文本资源的 gzip 表示在构建时生成，并与原件一起登记在同一 immutable 清单。Gateway 与本地静态宿主按 Accept-Encoding 选择已有表示，保留原 MIME、独立 ETag、HEAD／304 和 Vary；普通请求不压缩正文，也不建立第二份缓存清单。

`searchModelTransform.mjs` 接线原 FileMatch 与全部派生类的 worker 依赖；首次结果直接消费已有匹配，自动更新及替换后的单行重算沿同一快照 worker。变更／重新绑定／释放取消旧计算，模型关闭仍能完成最后一份快照；替换后的单行计算取消此前排队的全模型刷新，避免自己的结果刷新被抢先取消。

`editorGroupTransform.mjs` 为原 IEditorOptions 增加可选 sourceGroup 和单次 sideBySideDirection，交原 finder 确定普通／侧开起点及方向；不复制锁定、复用和焦点算法。业务入口不自行查找相邻组。缺失发起组明确拒绝；未传选项的原生调用保持原行为。构建、Vite 和转换源码类型检查共用同一接缝。

产品品牌在构建与 Vite 的资源解析阶段统一替换：标题栏／欢迎页的 code-icon 和四种主题的空编辑器 letterpress 均使用发行类别选中的 `icon.png`；不修改固定 upstream 的 SVG 或 CSS 原件。

升级 Code OSS、修改构建转换或原生主题接线时，以当前制品运行 `bun run test:matrix -- --suite=integration-web-workbench-appearance`、`integration-electron-packaged-workbench` 和 `unit-shared-ui-action-button`。检查 [公共回归](../../../../tests/support/workbench/scenarios/pane_appearance.mjs) 的页签、标题动作、内容和浮层实图及对比度记录。若上游已等效绘制，删掉对应私有覆盖后复验。复用已有入口的普通业务跑受影响场景即可。
