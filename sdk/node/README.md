# Node 插件 SDK

插件通过 `@backyard/plugin-sdk` 的公开子模块接入受管运行时。通道运行管理使用 `@backyard/plugin-sdk/runtime`，通道接口和错误类型使用 `@backyard/plugin-sdk/channels`。

## Gateway 通道插件接入

默认发行的 QQ／飞书 ZIP 列在所选 Gateway 的插件页。先安装再启用，在「通道」添加账号并显式启动连接。其他平台通过同一插件安装入口提供 ZIP，页面从 `contributes.channels` 读取平台声明。查询目录不加载 SDK，卸载后不会自动重装。

一个插件可以提供多个平台 provider。新增平台实现同一组 handler，共用 Gateway 的账号管理、聊天发现、Thread 绑定和模型工具发送，无须增加平台专属页面或 Agent 执行分支。

### 接入入口

| 需要查什么 | 入口 |
| --- | --- |
| 公开请求、响应及事件字段的唯一结构源 | [channels.proto](../../proto/backyard/gateway/v2/channels.proto) |
| 贡献声明结构 | [service_plugin.proto](../../proto/backyard/gateway/v2/service_plugin.proto) |
| 插件接口、Context 和错误类型 | [channels.ts](src/channels.ts) |
| 受管运行时与关闭接线 | [runtime.ts](src/runtime.ts) |
| 完整插件清单与配置 schema | [QQ／飞书清单](../../plugins/gateway-channels/plugin.jsonc) |
| 完整 HTTP listener、handler 注册及关闭示例 | [QQ／飞书运行入口](../../plugins/gateway-channels/src/entry.mjs) |
| 平台解析、连接和发送实现 | [QQ](../../plugins/gateway-channels/src/platforms/qq.mjs)、[飞书](../../plugins/gateway-channels/src/platforms/feishu.mjs) |
| 独立插件接入参考 | [测试插件清单](../../tests/fixtures/plugins/channel-provider/plugin.jsonc)、[运行入口](../../tests/fixtures/plugins/channel-provider/entry.mjs) |
| Gateway 完整业务验收 | [通道集成测试](../../tests/integration/gateway/test_gateway_channels.py) |

JSON 形态的公开类型由 proto 生成，可从 `@backyard/plugin-sdk/generated-json/backyard/gateway/v2/channels.js` 导入；不要另写一份公开 DTO。测试插件的 `/test/*` 控制接口仅用于测试，不是通道 SDK 合同。

### 1. 声明并注册 provider

在 `plugin.jsonc` 中设置 `instance_scope: "gateway"`，通过 `requires` 声明 `services`、`channels` v1，以及保存账号参数所用的 `configuration`。在 `contributes.services` 中声明 `service_type: "channel"`、`protocol: "http"` 的服务；`contributes.channels` 的每个 provider 引用同插件内的 `service_id`，声明合同版本、注册方式和消息能力。完整配置结构沿上述清单示例。

运行入口向 `createPluginRuntimeManagement` 传入 `channels: { [providerId]: handler }`，键名与清单的 provider ID 完全一致。同一实例复用原 HTTP listener、认证和生命周期；请求先交给 `management.handleRequest`。安装只登记贡献，实例启动时注册 handler；平台连接由账号的 `connect_enabled` 控制。

### 2. 实现 handler

| 接口 | 输入与结果 | 插件职责 |
| --- | --- | --- |
| `registrationFlow(request, context)` | `ChannelRegistrationFlowCallRequest` → `ChannelRegistrationFlowCallResult` | 按声明支持 `begin`、`poll`、`confirm`、`cancel`；返回真实等待、过期、取消或可保存状态；`confirm` 返回注册材料 |
| `reconcileAccounts(request, context)` | `ChannelAccountReconcileRequest` → 完整账号状态数组 | 接收该 provider 的完整账号期望集合和配置 revision，按 `connect_enabled` 建立／停止连接，关闭已移除账号；相同期望不重复连接 |
| `context.emit(event)` | `PluginChannelRuntimeEvent` → `Promise<void>` | 转换并发布平台消息或账号连接状态；等待并处理交接错误 |
| `send(request, context)` | `ChannelSendRequest` → 平台回执 ID 或 `undefined` | 向本次冻结的绑定聊天发送一个文本分段，source_message_id 是可选关联；仅在平台确认成功时返回，平台成功结果没有 ID 时可省略 |
| `textLimits` | `ChannelTextLimits` | 只声明已核实的单段字符数；不声明统一回复次数或窗口，具体接口限制由平台执行 |

`PluginChannelProviderContext` 提供只读 `identity`、`providerIdentity`、`registration`、插件 `parameters`、当前调用的 `signal` 和 `emit`。SDK 自动补齐事件的实例、注册、provider、流身份与序号；插件提供事件 ID、账号、时间及有类型的业务内容，不伪造 SDK 的运行身份。

注册是有限操作，连接是长期资源。扫码候选秘密只在注册操作内存中短期保留，确认后将材料交回 Gateway；取消、过期及实例退出时释放。handler 不自行写 Gateway 配置或私有输入文件。当前 v1 凭据结构为 `app_id/app_secret`；其他授权结构应扩展公开合同，不能把秘密塞进普通参数。

### 3. 接收与回复

接收链路：平台 SDK → 插件解析 → `context.emit` → Gateway 解析绑定 → 原 Workspace Thread 消息入口。

插件提供稳定来源消息 ID、聊天／发送者身份、可信触发依据；不指定 Workspace 或 Thread。当前能力为私聊 `direct_text` 和群 @ `group_mention_text`，群触发须依据平台认证事件或结构化提及。未绑定消息只用于发现，绑定前消息不回放，绑定后由用户重新发送。

发送链路：模型通过原扩展工具入口调用 `send_channel_message` → Gateway 校验当前 Thread 绑定并冻结目标 → 分段调用 `send` → 平台回执作为原 ToolMessage 返回模型。普通 final 不会自动外发。

一个外部聊天绑定一个 Thread，一个 Thread 可关联多个聊天；工具 text 必填，target 为当前列表中的绑定短引用。普通发送无需先加载 Skill。默认本次同一来源聊天，不同来源聊天显式选择；无来源时单绑定默认，多绑定必须明确选择。工作台或现有任务也能主动发送，不伪造入站消息，不广播，不接受任意平台地址。插件不拼接模型上下文、不自行观察 Job 或读取会话历史，不另建执行／发送积压队列。

来源消息关联使用可选 `source_message_id`。需要来源序号的平台读取 `segment.source_sequence`：Gateway 在原近期来源的同一事务内逐段分配，跨模型调用共享；unknown 或失败不会令序号回退，owner 重开也不清零。这是平台消息身份，不是通用回复额度。QQ 有来源时发送 `msg_id/msg_seq`，无来源时按真实主动发送权限调用，不因失败换成旧消息回复；飞书普通聊天按 chat_id 发送。

### 4. 错误与生命周期

消息解析或单条交接失败应保留经凭据脱敏的诊断，账号连接状态由实际连接回调维护；不能因为一条消息失败就把仍在线的账号置为 `failed`。`emit` 成功表示 SDK 完成该事件流写入，不代表 Workspace 已接受执行；平台 ACK 遵守原平台 SDK 合同。

`send` 中，平台明确拒绝时使用 `new PluginChannelError(code, message, false, { deliveryOutcome: "failed" })`；无法确认是否送达时保持默认 `unknown`。`retryable` 不表示可自动重发，结果未知不能伪装成未发送。Gateway 负责记录和展示 sent／failed／partial／unknown、操作身份、实际目标、确认段数及可得平台回执；sent 不表示已读。插件不自动重放发送。通道停止期间拒绝新调用，重启不补发旧调用，新调用可继续使用有效绑定。

当前调用使用 `context.signal` 处理取消，不能把取消单次操作等同于关闭所有账号。飞书示例经 SDK 自定义 HTTP client 传递单次信号；QQ SDK 没有可取消的 sendText 参数，示例保留其连接与 token 管理，并使用公开文本 REST 接口完成可取消发送，不修改全局网络实现。账号停止关闭自己的实际平台连接；插件的 `shutdown` 关闭全部实际持有的连接、Worker／子进程及 HTTP listener，并等待退出。页面关闭不停止账号连接。崩溃沿既有宿主／应用恢复，不另建通道恢复框架。

网络使用请求中目标 Gateway 已生效的代理配置，通过平台 SDK 的公开接口注入。完整插件包带齐运行依赖，使用目标 Node 运行；安装不执行任意 hook 或现场下载／编译。

### 各层职责

| 层 | 职责 |
| --- | --- |
| 平台插件 | 平台授权、连接、事件解析、发送及持有资源的关闭 |
| 通道 SDK | 受认证插件协议、handler 注册与调用、运行身份、事件编码与序号、取消及运行时关闭接线 |
| Gateway 通道 owner | 统一管理界面数据、原配置和私有输入交接、聊天发现、绑定、精确 Thread 转发、工具发送准入、绑定冻结、分段及近期投递事实 |
| Workspace 原 owner | 消息权限、幂等、队列、Job／Agent、审批、canonical item、附件和会话历史 |

Gateway 通过原 Workspace API 交接，不直接访问工作区 `.bkyd/`。平台身份不取得安装、配置或审批权限，普通消息 metadata 不充当回复路由。QQ／飞书包的 `ChannelProviderOwner` 仅供该包内部复用，其他插件直接实现 SDK 接口，不依赖它的内部类。

## 插件展示、引导和可选贡献

扩展点按插件逐项声明，参考 [通道插件](../../plugins/gateway-channels/plugin.jsonc)。在 `requires` 中增加 `{"extension_point":"presentation","version":1}`，在同一个插件的 `contributes` 中设置以下字段。

```json
{
  "skills": [{ "id": "configure", "path": "skills/configure" }],
  "presentation": {
    "summary": "检查连接设置",
    "categories": ["通信"],
    "keywords": ["连接"],
    "icon": "assets/icon.png",
    "dark_icon": "assets/dark.png",
    "screenshots": ["assets/settings.png"],
    "setup_skill_id": "configure",
    "examples": ["检查当前连接需要哪些授权"]
  }
}
```

此例还须声明 `skills` v1，提供包内 `skills/configure/SKILL.md` 和对应图片。纯声明插件省略运行时和入口。图片路径相对包根，不允许链接，支持 PNG、JPEG、WebP 和 GIF，宽高分别不超过 4096 像素。帮助与隐私地址只在用户点击后打开。示例和主动选择的配置 Skill 只追加到同一目标的可见 Thread 草稿，由用户决定是否发送。

公开类型从 `@backyard/plugin-sdk/generated-json/backyard/gateway/v2/service_plugin.js` 导入。按需声明 `templates` v1 的 `PluginTemplateContribution`，由目标用户预览非秘密值并在原业务入口确认。仅受管 Workspace 代码插件能声明 `hooks` v1，各 `PluginHookContribution` 引用同插件的 hook/http 服务，用户需在对应工作区独立授权。包的 `redistributable` 与模板的 `shareable` 缺省关闭，允许分发后仍须用户选择接收方及具体版本。
