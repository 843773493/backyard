# 目录用途

`app/gateway/channels/` 是 Gateway 外部聊天通道的唯一领域 owner，负责插件运行注册、账号投影、
有限注册 flow、聊天发现、会话绑定、近期交接／投递事实及 Thread 模型工具发送。

# 可修改内容

- 可以维护通道控制面的 KV 状态、插件 listener 调用、Workspace 精确消息交接和公开快照。
- 可以复用原 Gateway 配置、私有输入、registry 路由、realtime 与插件生命周期 owner。
- 可以维护本目录四段式 `AGENTS.md` 和对应 Gateway 聚焦测试。

# 不可修改内容

- 不得直接读写 Workspace `.boxteam/`，不得建立第二执行队列、消息正文库、账号配置副本或秘密库。
- 不得新增通道宿主、端口、数据库表、索引、常驻轮询、离线 inbox/outbox 或未知发送重放。
- 平台差异由已注册 provider handler 负责。配置 owner 只按精确贡献身份识别卸载后仍可查看和清理的历史账号。

# 规范

- 账号唯一事实来自原插件参数；绑定和近期小型事实只使用 `gateway_config` KV 的单事务 owner。
- 稳定 provider/chat/account/binding key 排除 package version，实际调用必须重新解析当前实例版本。
- 手工凭据来自 provider 声明。注册流程和多段发送使用起始时的实例及登记，后续动作发生前复核原目标。
- 先撤新输入和发送准入，再沿原插件／Workspace owner 结清资源；失败必须明确暴露。
- 绑定写入执行 revision CAS；普通暖读不得联网、扫历史、重验整包或重算正文 hash。


- 通道不观察 Turn 终态或读取 canonical 自动回送；来源保护由原执行 owner 收尾释放。发送通过唯一产品工具准入，target 必须是当前 Thread 的有效绑定。
