## Why

归档视图依赖当前会话选择来确定连接，插件代理和配置应用也直接识别具体业务。更换一个插件、增加一种可继承资源或改变历史正文表示时，调用方会随原业务模块一起改。

## What Changes

- 归档视图保存自己的工作区和连接选择。浏览、续页、打开、恢复和删除沿各自发起时捕获的目标执行。
- 原终端与浏览器接线提供服务入口的授权和流式属性，Gateway 复用精确实例代理。通道 owner 持有账号、provider 登记和接管对账，进程 owner 持有实例生命周期。
- 浏览器入口声明 HTML 文件预览所需的联邦读授权，目标 Workspace 执行文件归属及访问校验，移除通用代理对浏览器业务正文的解析。
- Workspace 配置 owner 保留监听、应用权和发布。插件和 MCP owner 通过现有候选准备边界确定实际运行影响及结算结果。
- 插件候选准备使用 Workspace 配置 owner 确认的本次应用权。安装 owner 核对卸载与清理时只读取目标包版本的引用结果。
- 升级与维护面板保留原 owner 的单元身份、状态和可执行动作。Gateway 分别返回状态汇总、来源读取失败和维护动作回执。
- 受控重启由 Workspace 配置 owner 判断候选及重试资格，Gateway 使用原进程编排完成排空与换代，复用新进程已核验的配置证明提交候选。Gateway 的插件交接消费进程 owner 的启动、刷新与停止结果。
- DAP 转发保留连接与授权检查，调试运行归属由 Workspace 确认。上下文搜索与联邦授权使用同一资源身份规则。Gateway 资源目录只展示权威会话名称，缺失时沿用可空字段。
- 发行包默认 Skill 组和会话历史加载策略归 Workspace 后端。默认值来自 Workspace 配置，历史 API 按实际会话所属工作区读取有效策略。
- 浏览器 owner 负责已发布截图及录制的定位、列举及删除，共用文件交付能力。客户端使用有效资源 URI，迁齐内部下载入口后退休 `browser-capture:` 路径约定。
- Fork 保有原发布及跨域编排，资源 owner 验证和交付显式继承结果。任务运行详情按原投递身份读取实际消费和执行结果。
- 把 Gateway 目录镜像的选择、游标错误和最低版本确认收回现有目录读取入口。单份镜像加载失败只影响所属镜像，Gateway 仍可启动并服务其他工作区，受影响的读取沿原权威路径处理。
- 联邦按会话 ID 发现目标时，Gateway 先限定工作区范围，再消费所属 Backend 的精确定位结果。Gateway 归属的原生目录由同一个路由入口选择实际执行的同机文件服务。

## Capabilities

### New Capabilities

### Modified Capabilities

- `scalable-session-navigation` 明确归档视图的连接归属、Gateway 目录镜像的版本确认与加载故障边界、联邦按 ID 定位会话的权威查询，以及会话投影的来源身份和名称。
- `multi-target-extension-hosts` 明确终端／浏览器业务入口的授权、HTML 预览的文件读权限、通道账号的接管边界、DAP 运行归属、受管插件交接回执及卸载与清理的引用查询范围。
- `configuration-evolution` 明确 Workspace 候选涉及插件／MCP 时的原 owner 准备与回执、受控重启的候选结算，以及发行包默认 Skill 组的配置归属。
- `upgrade-maintenance` 明确单元状态来源、状态读取失败和动作准入及回执。
- `session-turn-history` 与 `checkpoint-history-loading` 将默认历史窗口和内容投影交由目标 Workspace。
- `resource-file-operations` 明确浏览器产物的统一寻址、权限及字节交付，以及 Gateway 归属原生目录的同机执行路由。
- `checkpoint-context-branching` 明确 Fork 资源继承及跨阶段结果归属。
- `persistent-task-management` 明确运行详情复用原投递和执行事实的只读投影。

## Impact

涉及 Workbench 归档视图、Gateway 代理和目录镜像、插件进程与通道、Workspace 配置发布、浏览器产物、Fork 和持久任务详情。优先做归档连接，再分别核验插件代理、通道及其他切片。现有发布身份、业务权限、持久数据、进程所有权及共享实时传输继续沿原合同。

与 `archive-sessions-and-threads` 的归档事务、`decouple-thread-runtime-owners` 的执行和资源激活、`converge-config-apply-settlement` 的通用应用权、`converge-plugin-source-layout` 的源码组织，以及 `optimize-prefix-fork-io` 的历史捕获分别衔接。对应变更继续维护其各自的任务和验收。

工作区间的会话复制归属由 `relocate-default-workspace` 的 `workspace-data-migration` 合同定义。

受管工作区业务目录检查、通道绑定目标校验和文件传输入口规则分别由 `share-local-workspace-backend`、`add-gateway-channel-plugins` 和 `unify-file-transfers` 定义并验收。

后续审查发现的联邦错误透传归 [跨端资源与诊断](../decouple-resource-access-and-diagnostics/tasks.md#17-联邦业务错误透传)，搜索恢复资格归 [Quick Access 搜索](../converge-quick-access-search/tasks.md#3-定向验收)，入站接收结果归 [Gateway 通道](../add-gateway-channel-plugins/tasks.md#10-入站接收结果)，工作区列表配置补读和探测触发的路由退役归 [共享本机 Backend](../share-local-workspace-backend/tasks.md#4-登记读取健康观察与进程故障)。

联邦通信等待的路由期限及授权边界归 [跨端资源与诊断](../decouple-resource-access-and-diagnostics/tasks.md#18-联邦通信等待期限)。
