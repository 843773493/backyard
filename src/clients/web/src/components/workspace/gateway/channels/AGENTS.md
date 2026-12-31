# 目录用途

所选 Gateway 的统一插件通道管理、账号授权和会话树绑定交互。

# 可修改内容

接入、账号、聊天与投递的展示；注册对话框；原快照订阅及相关测试。

# 不可修改内容

不定义协议权威、不保存秘密或业务状态，不增加独立观察连接、轮询或平台分支。

# 规范

监看从 ChannelMonitorPanel 进入，定位账号交原设置命令。设置从 ChannelSettingsPage 进入，必须提供 channelPlugins 和 onInstallPlugins。两页共享 ChannelPage 的工具栏、账号操作和快照生命周期。只在设置订阅插件库存，按 Gateway 和连接身份重挂，不从可选动作推断页面类型。

复用 Gateway 正式 API 与统一 realtime。成功采用完整快照，失败补读不重投；绑定修订冻结于用户选择，冲突保留输入。通用对话框使用 overlays，完整身份放详情。变更后完成真实类型检查与 Web 构建。
