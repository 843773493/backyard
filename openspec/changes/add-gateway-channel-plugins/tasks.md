接口与职责导航见 [Node SDK 接入说明](../../../sdk/node/README.md#gateway-通道插件接入)。本文件保留任务状态和已有验收证据，公开字段以 proto／SDK 为准。

第 1 至 10 节记录已实施的模型工具发送等变更。新增的常驻入口、插件展示与通用回执验收见第 11 节，既有记录不覆盖这些任务。受影响任务已重新打开；下方既有实测原件属于此前实现，扫码、连接及绑定证据仍可复用，自动终态投递与恢复回复的旧结果不能证明新版工具链通过。SDK 接入说明、Skill、协议及消费者已迁齐；下方重新验收记录区分自动化通过和真实平台实测。按用户最新裁定，真实平台人工验收移出本轮完成条件，未完成的实测不改记为通过。

## 1. 通道贡献与收发注册

- [x] 1.1 沿原 manifest／requires 增加 Gateway-only channels v1，贯通同插件服务引用、公开协议／SDK 和生成一致性；不扩展无关插件能力。
- [x] 1.2 在现有插件 listener／认证／生命周期内实现激活时登记处理者、发布有类型接收事件和 Gateway 调用发送；新账号确认保存、已有账号显式启动及正常生命周期恢复才连接，普通操作不拉起插件，不另开宿主、端口或全局 hook 总线。
- [x] 1.3 接入统一设置通道入口及停止状态的声明查询；基本身份和声明在原发布／实例边界校验，不逐事件重验整包。

## 2. QQ／飞书账号与连接

- [x] 2.1 一个 Node 插件包提供两个 provider，核实并固定 SDK 版本及公开代理接口；Bun 准备完整依赖、目标发行 Node 运行，安装器不现场下载或执行任意 hook。
- [x] 2.2 沿原 Gateway 参数／私有输入／CAS 保存多账号和 connect_enabled；同 provider 稳定平台身份不可重复新增，换秘密保留 account_id／绑定，换机器人新增账号；候选秘密仅在操作内存持有，允许受保护密码输入，保存后不回显，不另建凭据库或持久注册流程。
- [x] 2.3 实现 QQ 官方扫码、取消／过期／拒绝、确认保存及已有应用凭据入口，新账号确认保存后自动连接，更换凭据保留原启停选择。
- [x] 2.4 实现飞书官方 PersonalAgent 扫码及平台规定的有限轮询、确认保存，复用同一账号合同，不以已有凭据冒充扫码验收。
- [x] 2.5 完成双平台账号启停、真实状态和私聊／群聊可信 @过滤（含 QQ 官方群 @事件），过滤自身及平台标明的机器人消息；沿官方 SDK 接收与确认合同，不覆盖内部 ACK／序号／心跳实现，停止一个账号不影响其他账号。

## 3. 小型控制数据与会话绑定

- [x] 3.1 绑定和必要近期来源／投递记录复用 Gateway state 现有 KV／事务及结构版本，发现列表和预览使用有界内存；不预设新表、索引、迁移或专用回收任务。
- [x] 3.2 实现待绑定列表和真实会话树右键对话框，固定节点目标 Gateway／Workspace／Session／Thread，只列同 Gateway 通道及原路由可达 Workspace；普通 Session 解析 main Thread，folder 不可绑定，绑定前不执行、绑定后不回放。
- [x] 3.3 完成单聊天唯一目标、同 Thread 多聊天及绑定／解绑 CAS；新增／改绑核新目标访问，解绑不依赖旧目标在线；成功替换完整权威结果、冲突补读，绑定界面说明群成员触发与原审批范围。

## 4. 原执行与模型工具发送闭环

本组及后续既有验收记录保留当时实现。模型上下文、通信 Skill 加载与 `target` 参数的替换及重新验收见第 12 组。

- [x] 4.1 保留原精确 Thread 消息准入、operation 和队列；用受信执行上下文查询本 Thread 正式绑定，CSM 提供目标引用及可选通道来源，来源只决定默认目标，不是授权前提。覆盖通道输入、工作台和原任务主动发送、排队、fork 与精确恢复；不复制 Backend 准入检查，不新增个人 Agent 调度器。首条来源回复不等待 HTTP accepted，迟到回执不覆盖发送事实。
- [x] 4.2 由产品沿原扩展工具装配注册一次 send_channel_message，插件 skills／tool_bindings 引用产品批准工具；迁齐批准集合、能力策略、冻结目录、UI 活动和原发现／invoke_extension_tool 链。参数为 text 及可选 target（复用完整聊天身份和绑定 revision），受信上下文提供 Thread 和原调用身份，经 Gateway 核当前绑定后路由；有来源默认原聊天，无来源单绑定默认、多绑定须明确选择，零绑定拒绝，不隐式广播；多个插件无同名冲突，停用一个不撤销其他 provider 的工具，不新增 MCP 服务／进程。
- [x] 4.3 迁齐 QQ／飞书发送接口、proto／SDK 和示例，插件按真实账号资格选用适合持续通知的发送方式，飞书不强制 message.reply，原消息 ID 在协议／handler 中为可选关联，无来源发送不伪造入站事件；移除未经核实的固定次数、累计段数／回复期限和通用额度合同。确有平台序号／幂等字段沿公开合同及原近期记录处理，同源发送有序分段，不建额度账本，不虚构主动发送权限。
- [x] 4.4 沿原 emitting model-call／tool-call 和 Thread 身份派生操作 ID，同一调用不重复开始；重复在途只复用原协调，无法确认或本次超时返回 unknown，不替原执行者结清或取消。可选来源及已冻结发送目标随原执行／精确恢复生命周期保留和释放，无来源不妨碍绑定发送，不因首次进度或消息年龄失效；展示清理不丢原工具历史事实或允许重发，缺少事实不推定未发送，不新增等待协议、去重账本、inbox／outbox 或终态观察。
- [x] 4.5 迁齐 proto／生成类型、SDK 和工具结果：当次等待平台确认，返回 sent／failed／partial／unknown、操作 ID、实际目标绑定／聊天身份、已确认／总段数、可得回执和脱敏原因，不要求统一剩余额度／回复截止字段；原取消／调用期限及平台 I/O 上限贯通单次发送，含前序等待计时，超时不关闭账号／兄弟调用。成功已提交不被迟到取消改写，整个调用取消时不保证模型继续收结果。核 SDK 重试，不把 started／accepted 当成功，不新增回执轮询。
- [x] 4.6 完成通信 Skill、CSM 规则、SDK 接入说明及独立示例：通道输入要求开始、重要进展／阻塞和完成时调用工具；工作台／原任务按当前任务意图主动联系有效绑定聊天，CSM 明示绑定目标和默认／显式选择规则，复用绑定投影／变更通知而不逐模型请求补读；绑定界面说明模型可主动通知；无依赖工作可并行，语义有序消息串行；不因本地次数／窗口或为结论留额度而压制必要进度，不循环报告发送失败、不整段重发 partial、不盲重试 unknown，不承诺固定秒数或新增定时唤醒。schema 保持唯一来源，外部名称不成为指令。
- [x] 4.7 全仓迁齐调用方和测试后，物理删除等待 Turn 终态、读取 canonical 自动发送及恢复补发分支；普通 final、失败／取消／空回复均不外发，不留自动模式或漏调工具兜底。保留原工作台历史、工具结果及错误展示，不另建正文／输出总线。

## 5. 实时状态与现有生命周期

- [x] 5.1 通道／发现／绑定接入原快照及 Gateway realtime，内部 NDJSON、页面 JSON；观察由原 owner 共享，关闭页面不停止通道，空闲不轮询。
- [x] 5.2 迁齐停止、停用、更新、卸载和重启；停止期间拒绝新发送，重启不重放旧调用或补发历史，新的合法调用可按当前有效绑定发送，无须先收 App 消息。保留原执行和真实回执，正常 Gateway 代际接管不误撤绑定；沿原实例失效与资源关闭处理，不增账号 epoch、来源永久禁发或恢复框架，删除最终回复观察交接。

  原自动转发实现的历史证据：账号停止／重启、插件停用、正式版本更新及持久状态恢复已有实测；接管后账号状态沿原 reconcile 补齐，定向测试核同参数只协调一次、不重建连接。真实 Launcher generation 换代集成通过（1 passed，49.49s）：旧 Gateway 实际退出、插件 instance 保持不变、连接 starts=1/stops=0、事件观察仅一份、新 owner connected，换代前已接收 Turn 的回复恰好投递一次。证据：`out/tests/integration/gateway/test_gateway_channel_handoff/runs/run-675dfdc4e8c2/nodes/node-894160766763/artifacts/handoff-evidence.json`；新版须改验工具发送，不恢复此处的自动终态回复。
- [x] 5.3 留存账号可查看不可用原因并显式解绑／删除，更新保留稳定身份，卸载遵守原运行／包引用冲突；秘密和会话清理继续归原 owner，不建立影子引用账本。

  最终源码的真实卸载集成通过（1 passed，46.91s）：运行时与配置引用分别阻止卸载；停用并移除 runtime 绑定后正式卸载，账号呈 unavailable、原聊天绑定与私有输入保留；显式解绑／删除只清原 owner 数据，Workspace 经产品入口生成的会话历史保持一致。证据：`out/tests/integration/gateway/test_gateway_channel_removal/runs/run-6a729ab583b0/nodes/node-14740f57bd53/artifacts/channel-removal-evidence.json`。

## 6. 复用闭环的必要验收

- [x] 6.1 复用现有真实 Gateway／Workspace／Workbench 装具、不可变插件包和 model_stream，通过产品入口生成“通道输入 → 通信 Skill／工具绑定 → 工具进度 → 普通工作工具 → 工具结论”的完整执行；断言 Turn 完成前的下一次真实模型请求包含原调用配对的 ToolMessage、发送状态及回执，不以 Gateway 记录代替，另设不同 final 验证无自动重复投递；增加通过工作台／现有任务入口生成无通道来源执行并主动发送的闭环，核单绑定默认、多绑定显式 target 及真实下一次模型请求中的回执。隔离 Home／端口／工作区并带进程外保护；另一个独立最小插件验证同一工具入口，不用首包第二 provider 代替。
- [x] 6.2 按用户授权仅将 Kunlun 的 QQ／飞书测试应用凭据复制到当前忽略的 .env，使用 BACKYARD_TEST_QQ_APP_ID／BACKYARD_TEST_QQ_APP_SECRET／BACKYARD_TEST_FEISHU_APP_ID／BACKYARD_TEST_FEISHU_APP_SECRET；.env.example 只加空占位，真实值不进 Git、日志或发行包。
### 原 6.3 真实平台实测记录（已移出本轮验收）

按用户要求删除原 6.3 的必做任务，以下仅保留历史证据与当时结论。新版工具链实测使用 model_stream 固定模型响应；平台连接、真实入站、工具执行及实际消息发送并非模拟。未完成场景及真实模型自主通知体验不再作为本轮完成条件，也不标记为已验收。

  2026-11-28：当前 8027 所连 dev Gateway 无通道账号；用户明确改为使用此前扫码的 QQ「测试2」／飞书「测试b1」。已由原私有输入 owner 解析并覆盖忽略的 `.env` 四个测试凭据项，未输出秘密；沿已确认的两个私聊目标各发送一次无新入站来源的 HTTP 主动通知，QQ HTTP 200 且有消息 ID，飞书 HTTP 200／code=0 且有消息 ID，均无自动重试。编号 `channel-check-561df79b55`，原件 `out/tests/temp/2026/11/27/channel_tool_delivery/artifacts/channel-check-561df79b55-platform-send.json`。用户已明确确认「都收到了」；本次仅证明真实凭据和平台主动发送接口可用，没有经过模型工具／CSM，不作为 6.3 完整工具链验收通过。

  新版正式包的独立工具验收已发现并修正两项真实缺口：打包清单遗漏 manifest 声明的通信 Skill；QQ handler 忽略真实来源，导致群回复也按主动发送被平台拒绝。首轮 QQ 私聊工具进展／结论已取得真实回执，QQ群无来源主动发送明确返回 `40034105`「主动消息失败, 无权限」，未重放；原件保留在上述目录的 `real-platform-tools/evidence.json` 与 `real-platform-tools.log`。QQ 来源回复已迁齐 `msg_id` 与跨调用共享的 `msg_seq`，state／service 定向 30 passed，平台适配 16 passed；该轮尚未覆盖修复后四处真实工具收发，合法的平台拒绝不记为发送成功。

  修复后独立服务已使用新版正式包经产品入口完成四处发现与绑定，并从无本次入站来源的 Thread 发起真实模型工具流：QQ 私聊、飞书私聊和飞书群各两条进展／结论全部 sent，六条平台回执均进入下一次真实模型请求的配对 ToolMessage；QQ群主动通知仅试一次，平台明确拒绝，失败同样进入下一请求，没有以 final 自动补发。原始四条发现消息均保持 discovered／无 operation，未因绑定而回放。用户当时要求不再安排手动发送，该次没有完成绑定后四类真实入站验收；本次服务已沿原 owner 正常关闭，脚本因主动中断返回 254，不记为整项通过。原件及源码／正式包指纹位于 `out/tests/temp/2026/11/28/channel_tool_platform_reply/artifacts/`（`real-platform-tools/evidence.json`、`real-platform-tools.log`、`source-fingerprint.json`）。

  随后用户主动继续 QQ 群验收，沿原 Home／Workspace 重启并保留四条绑定；新收到的真实群 @ 进入原绑定 Thread，Turn completed，通信 Skill／工具发现 → 工具进展 → read_file → 工具结论的完整链路通过。进展与结论均 sent、分别取得真实平台消息 ID，两份回执均进入随后模型请求的配对 ToolMessage；同一真实来源的序号为 1、2，没有重置，普通 final=`WORKBENCH_FINAL_ONLY` 未额外发送。用户明确确认「发送了。收到了」。该次 QQ 群新版真实入站闭环通过，未覆盖其余三个新版入站场景。原件：上述目录的 `resume-01/evidence.json`、`resume-01/qq-group-receipt-confirmation.json` 与 `resume-real-inbound.log`。

  2026-11-26：扫码新建的 QQ／飞书账号均已真实发现私聊、经 Workbench 会话树绑定并执行原 Thread。QQ 已发送且用户确认收到；飞书原私聊执行完成，但平台以 `99992402` 拒绝超长 uuid。源码已修正，后续真实群聊发送已验证修复；私聊修复后的新消息尚未单独复测，保持此项未完成，不以重放原消息替代。原件位于 `out/tests/temp/2026/11/26/gateway_channel_plugins_platform/artifacts/manual-response-investigation-{snapshot,history}.json`。

  同日经正式安装及配置 CAS 更新插件至 0.1.3，QQ／飞书均恢复 connected，2 个账号与2条绑定保持原身份，原2条 delivery 无新增或重放。更新证据为同目录 `post-plugin-0.1.3-update-evidence.json`；连接恢复和插件更新不替代飞书修复后的真实发送验收。

  同日用户将两个机器人加入群聊：普通消息不触发，群 @后均被真实发现，并经 Workbench 会话树右键绑定。第一次执行遇到旧开发验收会话缺少当前 `execution_steers` 表；保留原历史和 unknown 结果，未增加开发数据库兼容、未重放消息。随后经产品入口创建当前格式会话并先用真实模型验证回复，再经工作台改绑；用户各发一条「测试」，两个独立 Turn 均 completed、平台均 sent 且各发送一段，用户确认两个 App 群聊都收到回复。核对 canonical 用户正文、来源身份、精确 operation／Turn 及绑定目标一致，原投递结果保持不变。证据：同目录 `real-group-acceptance-evidence.json`；工作台绑定证据：`current-session-group-binding.json` 和 `current-session-group-binding.png`。当时尚未覆盖飞书私聊修复后的独立收发复测。

- [x] 6.4 分别完成 QQ 和飞书真实手机扫码、确认保存与启动；人工步骤或权限未完成就保持未完成，不以已有凭据收发代替。
- [x] 6.5 在闭环定向覆盖两个独立通道插件同时启用／单独停用共用唯一工具、多来源默认隔离、无来源主动发送、多绑定选择／零绑定和越界目标拒绝、fork 不继承绑定、首条来源回复早于 HTTP accepted、跨模型轮次重复裸调用 ID、同一执行超过旧本地次数／时间阈值仍可反馈、具体接口限制不跨平台套用、必要平台身份和展示清理不重发、可选来源随原执行生命周期释放且不限制主动发送、并发／重复在途等候超时不影响原发送、成功提交后取消、平台 failed／partial／unknown、停止期间拒绝、重启不补发而新调用可用有效绑定、改绑及精确恢复；核失败／取消／空回复无自动转发和离线不补跑。双独立浏览器验同步及连接／观察不翻倍，不扩成全排列。

  新版工具链验收：完整进度／工作工具／结论、工作台主动发送和多绑定选择均通过；真实 fork 后子 Thread 无绑定，默认发送及显式抄父目标均拒绝，平台发送不增加（`run-b853415e5475` 中该用例通过；同批新增恢复用例的早期失败不算通过）。精确恢复最终独立通过：平台已确认、canonical 工具结果提交前硬退出 Backend，经 Gateway 正式离线观察及 runtime/start 恢复，下一模型请求取得原发送回执，平台 attempt／receipt 仍各一条且首个模型调用未重放，1 passed，58.81s，setup／call／teardown 均通过。正式证据：`out/tests/integration/gateway/test_gateway_channel_outcomes/runs/run-de3576000cf5/nodes/node-2c2571077f27/artifacts/channel-exact-recovery.json`。近期发送事实缺失的恢复调用另经定向测试确认只返回 unknown、不重新取得发送资格。两个独立插件、Launcher 换代、异常／离线、卸载及双浏览器均有新版工具链通过记录；精确命令与原始输出在 `out/tests/temp/2026/11/27/channel_tool_delivery/artifacts/` 的 `integration-{multiple-targets,handoff-prepared,no-auto-send,outcomes,removal-consumer}.log`、`web-channel-dual-client.log` 和 `integration-exact-recovery-observed-offline.log`。这些结果不扩大真实平台实测的证明范围。

  最终源码的异常闭环集中通过（2 passed，167.90s）：真实执行失败、取消及连续空响应有限重试后结清；旧实现的长回复按当时本地上限只发前缀并报告 partial（不证明该上限是官方规则，也不作为新版验收标准）；正式非默认 Workspace 停止后 not_received、恢复不补跑；平台 unknown 后账号停止／启动不重放。证据：`out/tests/integration/gateway/test_gateway_channel_outcomes/runs/run-3bdb281bc6b7/nodes/node-eed4f3175af1/artifacts/channel-terminal-outcomes.json` 和同 run 的 `nodes/node-c3cbecb41626/artifacts/channel-recovery-outcomes.json`。其余来源幂等／丢响应／在途改绑沿定向通道测试验证；双独立 BrowserContext 的真实 Workbench 验收已通过（1 passed，63.06s），证据：`out/tests/integration/clients/web/test_gateway_channels/runs/run-82bf1326b39d/nodes/node-2d90b5a0c1cd/artifacts/browser-result.json`。这些自动化结果不代表未执行的真实平台收发场景已经通过。
- [x] 6.6 复用真实工作台闭环采集至少20个未筛选暖读样本、首次读取及实际可操作 UI 终点，记录规模、request_id 和 p50／p95／max，遵守原完整预算；普通读取不新增网络探测、历史扫描或 hash，无相关变化不重复长跑。

## 7. 最小充分实现收口

- [x] 7.1 对新版工具链完成受影响 Python 静态检查、真实 TS 类型检查、协议／Skill schema 一致性和受影响 Web 构建；只补验实际受影响范围，不用旧源码通过记录代替。

  新版源码的 Python 定向检查通过（48 passed，26.69s；raw／scoped 工具恢复身份补验 2 passed，1.76s），Node 取消与发送合同 17 项通过，scoped Ruff、proto 生成一致性、公开应用结构检查、Node SDK／Workbench 真实类型检查及完整 Web／Workbench 构建通过。原始输出位于上述 `channel_tool_delivery/artifacts/`，包括 `python-recovery-scoped.log`、`stream-recovery-final.log`、`node-channels-cancellation.log`、`protocol-recovery-{check,application}.log`、`node-recovery-typecheck.log`、`workbench-typecheck.log` 和 `web-build-recovery-final.log`。当时 Web 全量 tsc 有另一会话的 `useTranscriptVirtualScroller.test.ts:390,392` 两处测试结构错误（ThreadItemLocationDTO 缺字段、TurnResponseItem 缺 projection），原件 `web-typecheck-node.log`；该次未将全量类型检查记为通过。

  QQ 来源序号变更后补验：state／service 30 passed、Node 平台适配 16 passed，Ruff、proto 生成一致性及公开结构校验、Node SDK 真实类型检查、完整 Web／Workbench 构建均通过；相同源码的精确恢复集成再次通过，1 passed，67.75s，run=`run-b1b1760cf8df`，平台只发送一次。原始输出为同目录 `source-sequence-{python,node,ruff}.log`、`protocol-source-sequence-{check,application}.log`、`node-source-sequence-typecheck.log`、`web-source-sequence-build.log`、`integration-source-sequence-exact-recovery.log`。该次 Web 全量 tsc 复查仍为上述两处测试结构错误，原件 `web-source-sequence-typecheck.log`。

  2026-11-28 最终补验：上述测试结构错误已由所属会话修正，Web 全量 tsc、Node SDK 类型检查及正式 Workbench `typecheck` 入口全部退出 0；Workbench 检查包含 220 份实际 sourceTransform 源码。受影响 Python Ruff、协议生成一致性、公开应用结构校验、通信工具／Skill 合同（1 passed）及 QQ／飞书平台适配（16 passed）通过，完整 Web／Workbench 构建成功（79 个内置 Web 扩展）。原始输出位于 `out/tests/temp/2026/11/28/channel_completion_7_1/artifacts/`：`web-typecheck.log`、`node-sdk-typecheck.log`、`workbench-product-typecheck.log`、`python-static.log`、`protocol-{check,application}.log`、`channel-tool-skill-contract.log`、`channel-platform-adapters.log` 和 `web-build.log`；关键源码指纹见 `source-fingerprint.json`。先前直接对 Workbench tsconfig 运行 tsc 未应用正式源码转换，相关失败日志仅保留排查记录，不作为产品类型检查结果；最终采用仓库正式入口，未过滤错误或修改固定上游。独立构建产物已删除，验证日志保留；本轮不再追加真实平台人工验收。
- [x] 7.2 复审并删除自动终态转发／恢复补发、额外预检、兼容／备用通道、重复状态和无依据持久化；新增源码目录补四段式 AGENTS.md。核三个 delta spec、SDK 接入说明及必要证据一致并严格校验，未完成验收不勾选，不自动同步或重启他人实例。

  新版最小充分复审已完成：工具共用原发现／invoke 链，CSM 只在执行入口读取绑定，不按模型轮次补读；发送、来源和近期回执复用原 Gateway KV，没有新 outbox、永久去重账本或自动 final 兜底。pending-tools 恢复复用原 stream attempt 与 operation；缺近期事实只 unknown，不扫描历史补发。来源释放后仍允许显式选择本 Thread 的有效绑定，不静默改默认目标。新增 Skill 目录含四段式 AGENTS.md，三个 delta spec、proto／SDK／Skill 说明一致，严格 OpenSpec 校验及 diff 检查通过。真实平台实测范围和最新静态检查结果分别见原 6.3 记录与 7.1；未同步或重启既有开发实例。

  收口复审修复五项明确 P2：仍保留发送回执时保护原来源去重，避免发现流量挤掉来源后覆盖回执重发；旧 Gateway 关闭只结清自己持有的发送，不全局改写新代发送；停止期望账号忽略迟到的 connecting／connected 状态；重复观察不能结清另一 owner 已开始的 segment；迟到的 Workspace 接收回执不能复活已停止的投递或重复开启回复观察。全部复用原 KV 状态转换，不新增账本、锁表或跨代恢复框架。最终 channel 单元 46 passed，18.79s，证据：`out/tests/conftest/runs/run-304bfa117dd4/artifacts/pytest-session.json`。前两项修复前失败原件位于 `out/tests/temp/2026/11/26/gateway_channel_plugins/artifacts/channel-{source-prune,close-handoff}-before.log`。

## 8. 统一通道管理交互重设计

- [x] 8.1 以动态接入／账号／聊天层级替换平铺列表，合并发现与绑定，支持搜索筛选、账号独立反馈与原生次要操作菜单，完整身份和投递记录收进详情。
- [x] 8.2 独立授权对话框直达扫码、原位重开及凭据确认保存；绑定对话框显示明确目标和类型，未选不可提交，保留 CAS 冲突行为并接通打开原 Thread。
- [x] 8.3 迁齐中英文及真实 Workbench 驱动，完成类型检查、构建、双客户端绑定执行闭环和普通／窄布局明暗截图，复审最小充分实现。

  界面重设计验收（2026-11-26）：真实 Gateway／Workspace／双独立 BrowserContext 闭环通过，1 passed，72.08s；覆盖扫码直接开始、过期原位重开及取消、密码不回填、显式保存／启动、聊天合并与搜索筛选、选择冻结后的 CAS 冲突及显式重新选择、原执行／回复、单端关闭与重连、原生账号菜单和打开原 Thread。20 个未筛选暖样本的 UI p95=97.11ms、max=121.79ms，HTTP p95=32.27ms、max=40.04ms，首次可操作 UI=1350.70ms，页面异常为空。证据与普通／窄布局明暗主题截图：`out/tests/integration/clients/web/test_gateway_channels/runs/run-ebaa611a8f4c/nodes/node-2d90b5a0c1cd/artifacts/`。7 项定向组件测试、Web／Workbench 真实类型检查及完整 Web 构建通过；记录位于 `out/tests/temp/2026/11/26/channel_ui_redesign/artifacts/`。此次使用测试插件验证交互，不作为真实平台私聊实测证据。

## 9. 通道绑定精确定位

- [x] 9.1 绑定及改绑复用 Workspace 原 Thread 定位及准入，删除用 `/history` 验证目标的调用，保留原 main Thread、解绑和绑定 revision 合同。
- [x] 9.2 真实 Gateway 验证无历史 Thread 可绑定且无历史请求，拒绝错误归属和无权限操作，普通会话落到原 main Thread，删除旧目标后仍能解绑。通道定向回归 39 通过。

## 10. 入站接收结果

- [x] 10.1 通道桥直接使用 Workspace 明确的接收或未接收结果。已发出但无明确结果时只查原 operation，删除仅凭 `4xx` 判定未接收的分支。真实 Gateway 验证归档在途及已归档的明确拒绝保留原 409 正文，同时交付接收结果。定向回归 45 项，覆盖未发出、明确拒绝、已提交后发生派发错误、错误响应或断连后的原操作回读、仍无法确认，以及普通成功单次请求。

## 11. 常驻通道管理、插件发现与 Thread 回执

- [x] 11.1 QQ／飞书随 Windows、POSIX 发行 ZIP 和源码开发目录预装。干净 Home 离线核对插件已安装、无启用绑定、无运行实例，查询及重启后保持停用。独立可选制品另验显式安装、启停和合法卸载。同步发行与 SDK 指引。
- [x] 11.2 Gateway 插件页合并展示可安装制品、已安装插件及运行状态，去掉基于通道类型、实例、账号或绑定的隐藏条件。用第二个独立插件覆盖并存、未配置、停用、启动失败、更新和卸载。验证目标范围、权限及制品缺失提示。
- [x] 11.3 在设置菜单和主窗口底部面板常驻「通道」，删除为判断入口显隐而订阅快照的逻辑。复用账号、聊天、绑定及诊断操作，贯通插件管理引导、账号设置、会话树绑定和打开原 Thread。覆盖无插件、留存账号、无聊天、断连、无权限和目标切换迟到结果。
- [x] 11.4 从真实通道接收事件验证精确 Thread 的普通用户准入、队列和来源权限。覆盖工作台与多个聊天混排、暂停恢复、撤回、转引导与领取竞争、打断及改绑。核实原 operation、采用位置、历史和回复目标，确认没有独立队列。
- [x] 11.5 沿 Thread 原回执和实时同步接通面板，区分接收、领取、首次采用、Provider 派发、执行结算与各次平台发送。补验初始无 Turn、提交丢响应、平台重投、迟到回执、关闭重开、失败和未知结果。核对实际模型请求与平台发送次数，排除重复执行和自动转发 final。
- [x] 11.6 真实 Gateway／Workspace 上用两个独立浏览器上下文同时打开设置和面板，验证单端操作、关闭和重连、同一来源观察及 SDK 连接不翻倍、空闲无轮询。复核 Electron 入口，完成协议一致性、受影响静态检查、真实类型检查、Web 构建及明暗主题普通／窄布局和对比度检查。按原预算记录可操作耗时，区分受控平台与真实平台证据。

## 12. 通道上下文按 Thread 跟踪与逐条标记

- [x] 12.1 将 `app/agents/channel_context.py` 的执行级整包来源替换为规则和绑定列表两个稳定的 Thread 级 CSM 来源，迁齐执行组装及撤销入口。复用绑定投影、变更通知和已采用基线，验证首次绑定不唤醒、预览不推进、连续执行不重复追加、改名与规则更新互不干扰、最后解绑撤销及断连补读。核对无空闲轮询或逐请求查询。
- [x] 12.2 沿原 operation 和实际采用位置逐条投影精简来源，保留正文和后端完整可信关联。覆盖多聊天与工作台混排、重排、撤回、转引导、重复投递、Goal、定时任务、名称转义及伪造标记。验证重启、压缩重建、精确重放和 Fork 不串来源或权限。
- [x] 12.3 将模型侧 `target` 和结果中的目标改为绑定短引用。迁齐唯一工具 schema、发现与调用、插件通信 Skill、SDK 示例和测试，移除完整目标入参和强制 `skill_load` 说明。保留 Gateway 原准入、完整身份、冻结目标和真实平台回执，验证普通发送无需加载 Skill、按需读取细节仍可用、普通 final 不外发。
- [x] 12.4 按发出工具调用时已采用的来源验证默认目标。覆盖无来源单／多绑定及准入前唯一绑定被替换、同聊天多输入、不同聊天同轮引导、迟到输入、旧引用和跨 Thread 伪造、重绑、已准入后解绑及恢复。断言拒绝时平台调用为零、成功时只到所选聊天、不错误关联原消息或重复发送。
- [x] 12.5 更新 `tests/integration/gateway/test_gateway_channel_outcomes.py` 中依赖完整路由字段或重复来源块的旧断言。经真实 Workbench、Gateway、Workspace、受控平台及模型上游捕获首次与后续请求、工具结果和平台调用。以相同单／双绑定输入序列和固定分词器对比改前改后，按请求身份记录新增规则、列表和标记次数及 token、完整请求 token 与字节数，区分历史前缀重传和新增上下文。核对稳定轮次重复新增为零、单条标记在短名称装具下仅数十 token，报告样本量、P95 和最大值。

第 12 组在 Linux 隔离环境验证。Gateway 集成 16 项、真实双客户端通道场景通过，覆盖工具间变更绑定、暂停与引导、目标替换、部分发送和恢复。平台与模型使用受控上游。相同输入序列每版 11 次请求，按 o200k_base 统计，整包 P95 与最大值从 25771 token、100822 字节降至 21318 token、86470 字节。规则 153 token，单绑定 16，第二个绑定差异 84，短名称消息标记 22，稳定轮次重复新增为零。逐请求样本见隔离产物 `remaining-openspec/artifacts/{before,after}-metrics.json`。

## 13. 通道设置跳转到 Gateway 插件页

- [x] 13.1 在 Workbench 管理目标入口统一解析显式连接和仅有稳定身份的目标，迁齐 `backyard.plugins.openGateway` 的调用方。选择、打开范围、读取和订阅使用同一目标，保留刷新校验与原授权。覆盖本地、唯一远端、多连接含离线项、取消、登记移除或归属变化、目录失败和切换目标时的迟到结果。
- [x] 13.2 在隔离的真实 Workbench 和 Gateway 中从设置历史重开远端通道页，确认恢复时没有连接 ID，点击「管理插件包」。核对 Gateway 范围、所选连接、库存请求与订阅的实际去向。再验显式第二条连接、歧义取消和跳转中切换目标，确认无跨目标读取、旧结果覆盖、插件启动或配置写入。分别记录 Web 和 Windows Electron 验收结果。

Web 在 `run-159873b873a3` 通过。历史恢复后在扩展视图尚未登记时打开曾失败。提前登记视图描述符、保持库存按需读取后，实际跳转和 126 项管理目标、插件与源码转换检查通过。明暗、窄屏与对比度另见 `run-51672d1fbef8` 的通道管理节点，需目检部分已检查。

Windows 在 hyf_win 隔离 Home 使用开发便携包运行原生 Electron，`run-8334a00a598e` 连接两台隔离 Linux Gateway，配对隧道使用回环装具。进程 44816 正常关闭。两端均从无连接 ID 的历史进入，唯一远端和显式第二条连接各读取一次空库存，Gateway 范围、连接与订阅一致，两侧按请求 ID 核对 HTTP 200。本地读取未到远端。歧义取消、切源后迟到的目录和库存未覆盖选择，未启动插件或写设置。添加第二条登记时旧通道页的无连接订阅会报告歧义与观察目标失效。原生证据见 `workbench-windows/recheck/artifacts`。没有发布或升级安装版。
