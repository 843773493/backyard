# 目录用途

原生 Thread 编辑器、Composer 和右侧会话资源的 Workbench 接线。

## 可修改内容

ThreadInput、序列化、Pane、会话资源、消息命令和阅读位置，以及共享 Web 会话组件的宿主样式。

## 不可修改内容

不得复制会话产品、管理工作区连接或自建历史存储。

## 规范

Workspace、Session、Thread 和发起编辑器组使用稳定身份。会话规则及 API owner 由后端和共享 Web 产品持有。

引用与选定正文粘贴由 `composerActions` 的独立原 Action／Command 处理；来源在发起时捕获，接收者使用发起 Thread 或明确选择的可见 Thread。通过原 `ThreadPane.threadTarget` 捕获原 Composer writer，关闭、切换与身份失效明确拒绝，不维护最近 Thread 注册表、不另写草稿存储，也不伪装上传附件或启动执行。

Thread 发起的文件引用通过原 Quick Access 的只选择／多选模式取得未打开文件；先捕获草稿与工作区，再选择来源。勾选后取消不解析引用、不写草稿；接受后由唯一 URI owner 逐项解析，全部成功才一次追加原草稿。选择过程不打开编辑器、不读正文，不给混合打开列表增加附加修饰键。

Thread 的来源资源引用使用独立命令，先沿原控制面范围选择，再复用 `resource ` 的只选择／多选；原版返回按钮回到已选范围，Esc 直接取消。AGENTS、Skill、配置与附件仍由各原 owner 公布引用。原文件选择入口与来源选择共用逐项规范化和一次草稿追加，身份或接收者失效不继续下一项；范围与来源选择取消均不写入，也不把当前内容冒充固定版本。

Thread 的不可恢复记录同样使用原错误占位页，通过所属组的关闭动作移除该条展示记录；不调用业务删除或清空历史、草稿，缺少精确身份时不解析当前目标。

Thread 恢复和最近历史打开只共享在途路由解析。本次解析订阅凭据与 Gateway 身份变化，失效后取消且不写入迟到路由。冷启动的首次身份发布不视为切换，已绑定身份离开后切回仍失效。ThreadSerializer 在 v2 展示记录的可选 connection 中保存显式选择的入口、连接 ID 和登记标识。重开先核对原登记，失效时等待用户重新选择。稳定目标、URI 和历史缓存键不含连接信息。

Thread 通过原 `IEditorPaneWithSelection` 发布消息、请求记录、Trace 与阅读锚点；前进／后退交原 HistoryService，组内恢复使用原 viewState。普通滚动替换当前位置，明确跳转增加记录；大纲预览及布局保持不产生跳转记录，不另建历史栈或持久位置库。

ThreadPane 继承原 `AbstractEditorWithViewState`，在释放 React 前由原 memento 保存快照，按组和稳定 Thread URI 恢复；明确 options 优先于保存位置，遵守原 restoreViewState／sharedViewState 设置。定位不写入 ThreadInput serializer 或另建缓存，关闭重开及窗口保存沿同一原生机制。

原 memento 恢复 viewport 时仅还原阅读位置，不切换聊天／日志展示，也不产生主动定位提示；明确接受阅读位置仍进入聊天并发布导航。控制器尚未就绪时沿同一个待执行导航保留这一区别。

宿主只传阅读恢复、临时预览或明确定位的意图，不重解 Transcript 节点。保存窗口或分屏取原 viewport controller 的阅读记录；预览期间取预览前位置，折叠替代和恢复失败不应把原记录写成当前 DOM 位置。

Thread 当前定位由 ThreadEditorSurface 的单个互斥引用持有，Pane 只在原 selection／viewState 合同取快照；消息、请求和 Trace 的关闭都交同一宿主入口，将精确引用替换为当前可见阅读位置，不能在分屏复制时重新打开它。消息及阅读位置接受回到聊天视图，预览取消恢复原展示；viewState 恢复发布 PROGRAMMATIC，明确接受发布 NAVIGATION。

大纲加载临时卸下阅读控制器时，取消仍立即恢复展示，阅读位置沿同一待执行导航在控制器就绪后恢复；后续明确接受替换该待执行导航。阅读控制器的 navigate 只负责位置，展示切换由宿主显式发起，不能在迟到恢复时重新打开已取消的预览。

配色只继承原 Workbench 主题服务的 CSS 变量，聊天专属颜色注册为原主题色，不应用 Gateway 的颜色 token 或明暗模式。宿主背景复用共享图片预载链路，失败通过原版通知显示警告并清除图片；背景切换和宿主释放取消旧加载的发布权，过期回执不得覆写新背景或发布通知。取消发布不等于取消图片网络请求。

资源页复用会话资源 loader 的可见性轮询；隐藏、切换标签或释放 owner 时停止调度。没有运行时预览时必须传空槽，不能传入内部返回 null 的 React 元素而启用预览列。Gateway 生命周期操作复用既有完整组确认，控制中心不得遮挡业务确认浮层。

右侧 Session 资源的保留、关联、解除关联，以及终端／Browser 停止同样交资源 Command，只传明确 owner、资源 ID、选中 revision 和精确 Thread；读取完整资源后核关联，版本或凭据改变则拒绝写入，最终沿原 loader 强制重读。Browser wake 和后台任务控制保留各自 Session 业务合同。

调试 Thread 导航通过原版 editor options 传递展开资源并选择调试的意图；新建与复用编辑器均应用该意图，保留其余展示态。

Thread 宿主发起的文件引用、调试文件和新会话打开，传所属 groupId 为原生 sourceGroup；异步结果不改投后来激活的组，选组及锁定仍交原 finder。当前 Thread 内部切换保留明确目标组。

消息及子 Thread 资源的上下文分支与导航菜单、Quick Access 共用 `backyard.session.fork`，显式传递精确 Thread、消息和展示快照；原导航的 `useSessionForkDialog` 与生命周期 writer 唯一持有对话框和提交，Thread 不再重复挂载分支对话框。提交成功后按后端目标身份打开固定 Thread 标签。来源报告留在发起 Thread 的资源内，使用精确来源 Session、Thread、Execution，不以打开另一会话代替读取来源报告。

Thread 的浏览器视图、历史缓存及设置同步错误显式交给原版通知服务，并携带 Session／Thread 身份；Composer 状态和队列的诊断经原 ILogService 写入现有“窗口”输出通道，保留 Workspace／Session／Thread 身份，不新建日志注册表。错误只标记原控件，不增加状态栏卡片、入口、提示行或自动展开；不重新展示已移除的事件流重连状态提示。

会话内 Browser 使用共享 attach 控件和既有会话侧区分隔线；选择 Browser 后画面取代资源列表，独立 Browser Editor 始终是可选宿主。元素拾取不写 Composer 草稿，复制由用户显式发起。

Composer 只在原草稿恢复后向所属 ThreadEditorSurface 发布临时写入句柄；资源动作固定该实例，不通过 DOM、全局最近 Thread 或第二份持久存储附加。React 作用域变化或卸载使旧句柄失效，正文粘贴保留动作发起时的实际选择。

有可信会话身份时，订阅断开或历史校准只阻止后端动作，不卸载 Composer 或隐藏草稿。只有实时 Thread 选择确认的归档状态才展示归档锁；重连后重新确认再开放提交，不重放草稿。未取得可信身份的冷打开继续使用原只读缓存或错误入口。
共享会话运行时负责派生 Thread 动作是否可用，React 与原生命令不再用连接、归档字段或历史缓存自行组合。Composer 只解释当前入口不可用的原因，不把实时传输的每次重连当作会话通知。同一动作复用原执行入口；原生菜单和快捷键仅按需投影同一结果到所属作用域的 Context Key，不能用显示为已启用代替执行检查。

资源页打开 Thread、调试及消息引用文件的异步拒绝交给同一 Thread 的错误出口。文件预览与调试操作已有的局部错误继续由原组件呈现，普通进度不升级为错误。

左侧会话树只展示 catalog 的 Session 与文件夹，不混入 Thread。会话状态栏和右栏「团队」标签从团队模块读取摘要和详情；Thread 标签独立读取主／子线程索引和报告。两者只共享会话控制库变更通知，隐藏所属编辑器后释放订阅。主／子 Thread 的打开与调试固定发起编辑器组；Tab 顶部的原生 Quick Pick 继续作为快捷选择入口。运行与连接只展示当前 Thread 的运行资源。

附件选择同样保存在原 ThreadInput 展示态，只持久化引用与展示元数据，分屏独立复制；消息按钮和 Quick Access 共用原附件预览，不持久化内联正文或新建读取链。

后端确认 Session 已消失时，先将所属 ThreadInput 排除出原版序列化并等待同一布局存储提交，再关闭全部所属编辑器；不另存删除 tombstone，不依赖文档卸载时的异步写入保证恢复正确。

文件树宽度由 ThreadInput 随编辑器布局保存，资源区比例与目录像素宽度分别处理。两个分隔共用 ThreadSash，默认宽度、窄屏返树由 chatView.css 决定。网页预览在 ResourceView 持有本次临时 Browser，卸载后也要释放迟到的创建结果，不能停止用户的独立浏览器。
